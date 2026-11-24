import os
import json
import shutil
import traceback
import concurrent.futures
import numpy as np
from datetime import datetime, timezone, timedelta

from functions import verify
from functions.log import Logger
from functions.write import (write_grid, write_bathymetry, write_output_depths, write_output_time_resolution,
                             write_initial_conditions, write_absorption, write_par_file, write_inflows,
                             write_outflow, write_forcing_data, write_oxygen_inflows, write_initial_oxygen)
from functions.bathymetry import bathymetry_from_file, bathymetry_from_datalakes
from functions.grid import grid_from_file
from functions.aed2 import create_aed_configuration_file, compute_oxygen_inflows, compute_initial_oxygen
from functions.inflow import collect_inflow_data, interpolate_inflow_data, quality_assurance_inflow_data, \
    fill_inflow_data, merge_surface_inflows
from functions.forcing import metadata_from_forcing, download_forcing_data, interpolate_forcing_data, fill_forcing_data, \
    quality_assurance_forcing_data, meteodata_forecast_members, member_forcing_data, load_shading, \
    shade_solar_radiation
from functions.par import update_par_file, overwrite_par_file_dates
from functions.observations import (initial_conditions_from_observations,
                                    climatology_initial_conditions_from_observations,
                                    default_initial_conditions,
                                    absorption_from_observations, default_absorption)
from functions.general import run_subprocess, upload_files, serializer


class QuietLog(object):
    def info(self, *args, **kwargs):
        pass


def link_or_copy(source, destination):
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)
    return destination


class Simstrat(object):
    def __init__(self, key, parameters, args):
        self.key = key
        self.args = args
        self.directory = args.get("directory") or key
        self.simulation_dir = os.path.join(args["simulation_dir"], self.directory)
        self.required_parameters = {
            "forcing": {"verify": verify.verify_forcing, "desc": "List of dicts describing the input forcing data"},
            "name": {"verify": verify.verify_string, "desc": "Name of the lake"},
            "elevation": {"verify": verify.verify_float, "desc": "Elevation of lake above sea level (m a.s.l)"},
            "surface_area": {"verify": verify.verify_float, "desc": "Surface area of the lake (km2)"},
            "trophic_state": {"verify": verify.verify_string,
                              "desc": "Trophic state of the lake e.g. Oligotrophic, Eutrophic"},
            "latitude": {"verify": verify.verify_float, "desc": "Latitude of the centroid of the lake (WGS 84)"},
            "longitude": {"verify": verify.verify_float, "desc": "Longitude of the centroid of the lake (WGS 84)"},
        }
        self.default_parameters = {
            "sediment_oxygen_uptake_rate": {"default": -33.0, "verify": verify.verify_float,
                                            "desc": "Sediment oxygen uptake rate for oxygen model"},
            "reference_date": {"default": "19810101", "verify": verify.verify_date,
                               "desc": "Reference date YYYYMMDD of the model"},
            "model_time_resolution": {"default": 300, "verify": verify.verify_integer,
                                      "desc": "Timestep of the model (s)"},
            "salinity": {"default": 0.15, "verify": verify.verify_float,
                         "desc": "Default salinity for intial conditions if not available in observations (ppt)"},
            "inflow_salinity": {"default": 0.15, "verify": verify.verify_float,
                                "desc": "Default salinity for all river inputs if not available in observations (ppt)"},
            "output_time_resolution": {"default": 10800, "verify": verify.verify_integer,
                                       "desc": "Output imestep of the model, should be evenly devisable by the model timestep (s)"},
        }
        self.optional_parameters = {
            "max_depth": {"verify": verify.verify_float, "desc": "Maximum depth of the lake (m)"},
            "grid_resolution": {"verify": verify.verify_float,
                                "desc": "Vertical resolution of the simulation grid (m)"},
            "output_depth_resolution": {"verify": verify.verify_float,
                                        "desc": "Vertical resolution of the output file (m)"},
            "bathymetry": {"verify": verify.verify_dict,
                           "desc": "Bathymetry data in the format { area: [12,13,...], depth: [0, 1,...] } where area is in m2 and depth in m"},
            "datalakes_id": {"verify": verify.verify_integer, "desc": "Datalakes ID for lake"},
            "datalakes_bathymetry": {"verify": verify.verify_bool, "desc": "Bathymetry available on Datalakes"},
            "inflows": {"verify": verify.verify_inflows,
                        "desc": "List of inflows described by dicts with discharge and temeperature"},
            "forcing_forecast": {"verify": verify.verify_forcing_forecast,
                                 "desc": "Dictionary proving source and model"},
            "absorption": {"verify": verify.verify_float,
                           "desc": "Absorption coefficient when observation data not available"},
        }
        self.forcing_parameters = {
            "Time": {"unit": "d", "description": "Time in days since reference date"},
            "u": {"unit": "m/s", "description": "Wind component West to East", "max_interpolate_gap": 7, "fill": "mean",
                  "min": -20, "max": 20},
            "v": {"unit": "m/s", "description": "Wind component South to North", "max_interpolate_gap": 7,
                  "fill": "mean", "min": -20, "max": 20},
            "Tair": {"unit": "°C", "description": "Air temperature adjusted to lake altitude", "max_interpolate_gap": 2,
                     "fill": "doy", "min": -42, "max": 42},
            "sol": {"unit": "W/m2", "description": "Solar irradiance", "max_interpolate_gap": 0.125, "fill": "doy",
                    "negative_to_zero": True, "max": 1200},
            "vap": {"unit": "mbar", "description": "Vapor pressure", "max_interpolate_gap": 2, "fill": "doy", "min": 1,
                    "max": 70},
            "cloud": {"unit": "-", "description": "Cloud cover from 0 to 1", "max_interpolate_gap": None, "fill": None,
                      "min": 0, "max": 1},
            "rain": {"unit": "m/hr", "description": "Precipitation", "max_interpolate_gap": 7, "fill": "mean",
                     "negative_to_zero": True},
        }
        self.inflow_parameters = {
            "depth": {"unit": "m",
                      "description": "Depth of inflow relative to top (river inflow) or surface (lake inflows)"},
            "Q": {"unit": "m3/s", "description": "Flow rate", "max_interpolate_gap": 5, "fill": "doy",
                  "negative_to_zero": True, "max": 1500},
            "T": {"unit": "°C", "description": "Temperature", "max_interpolate_gap": 5, "fill": "doy",
                  "negative_to_zero": True, "max": 30},
            "S": {"unit": "ppt", "description": "Salinity", "max_interpolate_gap": 5, "fill": "doy",
                  "negative_to_zero": True, "max": 0.5}
        }
        self.parameters = {k: v["default"] for k, v in self.default_parameters.items()}

        for key in self.required_parameters.keys():
            if key not in parameters:
                raise ValueError(
                    "Required parameter: {} not in parameters. {}".format(key, self.required_parameters[key]["desc"]))
            self.required_parameters[key]["verify"](parameters[key])
            self.parameters[key] = parameters[key]

        for key in parameters.keys():
            if key in self.default_parameters.keys():
                self.default_parameters[key]["verify"](parameters[key])
                self.parameters[key] = parameters[key]
            elif key in self.optional_parameters.keys():
                self.optional_parameters[key]["verify"](parameters[key])
                self.parameters[key] = parameters[key]
            else:
                self.parameters[key] = parameters[key]

        self.snapshot = args["snapshot"]
        self.parameters["reference_date"] = datetime.strptime(self.parameters["reference_date"], "%Y%m%d").replace(
            tzinfo=timezone.utc)
        self.start_date = self.parameters["reference_date"]
        self.forcing_start = self.parameters["reference_date"]
        self.forcing_end = self.parameters["reference_date"]
        self.end_date = datetime.now().replace(tzinfo=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        self.forecast = False
        self.forcing_data = None
        self.shading = None
        self.ensemble = False
        self.forecast_start = None
        self.ensemble_results = None
        self.ensemble_dir = os.path.join(self.simulation_dir, "ensemble")

        if os.path.exists(self.simulation_dir) and args["overwrite_simulation"]:
            shutil.rmtree(self.simulation_dir)
        if not os.path.exists(self.simulation_dir):
            os.makedirs(self.simulation_dir, exist_ok=True)
        if os.path.exists(os.path.join(self.simulation_dir, "Results")) and self.args["remove_existing_results"]:
            shutil.rmtree(os.path.join(self.simulation_dir, "Results"))
        os.makedirs(os.path.join(self.simulation_dir, "Results"), exist_ok=True)
        os.chmod(os.path.join(self.simulation_dir, "Results"), 0o777)

        if args["log"]:
            self.log = Logger(path=self.simulation_dir)
        else:
            self.log = Logger()

        self.log.initialise("Simstrat Operational - {}".format(self.key))
        self.log.inputs("Input Parameters", self.parameters)

    def process(self):
        try:
            self.create_bathymetry_file()
            self.create_grid_file()
            self.create_output_depths_file()
            self.create_output_time_resolution_file()
            if not self.set_simulation_run_period():
                return
            if self.snapshot:
                self.prepare_snapshot()
            self.create_initial_conditions_file()
            self.create_absorption_file()
            self.create_forcing_file()
            self.create_inflow_files()
            if self.args["couple_aed2"]:
                self.create_aed2_file()
            self.create_par_file()
            if self.args["run"]:
                self.run_simulation()
                if self.args["reset_date"]:
                    self.reset_date()
                self.ensemble_forecast()
                if self.args["post_process"]:
                    self.post_process()
                    if self.args["upload"]:
                        self.upload()
                if not self.args.get("keep_ensemble"):
                    self.clean_ensemble()
        except Exception as e:
            self.log.info(str(e))
            self.log.info(str(traceback.format_exc()))
            if not self.args["debug"]:
                self.log.info("Removing input and output files of failed run (debug=False)")
                for root, dirs, files in os.walk(self.simulation_dir):
                    for file in files:
                        if file.endswith(".dat") or file.endswith(".nml"):
                            os.remove(os.path.join(root, file))
            raise ValueError("Processing failed. See log for details.")

    def create_bathymetry_file(self):
        self.log.begin_stage("create_bathymetry_file")
        bathymetry_file = os.path.join(self.simulation_dir, "Bathymetry.dat")
        if os.path.exists(bathymetry_file):
            self.log.info("Bathymetry file exists, reading from file.", indent=1)
            bathymetry = bathymetry_from_file(bathymetry_file)
        else:
            if "bathymetry" in self.parameters:
                self.log.info("Bathymetry defined in parameters.", indent=1)
                bathymetry = self.parameters["bathymetry"]
            elif "datalakes_id" in self.parameters and "datalakes_bathymetry" in self.parameters and self.parameters["datalakes_bathymetry"]:
                self.log.info(
                    "Accessing bathymetry from Datalakes (id={})".format(self.parameters["datalakes_id"]),
                    indent=1)
                bathymetry = bathymetry_from_datalakes(self.parameters["datalakes_id"])
            elif "max_depth" in self.parameters and "surface_area" in self.parameters:
                self.log.info("Using surface_area and max_depth for a simple two-point bathymetry", indent=1)
                bathymetry = {"area": [self.parameters["surface_area"] * 10 ** 6, 0],
                              "depth": [0, self.parameters["max_depth"]]}
            else:
                raise Exception("At least one of the following parameters must be provided: bathymetry, "
                                "datalakes_id, max_depth and surface_area")
            write_bathymetry(bathymetry, bathymetry_file)
        self.parameters["max_depth"] = max(bathymetry["depth"])
        self.log.info("Max depth set to {}m".format(self.parameters["max_depth"]), indent=1)
        self.log.end_stage()

    def create_grid_file(self):
        self.log.begin_stage("create_grid_file")
        grid_file = os.path.join(self.simulation_dir, "Grid.dat")
        if os.path.exists(grid_file):
            self.log.info("Grid file exists, reading from file", indent=1)
            self.parameters["grid_cells"] = grid_from_file(grid_file)
        else:
            if "grid_resolution" not in self.parameters:
                if self.parameters["max_depth"] > 20:
                    self.parameters["grid_resolution"] = 0.5
                elif self.parameters["max_depth"] > 10:
                    self.parameters["grid_resolution"] = 0.25
                elif self.parameters["max_depth"] > 5:
                    self.parameters["grid_resolution"] = 0.125
                else:
                    self.parameters["grid_resolution"] = 0.05
            self.log.info("Grid resolution set to {} m".format(self.parameters["grid_resolution"]), indent=1)
            self.parameters["grid_cells"] = np.ceil(
                abs(self.parameters["max_depth"] / self.parameters["grid_resolution"]))
            if self.parameters["grid_cells"] > 1000:
                self.log.info('Grid cells limited to 1000', indent=1)
                self.parameters["grid_cells"] = 1000
            write_grid(self.parameters["grid_cells"], grid_file)
        self.log.end_stage()

    def create_output_depths_file(self):
        self.log.begin_stage("create_output_depths_file")
        output_depths_file = os.path.join(self.simulation_dir, "z_out.dat")
        if os.path.exists(output_depths_file):
            self.log.info("Output depth resolution file exists, skipping creation", indent=1)
        else:
            if self.parameters["max_depth"] > 20:
                self.parameters["output_depth_resolution"] = 1
            elif self.parameters["max_depth"] > 10:
                self.parameters["output_depth_resolution"] = 0.5
            elif self.parameters["max_depth"] > 5:
                self.parameters["output_depth_resolution"] = 0.25
            else:
                self.parameters["output_depth_resolution"] = 0.1
            self.log.info("Output depth resolution set to {} m".format(self.parameters["output_depth_resolution"]),
                          indent=1)
            depths = np.arange(0, self.parameters["max_depth"], self.parameters["output_depth_resolution"])
            write_output_depths(depths, output_depths_file)
        self.log.end_stage()

    def create_output_time_resolution_file(self):
        self.log.begin_stage("create_output_time_resolution_file")
        output_time_resolution_file = os.path.join(self.simulation_dir, "t_out.dat")
        if os.path.exists(output_time_resolution_file):
            self.log.info("Output time resolution file exists, skipping creation", indent=1)
        else:
            if not self.parameters["output_time_resolution"] % self.parameters["model_time_resolution"] == 0:
                raise Exception("Output time resolution must be a multiple of the model time resolution")
            output_time_steps = self.parameters["output_time_resolution"] / self.parameters["model_time_resolution"]
            write_output_time_resolution(output_time_steps, output_time_resolution_file)
        self.log.end_stage()

    def set_simulation_run_period(self):
        self.log.begin_stage("set_simulation_run_period")

        self.log.info("Retrieving forcing data extents", indent=1)
        self.forcing_start, self.forcing_end = metadata_from_forcing(self.parameters["forcing"], self.args["data_api"])
        self.log.info("Forcing timeframe: {} - {}".format(self.forcing_start, self.forcing_end), indent=2)

        if self.args["overwrite_start_date"]:
            overwrite_start_date = datetime.strptime(self.args["overwrite_start_date"], "%Y%m%d").replace(
                tzinfo=timezone.utc)
            if overwrite_start_date < self.forcing_start:
                raise ValueError("Overwrite start date is outside of available forcing data")
            else:
                self.log.info(
                    "Setting start date based on overwrite start date {}".format(self.args["overwrite_start_date"]),
                    indent=1)
                self.snapshot = False
                start_date = overwrite_start_date
        elif self.args["snapshot"]:
            if self.args["snapshot_date"]:
                self.log.info(
                    "Attempting to define start date by specific snapshot date {}".format(self.args["snapshot_date"]),
                    indent=1)
                if not os.path.exists(os.path.join(self.simulation_dir,
                                                   "simulation-snapshot_{}.dat".format(self.args["snapshot_date"]))):
                    self.log.info(
                        "Snapshot {} cannot be found, reverting to forcing period".format(self.args["snapshot_date"]),
                        indent=2)
                    self.snapshot = False
                    start_date = self.forcing_start
                else:
                    self.log.info("Snapshot {} located".format(self.args["snapshot_date"]), indent=2)
                    start_date = datetime.strptime(self.args["snapshot_date"], "%Y%m%d").replace(tzinfo=timezone.utc)
            else:
                self.log.info("Attempting to define start date by most recent snapshot", indent=1)
                snapshots = [f.split(".")[0].split("_")[-1] for f in os.listdir(self.simulation_dir) if
                             "simulation-snapshot_" in f]
                if len(snapshots) == 0:
                    self.log.info("No snapshots available, reverting to forcing period", indent=2)
                    self.snapshot = False
                    start_date = self.forcing_start
                else:
                    snapshots.sort()
                    self.log.info("Snapshot {} located".format(snapshots[-1]), indent=2)
                    self.args["snapshot_date"] = snapshots[-1].split(".")[0].split("_")[-1]
                    start_date = datetime.strptime(self.args["snapshot_date"], "%Y%m%d").replace(tzinfo=timezone.utc)
        else:
            start_date = self.forcing_start

        if start_date < self.parameters["reference_date"]:
            self.log.info("Start date cannot be before reference date. Setting to reference date.", indent=1)
            start_date = self.parameters["reference_date"]

        end_date = self.forcing_end
        if self.args["forecast"] and "forcing_forecast" in self.parameters:
            self.forecast = True
            today = datetime.now().replace(tzinfo=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            self.forecast_start = today
            end_date = today + timedelta(days=self.parameters["forcing_forecast"]["days"])
            self.log.info(
                "Using forecast to extend end date by {} days".format(self.parameters["forcing_forecast"]["days"]),
                indent=1)

        if self.args["overwrite_end_date"]:
            overwrite_end_date = datetime.strptime(self.args["overwrite_end_date"], "%Y%m%d").replace(
                tzinfo=timezone.utc)
            if overwrite_end_date > end_date:
                raise ValueError("Overwrite end date is outside of available forcing data")
            else:
                self.log.info(
                    "Setting end date based on overwrite end date {}".format(self.args["overwrite_start_date"]),
                    indent=1)
                end_date = overwrite_end_date

        if start_date == end_date:
            self.log.info("Start date equal to end date. Exiting without error.", indent=1)
            return False
        elif start_date > end_date:
            raise ValueError("Start date {} cannot be after end date {}".format(start_date, end_date))

        self.log.info("Model timeframe: {} - {}".format(start_date, end_date), indent=1)
        if self.snapshot:
            self.log.info("Model will be initialised from a snapshot", indent=1)
        else:
            self.log.info("Model will be initialised from initial conditions", indent=1)
        self.start_date = start_date
        self.end_date = end_date
        self.ensemble = self.ensemble_eligible()
        self.log.end_stage()
        return True

    def ensemble_eligible(self):
        """The ICON-CH2-EPS ensemble forecast needs a forecast in the run (any deterministic source, which remains the
        fallback), a forecast start inside the run, or at its start when the run restarts from a snapshot (the data
        assimilation forecast starts from the analysis at the forecast start), and snapshots enabled (every run leg
        restarts from the previous leg's snapshot). Lakes outside the ICON-CH2-EPS domain are caught when the members
        are downloaded, and a lake can opt out with "ensemble": false in its forcing_forecast.

        The members are used by post_process, or, with keep_ensemble, left in ensemble_dir for the caller (the data
        assimilation publishes them itself and then calls clean_ensemble)."""
        if not self.args.get("ensemble_forecast"):
            return False
        forcing_forecast = self.parameters.get("forcing_forecast") or {}
        reasons = []
        if not self.forecast:
            reasons.append("no forecast in this run")
        elif forcing_forecast.get("ensemble") is False:
            reasons.append("disabled for this lake in lake_parameters.json")
        elif not (self.start_date < self.forecast_start or (self.start_date == self.forecast_start and self.snapshot)) \
                or not self.forecast_start < self.end_date:
            reasons.append("forecast start {} is not inside the run".format(self.forecast_start))
        if not self.args["snapshot"]:
            reasons.append("snapshots are disabled")
        if self.args["overwrite_end_date"]:
            reasons.append("overwrite_end_date is set")
        if not self.args["post_process"] and not self.args.get("keep_ensemble"):
            reasons.append("post_process is off")
        if reasons:
            self.log.info("Ensemble forecast skipped: {}".format("; ".join(reasons)), indent=1)
            return False
        self.log.info("Ensemble forecast enabled from {}".format(self.forecast_start), indent=1)
        return True

    def prepare_snapshot(self):
        self.log.begin_stage("prepare_snapshot")
        snapshot = os.path.join(self.simulation_dir, "simulation-snapshot_{}.dat".format(self.args["snapshot_date"]))
        self.log.info("Using snapshot: {}".format(snapshot), indent=1)
        shutil.copy(snapshot, os.path.join(self.simulation_dir, "Results", 'simulation-snapshot.dat'))
        self.log.end_stage()

    def create_initial_conditions_file(self):
        self.log.begin_stage("create_initial_conditions_file")
        self.log.info("Attempting to generate initial conditions from observation data", indent=1)
        profile = initial_conditions_from_observations(self.args["observations_dir"],
                                                       self.key,
                                                       self.start_date,
                                                       self.parameters["max_depth"],
                                                       self.log,
                                                       salinity=self.parameters["salinity"])
        if profile and "start_date" in profile and profile["start_date"] != self.start_date:
            shifted = profile["start_date"]
            if shifted >= self.end_date or shifted >= self.forcing_end:
                self.log.warning("Observation profile at {} is at or after end of simulation/forcing window; "
                                 "ignoring profile and using default initial conditions".format(shifted))
                profile = False
            elif not self.snapshot:
                shifted = shifted.replace(minute=0, second=0, microsecond=0)
                self.log.info("Shifting model start_date from {} to {} to match observation profile".format(
                    self.start_date, shifted), indent=1)
                self.start_date = shifted
        if not profile:
            self.log.info("Attempting to generate climatology profile from observation data",
                          indent=1)
            profile = climatology_initial_conditions_from_observations(self.args["observations_dir"],
                                                                       self.key,
                                                                       self.start_date,
                                                                       self.parameters["max_depth"],
                                                                       self.log,
                                                                       salinity=self.parameters["salinity"])
        if not profile:
            self.log.info("Failed to generate initial conditions from observation data, generating default profile",
                          indent=1)
            doy = self.start_date.timetuple().tm_yday
            profile = default_initial_conditions(doy, self.parameters["elevation"], self.parameters["max_depth"],
                                                 salinity=self.parameters["salinity"])
        write_initial_conditions(profile["depth"], profile["temperature"], profile["salinity"], self.simulation_dir)
        if self.args["couple_aed2"]:
            depths, oxygen = compute_initial_oxygen(profile["temperature"][0], self.parameters["max_depth"],
                                                    self.parameters["elevation"])
            write_initial_oxygen(depths, oxygen, self.simulation_dir)
        self.log.end_stage()

    def create_forcing_file(self):
        self.log.begin_stage("create_forcing_file")
        forcing_data = download_forcing_data(self.forcing_parameters,
                                             self.start_date,
                                             self.end_date,
                                             self.parameters["forcing"],
                                             self.forecast,
                                             self.parameters.get('forcing_forecast', False),
                                             self.parameters["elevation"],
                                             self.parameters["latitude"],
                                             self.parameters["longitude"],
                                             self.parameters["reference_date"],
                                             self.args["data_api"],
                                             self.args["visualcrossing_key"],
                                             self.log)
        self.shading = load_shading(self.args["repo_dir"], self.key) if self.args.get("topography_shading", True) else None
        if self.shading is not None:
            self.log.info("Applying topographic shading to the direct solar radiation", indent=1)
            forcing_data["sol"]["data"] = shade_solar_radiation(forcing_data["Time"]["data"], forcing_data["sol"]["data"],
                                                                forcing_data["cloud"]["data"], self.shading,
                                                                self.parameters["reference_date"])
        forcing_data = quality_assurance_forcing_data(forcing_data, self.log)
        self.log.info("Interpolating small data gaps", indent=1)
        forcing_data = interpolate_forcing_data(forcing_data)
        self.log.info("Filling large data gaps", indent=1)
        forcing_data = fill_forcing_data(forcing_data, self.simulation_dir, self.snapshot,
                                         self.parameters["reference_date"], self.log)
        self.log.info("Writing forcing data.", indent=1)
        write_forcing_data(forcing_data, self.simulation_dir, self.args["merge_inputs"], self.log)
        self.forcing_data = forcing_data
        self.log.end_stage()

    def create_inflow_files(self):
        self.log.begin_stage("create_inflow_files")
        if "inflows" in self.parameters and len(self.parameters["inflows"]) > 0:
            self.log.info("Processing {} inflows".format(len(self.parameters["inflows"])), indent=1)
            self.parameters["inflow_mode"] = 2
            inflow_data = collect_inflow_data(self.parameters["inflows"], self.parameters["inflow_salinity"],
                                              self.start_date, self.end_date, self.parameters["reference_date"],
                                              self.simulation_dir, self.args["data_api"], self.log)
            inflow_data = quality_assurance_inflow_data(inflow_data, self.inflow_parameters, self.log)
            self.log.info("Interpolating small data gaps", indent=1)
            inflow_data = interpolate_inflow_data(inflow_data, self.inflow_parameters)
            self.log.info("Filling large data gaps", indent=1)
            inflow_data = fill_inflow_data(inflow_data, self.inflow_parameters, self.simulation_dir, self.snapshot,
                                           self.parameters["reference_date"], self.log)
            if len(inflow_data["surface_inflows"]) > 3:
                inflow_data["surface_inflows"] = merge_surface_inflows(inflow_data["surface_inflows"])
            write_inflows(2, self.simulation_dir, self.args["merge_inputs"], self.log, inflow_data=inflow_data)
            if self.args["couple_aed2"]:
                self.log.info("Computing oxygen saturation", indent=1)
                inflow_data = compute_oxygen_inflows(inflow_data, self.parameters["elevation"])
                self.log.info("Creating oxygen inflow file", indent=1)
                write_oxygen_inflows(self.simulation_dir, self.args["merge_inputs"], inflow_data=inflow_data)
        else:
            self.log.info("No inflows, producing default files", indent=1)
            self.parameters["inflow_mode"] = 0
            write_inflows(0, self.simulation_dir, self.args["merge_inputs"], self.log)
            if self.args["couple_aed2"]:
                write_oxygen_inflows(self.simulation_dir, self.args["merge_inputs"])
        write_outflow(self.simulation_dir)
        self.log.end_stage()

    def create_absorption_file(self):
        self.log.begin_stage("create_absorption_file")
        self.log.info("Attempting to generate absorption from observation data", indent=1)
        absorption = absorption_from_observations(self.key, self.start_date, self.end_date, self.args["data_api"],
                                                  self.parameters["reference_date"])
        if not absorption:
            self.log.info("Failed to generate absorption from observation data, generating default absorption",
                          indent=1)
            absorption = default_absorption(self.parameters["trophic_state"], self.parameters["elevation"],
                                            self.start_date, self.end_date, self.parameters.get("absorption", False),
                                            self.parameters["reference_date"])
        write_absorption(absorption, os.path.join(self.simulation_dir, "Absorption.dat"), self.args["merge_inputs"], self.log)
        self.log.end_stage()

    def create_aed2_file(self):
        self.log.begin_stage("create_aed2_file")
        self.log.info("Create AED2 configuration file.", indent=1)
        create_aed_configuration_file(self.simulation_dir, self.parameters["sediment_oxygen_uptake_rate"], self.args["repo_dir"])
        self.log.end_stage()

    def create_par_file(self):
        self.log.begin_stage("create_par_file")
        file_path = os.path.join(self.args["repo_dir"], "par", "simstrat_{}.par".format(self.args["simstrat_version"]))
        if not os.path.exists(file_path):
            raise ValueError(
                "Unable to locate default PAR file for Simstrat version {}".format(self.args["simstrat_version"]))
        self.log.info("Updating default PAR file for {}".format(self.args["simstrat_version"]), indent=1)
        par = update_par_file(self.args["simstrat_version"], file_path, self.start_date, self.end_date,
                              self.args["snapshot"], self.parameters, self.args, self.log)
        self.log.info("Writing PAR file for {}".format(self.args["simstrat_version"]), indent=1)
        write_par_file(self.args["simstrat_version"], par, self.simulation_dir)
        self.log.end_stage()

    def docker_command(self, directory):
        if self.args["docker_dir"]:
            directory = os.path.join(self.args["docker_dir"], os.path.relpath(directory, self.args["repo_dir"]))
        return "docker run --rm --user $(id -u):$(id -g) -v {}:/simstrat/run eawag/simstrat:{} Settings.par".format(
            directory, self.args["simstrat_version"])

    def run_simulation(self):
        self.log.begin_stage("run_simulation")
        command = self.docker_command(self.simulation_dir)
        month_beginning = self.forcing_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        snapshot_path = os.path.join(self.simulation_dir, "Results", "simulation-snapshot.dat")
        split_month = self.args["snapshot"] and self.args["monthly_snapshot"] and month_beginning != self.start_date
        splits = [month_beginning] if split_month else []
        if self.ensemble:
            if os.path.exists(self.ensemble_dir):
                shutil.rmtree(self.ensemble_dir)
            os.makedirs(self.ensemble_dir)
            if self.forecast_start == self.start_date:
                # The run restarts from a snapshot at the forecast start: the members restart from the same one
                shutil.copy(snapshot_path, os.path.join(self.ensemble_dir, "snapshot.dat"))
            elif self.forecast_start not in splits:
                splits.append(self.forecast_start)
            splits.sort()
        if splits:
            self.log.info("Splitting into {} runs to create correct snapshots".format(len(splits) + 1), indent=1)
            leg_start = self.start_date
            for split in splits + [self.end_date]:
                self.log.info("Running from {} - {}".format(leg_start, split), indent=1)
                overwrite_par_file_dates(os.path.join(self.simulation_dir, "Settings.par"), leg_start, split,
                                         self.parameters["reference_date"], split=split != self.end_date)
                run_subprocess(command)
                if split_month and split == month_beginning:
                    snapshot_out_path = os.path.join(self.simulation_dir,
                                                     "simulation-snapshot_{}.dat".format(month_beginning.strftime("%Y%m%d")))
                    shutil.copy(snapshot_path, snapshot_out_path)
                if self.ensemble and split == self.forecast_start:
                    shutil.copy(snapshot_path, os.path.join(self.ensemble_dir, "snapshot.dat"))
                leg_start = split
            if not self.args["monthly_snapshot"]:
                # Only the ensemble splits these runs: keep the end snapshot as the single run below does
                shutil.copy(snapshot_path, os.path.join(
                    self.simulation_dir, "simulation-snapshot_{}.dat".format(self.end_date.strftime("%Y%m%d"))))
            os.remove(snapshot_path)
        else:
            self.log.info("Running from {} - {}".format(self.start_date, self.end_date), indent=1)
            run_subprocess(command)
            if os.path.exists(snapshot_path):
                if not self.args["monthly_snapshot"]:
                    snapshot_out_path = os.path.join(self.simulation_dir, "simulation-snapshot_{}.dat".format(self.end_date.strftime("%Y%m%d")))
                    shutil.copy(snapshot_path, snapshot_out_path)
                os.remove(snapshot_path)
        self.log.end_stage()

    def post_process(self):
        self.log.begin_stage("post_process")
        inputs = {"start_date": self.start_date,
                  "folder": os.path.join(self.simulation_dir, "Results"),
                  "version": self.args["simstrat_version"],
                  "parameters": self.parameters}
        if self.forecast:
            inputs["forecast_start"] = self.forecast_start.isoformat()
        if self.forecast:
            inputs["forecast_source"] = self.deterministic_forecast_source()
        if self.ensemble_results:
            inputs["ensemble"] = self.ensemble_results
        input_file = os.path.join(self.simulation_dir, "inputs.json")
        self.log.info("Exporting parameters to file", indent=1)
        json_data = json.dumps(inputs, default=serializer, indent=2)
        with open(input_file, 'w') as file:
            file.write(json_data)
        script = os.path.abspath(os.path.join(self.args["simulation_dir"], "..", "src", "functions", "postprocess.py"))
        command = "python {} {}".format(script, self.simulation_dir)
        self.log.info("Running: {}".format(command), indent=1)
        run_subprocess(command)
        os.remove(input_file)
        self.log.end_stage()

    def deterministic_forecast_source(self):
        """Label for the forecast published when the ensemble isn't used."""
        source = self.parameters["forcing_forecast"]["source"]
        model = self.parameters["forcing_forecast"].get("model") or ""  # VisualCrossing lakes have "model": false
        if source.lower() == "meteoswiss" and model.lower() == "icon":
            return "Alplakes icon-ch2-eps ensemble mean"
        if source.lower() == "visualcrossing":
            return "VisualCrossing"
        return "{} {}".format(source, model).strip()

    def ensemble_forecast(self):
        """Run every ICON-CH2-EPS member from the forecast-start snapshot. On success, self.ensemble_results tells
        post_process to publish the median run; on any failure the ensemble-mean forecast is published as before."""
        if not self.ensemble:
            return
        self.log.begin_stage("ensemble_forecast")
        try:
            self.ensemble_results = self.run_ensemble()
        except Exception as e:
            self.ensemble_results = None
            self.log.warning("Ensemble forecast failed, publishing the ensemble-mean forecast instead: {}".format(e), indent=1)
            self.log.info(str(traceback.format_exc()))
            if self.args["debug"]:
                raise
        self.log.end_stage()

    def run_ensemble(self):
        snapshot = os.path.join(self.ensemble_dir, "snapshot.dat")
        if not os.path.exists(snapshot):
            raise ValueError("Forecast-start snapshot not found: {}".format(snapshot))
        members = meteodata_forecast_members(self.parameters["elevation"], self.parameters["latitude"],
                                             self.parameters["longitude"], self.parameters["reference_date"],
                                             self.forecast_start, self.args["data_api"], self.log)
        self.log.info("Preparing {} member runs".format(len(members)), indent=1)
        member_dirs = {member: self.prepare_member(member, df, snapshot) for member, df in members}

        def run_member(member):
            try:
                run_subprocess(self.docker_command(member_dirs[member]))
                return member, None
            except Exception as e:
                return member, str(e)

        self.log.info("Running members with {} workers".format(self.args["ensemble_workers"]), indent=1)
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.args["ensemble_workers"]) as executor:
            outcomes = list(executor.map(run_member, member_dirs.keys()))
        succeeded = sorted(member for member, error in outcomes if error is None)
        for member, error in outcomes:
            if error is not None:
                self.log.warning("Member {} failed: {}".format(member, error[-400:]), indent=2)
        self.log.info("{} of {} members succeeded".format(len(succeeded), len(members)), indent=1)
        if len(succeeded) < self.args["ensemble_min_members"]:
            raise ValueError("Only {} members succeeded, {} required".format(
                len(succeeded), self.args["ensemble_min_members"]))
        return {"forecast_start": self.forecast_start.isoformat(),
                "model": "ICON-CH2-EPS",
                "members": succeeded,
                "results": [os.path.join(member_dirs[member], "Results") for member in succeeded]}

    def prepare_member(self, member, member_df, snapshot):
        """Member directory: inputs hard-linked from the lake directory, its own Forcing.dat, the forecast-start
        snapshot and a par file that continues from it until the end date.

        Inflow (Qin/Tin/Sin, AED2_inflow) and absorption files must stay identical to the base run's: on a restart
        Simstrat resumes them by skipping the number of lines recorded in the snapshot, not by time, so a shortened
        file is silently read as zero inflow. Forcing.dat is read by time and can be replaced."""
        member_dir = os.path.join(self.ensemble_dir, "member_{:02d}".format(member))
        os.makedirs(member_dir)
        skip = {"Forcing.dat", "Results", "ensemble", "inputs.json"}
        for name in os.listdir(self.simulation_dir):
            source = os.path.join(self.simulation_dir, name)
            if name in skip or name.startswith("simulation-snapshot_") or name.endswith(".log"):
                continue
            if os.path.isdir(source):
                shutil.copytree(source, os.path.join(member_dir, name), copy_function=link_or_copy)
            else:
                link_or_copy(source, os.path.join(member_dir, name))
        if self.shading is not None:
            member_df = member_df.copy()
            member_df["sol"] = shade_solar_radiation(member_df["Time"], member_df["sol"], member_df["cloud"], self.shading,
                                                     self.parameters["reference_date"])
        forcing = member_forcing_data(self.forcing_data, member_df, self.forecast_start,
                                      self.parameters["reference_date"])
        forcing = quality_assurance_forcing_data(forcing, QuietLog())
        forcing = interpolate_forcing_data(forcing)
        write_forcing_data(forcing, member_dir, False, QuietLog())
        results = os.path.join(member_dir, "Results")
        os.makedirs(results)
        os.chmod(results, 0o777)
        shutil.copy(snapshot, os.path.join(results, "simulation-snapshot.dat"))
        par_file = os.path.join(member_dir, "Settings.par")
        os.remove(par_file)
        with open(os.path.join(self.simulation_dir, "Settings.par")) as f:
            par = json.load(f)
        par["Simulation"]["Continue from last snapshot"] = True
        with open(par_file, "w") as f:
            json.dump(par, f, indent=4)
        overwrite_par_file_dates(par_file, self.forecast_start, self.end_date, self.parameters["reference_date"])
        return member_dir

    def clean_ensemble(self):
        if os.path.exists(self.ensemble_dir) and not self.args["debug"]:
            shutil.rmtree(self.ensemble_dir)

    def upload(self):
        self.log.begin_stage("upload")
        local_folder = os.path.join(self.simulation_dir, "Results", "netcdf")
        remote_folder = os.path.join(self.args["results_folder_api"], self.key)
        upload_files(local_folder, remote_folder, self.args["server_host"], self.args["server_user"],
                     self.args["server_password"], self.log)
        self.log.end_stage()

    def reset_date(self):
        self.log.begin_stage("reset_date")
        if self.snapshot:
            start_date = self.forcing_start
            if start_date < self.parameters["reference_date"]:
                start_date = self.parameters["reference_date"]
            overwrite_par_file_dates(os.path.join(self.simulation_dir, "Settings.par"), start_date, self.end_date, self.parameters["reference_date"])
        self.log.end_stage()
