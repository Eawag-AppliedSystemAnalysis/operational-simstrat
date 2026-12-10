import os
import re
import sys
import json
from functions import verify


class Config(object):
    def __init__(self):
        self.repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[0])))
        self.lake_parameters_dir = os.path.join(self.repo_dir, "static", "lake_parameters.json")
        self.lake_parameters = self.parse_lake_parameters()
        self.default_args = {
            "lakes": {"default": [k['key'] for k in self.lake_parameters], "verify": verify.verify_list, "desc": "List of lake keys to be processed"},
            "simulation_dir": {"default": os.path.join(self.repo_dir, "runs"), "verify": verify.verify_path, "desc": "Path to the simulation directory"},
            "directory": {"default": False, "verify": verify.verify_string, "desc": "Name of the run folder inside simulation_dir; defaults to the lake key when not set"},
            "observations_dir": {"default": os.path.join(self.repo_dir, "observations"), "verify": verify.verify_string, "desc": "Folder containing {key}.csv initial-condition profiles per lake"},
            "simstrat_version": {"default": "3.1", "verify": verify.verify_string, "desc": "Version of Simstrat"},
            "couple_aed2": {"default": True, "verify": verify.verify_bool, "desc": "Couple water quality model AED2"},
            "forecast": {"default": True, "verify": verify.verify_bool, "desc": "Forecast values using meteo forecast"},
            "ensemble_forecast": {"default": False, "verify": verify.verify_bool, "desc": "Run every ICON-CH2-EPS member for the forecast days and publish the median run with T_p10/T_p90 (MeteoSwiss ICON lakes only, falls back to the ensemble-mean forecast)"},
            "ensemble_workers": {"default": 4, "verify": verify.verify_integer, "desc": "Ensemble members run concurrently per lake"},
            "ensemble_min_members": {"default": 18, "verify": verify.verify_integer, "desc": "Minimum successful members required to publish the ensemble forecast"},
            "max_workers": {"default": 5, "verify": verify.verify_integer, "desc": "Number of parallel workers"},
            "snapshot": {"default": True, "verify": verify.verify_bool, "desc": "Restart run from snapshot if available"},
            "snapshot_date": {"default": False, "verify": verify.verify_date, "desc": "Snapshot date YYYYMMDD defaults to most recent"},
            "monthly_snapshot": {"default": False, "verify": verify.verify_bool, "desc": "Split runs to make snapshot end of previous month"},
            "data_api": {"default": "http://eaw-alplakes2.eawag.wroot.emp-eaw.ch:8000", "verify": verify.verify_string, "desc": "Base URL for the Alplakes API"},
            "log": {"default": True, "verify": verify.verify_bool, "desc": "Output log to file"},
            "run": {"default": True, "verify": verify.verify_bool, "desc": "Run simulations"},
            "post_process": {"default": True, "verify": verify.verify_bool, "desc": "Post process simulation"},
            "reset_date": {"default": False, "verify": verify.verify_bool, "desc": "Reset date to simulation beginning after snapshot run"},
            "merge_inputs": {"default": True, "verify": verify.verify_bool, "desc": "Merge input files with existing if available"},
            "remove_existing_results": {"default": True, "verify": verify.verify_bool, "desc": "Remove existing results when re-running"},
            "upload": {"default": False, "verify": verify.verify_bool, "desc": "Upload results to server"},
            "server_host": {"default": "eaw-alplakes2", "verify": verify.verify_string, "desc": "Upload server host name"},
            "server_user": {"default": "alplakes", "verify": verify.verify_string, "desc": "Upload server user name"},
            "server_password": {"default": False, "verify": verify.verify_string, "desc": "Upload server password"},
            "visualcrossing_key": {"default": False, "verify": verify.verify_string, "desc": "Visual Crossing API key"},
            "debug": {"default": False, "verify": verify.verify_bool, "desc": "Raise any errors in code for easier debugging"},
            "docker_dir": {"default": False, "verify": verify.verify_string, "desc": "Repository path in base filesystem for when code is run in docker container"},
            "overwrite_simulation": {"default": False, "verify": verify.verify_bool, "desc": "Remove existing simulation files and run full simulation"},
            "overwrite_start_date": {"default": False, "verify": verify.verify_date, "desc": "Overwrites the default start date and initialises from initial conditions and NOT a snapshot YYYYMMDD"},
            "overwrite_end_date": {"default": False, "verify": verify.verify_date, "desc": "Overwrite the default end date YYYYMMDD"},
            "results_folder_api": {"default": "/nfsmount/filesystem/media/1dsimulations/simstrat/results", "verify": verify.verify_string, "desc": "Server path to upload results"},
        }
        self.args = {k: v["default"] for k, v in self.default_args.items()}
        self.args["lake_parameters_dir"] = self.lake_parameters_dir

    def load(self, arg_file, overwrite_args):
        if arg_file:
            try:
                with open(arg_file) as f:
                    args = json.load(f)
            except Exception:
                raise ValueError("Failed to parse {}. Verify it is a valid json file.")
            for key in args.keys():
                if key in self.default_args:
                    self.default_args[key]["verify"](args[key])
                self.args[key] = args[key]
        if isinstance(overwrite_args, dict):
            for key in overwrite_args.keys():
                if key in self.default_args:
                    self.default_args[key]["verify"](overwrite_args[key])
                self.args[key] = overwrite_args[key]

        default_lakes = [k['key'] for k in self.lake_parameters]
        for lake in self.args["lakes"]:
            if lake not in default_lakes:
                raise ValueError('Lake key "{}" does not exist in lake_parameters.json, please select a different lake '
                                 'or add its properties to lake_parameters.json'.format(lake))
        lake_parameters = [lake for lake in self.lake_parameters if lake['key'] in self.args["lakes"]]
        self.args["repo_dir"] = self.repo_dir
        return self.args, lake_parameters

    def parse_lake_parameters(self):
        with open(self.lake_parameters_dir) as f:
            lake_parameters = json.load(f)
        return lake_parameters

class CalibratorConfig(Config):
    def __init__(self, *args, **kwargs):
        super(CalibratorConfig, self).__init__(*args, **kwargs)
        self.default_args["calibration_dir"] = {"default": os.path.join(self.repo_dir, "calibration"),
                                                "verify": verify.verify_path,
                                                "desc": "Path to the calibration directory"}
        self.default_args["observation_dir"] = {"default": os.path.join(self.repo_dir, "lake-calibrator", "observations"),
                                                "verify": verify.verify_path,
                                                "desc": "Path to the observations directory"}
        self.default_args["agents"] = {"default": 3, "verify": verify.verify_integer, "desc": "Number of PEST agents"}
        self.default_args["download_observations"] = {"default": False, "verify": verify.verify_bool, "desc": "Download observations"}
        self.default_args["observations_url"] = {"default": False, "verify": verify.verify_string, "desc": "Link to download observations"}
        self.default_args["calibration_parameters"] = {"default": ["a_seiche", "f_wind", "p_lw", "p_absorb", "p_sw_ice"], "verify": verify.verify_name_list,
                                                       "desc": "Calibrated model parameters (available: a_seiche, f_wind, p_lw, p_absorb, p_sw_ice, snow_temp)"}
        self.default_args["fixed_parameters"] = {"default": {"snow_temp": 1.0, "beta_sol": 0.55}, "verify": verify.verify_dict,
                                                 "desc": "Model parameters fixed for all lakes, also stored in lake_parameters.json"}
        self.default_args["calibration_start"] = {"default": "neutral", "verify": verify.verify_string,
                                                  "desc": "Start values: neutral (the same for all lakes) or previous (lake_parameters.json)"}
        self.default_args["absorb_bounds"] = {"default": "secchi", "verify": verify.verify_string,
                                              "desc": "p_absorb bounds: secchi (from the number of Secchi depths in the calibration period) or fixed (0.5-1.5)"}
        self.default_args["cmaes"] = {"default": {"population": 12, "max_generations": 30, "stop_relative": 0.005, "stop_generations": 3, "seed": 1},
                                      "verify": verify.verify_cmaes,
                                      "desc": "CMA-ES phase before PEST (lake-calibrator option cmaes), false to switch off"}
        self.default_args["derivative_increment"] = {"default": 0.05, "verify": verify.verify_float, "desc": "PEST derivative increment (relative)"}
        self.default_args["derivative_method"] = {"default": "always_3", "verify": verify.verify_string,
                                                  "desc": "PEST derivatives: switch, switch_5, always_2, always_3 (central) or always_5"}
        self.args = {k: v["default"] for k, v in self.default_args.items()}
        self.args["lake_parameters_dir"] = self.lake_parameters_dir


def assimilation_config_path(repo_dir, key):
    return os.path.join(repo_dir, "static", "assimilation", "{}.json".format(key))


def save_assimilation_config(repo_dir, key, cfg):
    """Write a lake's data-assimilation setup, with lists of numbers kept on one line."""
    text = json.dumps(cfg, indent=4)
    text = re.sub(r"\[\s*([-+\d.eE,\s]+?)\s*\]",
                  lambda m: "[" + ", ".join(x.strip() for x in m.group(1).split(",")) + "]", text)
    with open(assimilation_config_path(repo_dir, key), "w") as f:
        f.write(text + "\n")


def load_assimilation_config(repo_dir, key):
    """The lake's data-assimilation setup, static/assimilation/<key>.json. Checks what this
    pipeline relies on; the submodule validates the run settings themselves when a run starts."""
    path = assimilation_config_path(repo_dir, key)
    if not os.path.isfile(path):
        raise ValueError('Lake "{}" has no data-assimilation setup: add {} (see the Data Assimilation section of README.md).'
                         .format(key, os.path.relpath(path, repo_dir)))
    with open(path) as f:
        cfg = json.load(f)
    runs = cfg.get("runs")
    if isinstance(runs, dict):
        runs = cfg["runs"] = {k: v for k, v in runs.items() if not k.startswith("_")}   # "_" keys are comments
    if not isinstance(runs, dict) or not runs:
        raise ValueError('{}: no runs under "runs" (e.g. "python_enkf": {{"engine": "python", '
                         '"algorithm": "EnKF", "n_members": 20}}).'.format(path))
    for run_key, run in runs.items():
        missing = [k for k in ("engine", "algorithm", "n_members") if k not in run]
        if missing:
            raise ValueError('{}: run "{}" is missing {}.'.format(path, run_key, missing))
    observations = cfg.get("observations") or {}
    if not observations.get("source"):
        raise ValueError('{}: "observations" has no "source" to fetch from.'.format(path))
    if "perturbations" not in cfg:
        raise ValueError('{}: no "perturbations" (the AR(1) forcing calibration; fit it with '
                         'src/assimilation_tools/fit_perturbation.py).'.format(path))
    return cfg


class AssimilatorConfig(Config):
    def __init__(self, *args, **kwargs):
        super(AssimilatorConfig, self).__init__(*args, **kwargs)
        # Per-lake settings (runs, observations, sigma_obs, perturbations) live in
        # static/assimilation/<lake>.json, see load_assimilation_config.
        self.default_args["first_da_date"] = {"default": False, "verify": verify.verify_date,
                                              "desc": "Cold-start: earliest date to assimilate YYYYMMDD (defaults to earliest observation)"}
        self.default_args["da_end_date"] = {"default": False, "verify": verify.verify_date,
                                            "desc": "Run day YYYYMMDD: assimilate up to 00:00 UTC of this day and forecast from there (defaults to today). Observations from the run day itself are never assimilated"}
        self.default_args["first_obs_date"] = {"default": False, "verify": verify.verify_date,
                                               "desc": "Earliest date to collect observations YYYYMMDD; observations before this are discarded (defaults to all available)"}
        self.default_args["spinup_years"] = {"default": False, "verify": verify.verify_integer,
                                             "desc": "Cold-start: if set, spin up this many years before the first assimilation date instead of from the start of the meteo data"}
        self.default_args["max_assimilation_workers"] = {"default": False, "verify": verify.verify_integer,
                                                         "desc": "Ensemble members run concurrently within a lake's assimilation (default: all at once). Separate from max_workers, which parallelises lakes."}
        self.default_args["openda_bin"] = {"default": False, "verify": verify.verify_string,
                                           "desc": "Path to the OpenDA bin/ directory (e.g. .../openda_3.4.0/bin), used by runs with engine \"openda\"; if unset, oda_run.sh must already be on PATH"}
        self.args = {k: v["default"] for k, v in self.default_args.items()}
        self.args["lake_parameters_dir"] = self.lake_parameters_dir