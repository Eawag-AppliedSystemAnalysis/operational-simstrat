# -*- coding: utf-8 -*-
import os
import sys
import json
import math
import shutil
import argparse
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from functions.verify import verify_arg_file
from functions.parallel import run_parallel_tasks
from functions.general import process_args, edit_parameters, download_observations, run_subprocess
from functions.log import Logger
from configuration import CalibratorConfig
from model import Simstrat

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..', "lake-calibrator", "src")))
from calibrate import calibrator

# Calibration parameters: PEST bounds, neutral start value and transformation. a_seiche spans 4.7 decades and is
# calibrated in log space (in linear space PEST hardly resolves values below ~0.01).
PARAMETERS = {
    "a_seiche": {"min": 1e-5, "max": 0.5, "neutral": 0.005, "transform": "log"},
    "f_wind": {"min": 0.10, "max": 1.75, "neutral": 1.0},
    "p_lw": {"min": 0.80, "max": 1.20, "neutral": 1.0},
    "p_absorb": {"min": 0.50, "max": 1.50, "neutral": 1.0},
    "p_sw_ice": {"min": 0.50, "max": 1.10, "neutral": 1.0},
    "snow_temp": {"min": 0.0, "max": 3.0, "neutral": 2.0},
}
# Parameters without effect on lakes without regular ice: fixed at their neutral value there
ICE_PARAMETERS = ["snow_temp", "p_sw_ice"]
# Lakes with regular ice: flag "regular_ice" in lake_parameters.json, set with this criterion from runs with the
# calibrated parameters (2026): ice on at least ICE_MIN_DAYS days in at least ICE_MIN_SHARE of the complete winters. Loose
# on purpose: it includes lakes that freeze for weeks only in cold winters, where p_sw_ice matters. Without the flag, one
# model run decides with the same criterion, with the lake's previous parameters (neutral values where there are none).
ICE_MIN_DAYS = 14
ICE_MIN_SHARE = 1 / 3
ABSORB_K = 0.9           # Secchi bounds of p_absorb: exp(+-ABSORB_K / sqrt(N)), N measured Secchi depths


def calibration_parameter_names(args):
    names = args["calibration_parameters"]
    if isinstance(names, str):
        names = [n.strip() for n in names.split(",") if n.strip()]
    for name in names:
        if name not in PARAMETERS:
            raise ValueError("Unknown calibration parameter {} (available: {})".format(name, ", ".join(PARAMETERS)))
        if name in args["fixed_parameters"]:
            raise ValueError("{} is both calibrated and fixed".format(name))
    return names


def update_settings(simulation_dir, values):
    """Write model parameters into Settings.par of the simulation folder."""
    file = os.path.join(simulation_dir, "Settings.par")
    with open(file) as f:
        par = json.load(f)
    par["ModelParameters"].update(values)
    with open(file, "w") as f:
        json.dump(par, f, indent=4)


def secchi_count(simulation_dir, reference_date, start, end):
    """Number of measured Secchi depths in Absorption.dat from start to before end. Not counted: the monthly climatology
    that fills the gaps (on the 15th at 00:00) and the padding value at the simulation end (end itself)."""
    n = 0
    with open(os.path.join(simulation_dir, "Absorption.dat")) as f:
        lines = f.read().splitlines()[3:]
    for line in lines:
        c = line.split()
        if len(c) < 2:
            continue
        t = reference_date + timedelta(days=float(c[0]))
        if start <= t < end and not (t.day == 15 and t.hour == 0 and t.minute == 0):
            n += 1
    return n


def absorb_bounds(simulation_dir, reference_date, start, end):
    """p_absorb bounds from the number N of measured Secchi depths in the calibration period: exp(+-0.9/sqrt(N)) (95 %
    range of the representativeness error of N Secchi depths), clipped to the full range; full range for N = 0."""
    n = secchi_count(simulation_dir, reference_date, start, end)
    full = PARAMETERS["p_absorb"]
    if n == 0:
        return full["min"], full["max"], n
    h = ABSORB_K / math.sqrt(n)
    return max(full["min"], math.exp(-h)), min(full["max"], math.exp(h)), n


def has_regular_ice(model, values, log_dir):
    """One model run in a copy of the simulation folder with the given parameters (fallback for lakes without the
    "regular_ice" flag): True if at least ICE_MIN_SHARE of the complete winters have ice on at least ICE_MIN_DAYS days."""
    d = os.path.join(log_dir, "icecheck")
    if os.path.exists(d):
        shutil.rmtree(d)
    shutil.copytree(model.simulation_dir, d, ignore=shutil.ignore_patterns("Results", "simulation-snapshot*"))
    os.makedirs(os.path.join(d, "Results"))
    with open(os.path.join(d, "Settings.par")) as f:
        par = json.load(f)
    par["Output"]["Variables"] = sorted(set(par["Output"]["Variables"]) | {"TotalIceH"})
    par["Simulation"]["Continue from last snapshot"] = False
    par["ModelParameters"].update(values)
    with open(os.path.join(d, "Settings.par"), "w") as f:
        json.dump(par, f, indent=4)
    run_subprocess(model.docker_command(d))
    with open(os.path.join(d, "Results", "TotalIceH_out.dat")) as f:
        rows = [line.split(",") for line in f.read().splitlines()[1:] if line.strip()]
    reference_date = model.parameters["reference_date"]
    ice_days = {}
    for r in rows:
        t = reference_date + timedelta(days=float(r[0]))
        winter = t.year if t.month >= 7 else t.year - 1
        ice_days.setdefault(winter, set())
        if any(float(x) > 0 for x in r[1:]):
            ice_days[winter].add(t.date())
    shutil.rmtree(d)
    days = [len(ice_days[w]) for w in sorted(ice_days)]
    complete = days[1:-1] or days  # without the incomplete first and last winter
    if not complete:
        return False, "no complete winter"
    share = sum(d >= ICE_MIN_DAYS for d in complete) / len(complete)
    mean_days = sum(complete) / len(complete)
    note = "ice (>= {} days) in {:.0%} of {} winters, mean {:.1f} ice days".format(ICE_MIN_DAYS, share, len(complete), mean_days)
    return share >= ICE_MIN_SHARE, note


def task(parameters, args):
    key = parameters["key"]
    calibration_folder = os.path.join(args["calibration_dir"], key)
    fixed = {k: float(v) for k, v in args["fixed_parameters"].items()}
    names = calibration_parameter_names(args)

    # Simulation folder with the fixed parameters (written into Settings.par by the model)
    model = Simstrat(key, dict(parameters, **fixed), args)
    model.process()
    start = model.start_date + relativedelta(years=1)  # first year = spin-up
    end = model.end_date

    if args["calibration_start"] == "previous":
        initial = {n: parameters.get(n, PARAMETERS[n]["neutral"]) for n in names}
    else:
        initial = {n: PARAMETERS[n]["neutral"] for n in names}

    notes = {}
    ice = [n for n in names if n in ICE_PARAMETERS]
    if ice:
        if "regular_ice" in parameters:
            regular = bool(parameters["regular_ice"])
            notes["ice"] = "regular_ice = {} (lake_parameters.json)".format(regular)
        else:
            values = {n: parameters.get(n, PARAMETERS[n]["neutral"]) for n in PARAMETERS}
            regular, notes["ice"] = has_regular_ice(model, dict(values, **fixed),
                                                    os.path.join(args["calibration_dir"], key + "_work"))
            notes["ice"] = "ice check (no regular_ice flag): " + notes["ice"]
        if not regular:
            for n in ice:
                fixed[n] = PARAMETERS[n]["neutral"]
            names = [n for n in names if n not in ice]
            update_settings(model.simulation_dir, {n: fixed[n] for n in ice})

    calibration_parameters = []
    for n in names:
        p = PARAMETERS[n]
        lo, hi = p["min"], p["max"]
        if n == "p_absorb" and args["absorb_bounds"] == "secchi":
            lo, hi, n_secchi = absorb_bounds(model.simulation_dir, model.parameters["reference_date"], start, end)
            notes["p_absorb"] = "bounds {:.3f}-{:.3f} ({} Secchi depths in the calibration period)".format(lo, hi, n_secchi)
        cp = {"name": n, "min": lo, "max": hi, "initial": min(max(initial[n], lo), hi)}
        if "transform" in p:
            cp["transform"] = p["transform"]
        calibration_parameters.append(cp)

    calibration_options = {
        "objective_function": "rms",
        "objective_variables": ["temperature"],
        "objective_weights": [1],
        "time_mode": "nearest",
        "depth_mode": "linear_interpolation",
        "agents": args["agents"],
        "port": parameters["port"],
        "derivative_increment": float(args["derivative_increment"]),
        "derivative_method": args["derivative_method"],
        "debug": False
    }
    if args["cmaes"]:
        calibration_options["cmaes"] = dict(args["cmaes"], port=parameters["port"] + 1000)
    calibration_args = {
        "simulation_folder": model.simulation_dir,
        "calibration_folder": calibration_folder,
        "observations": [{
            "file": os.path.join(args["observation_dir"], key, "temperature.csv"),
            "parameter": "temperature",
            "unit": "degC",
            "start": start.isoformat(),
            "end": end.isoformat()
        }],
        "simulation": "simstrat",
        "execute": "docker run --rm --user $(id -u):$(id -g) -v {calibration_folder}:/simstrat/run eawag/simstrat:"
                   + args["simstrat_version"] + " Calibration.par",
        "parameters": calibration_parameters,
        "calibration_framework": "PEST",
        "calibration_options": calibration_options
    }
    if args["docker_dir"] != False:
        repo_name = os.path.basename(args["docker_dir"])
        dhcf = args["docker_dir"] + args["calibration_dir"].split(repo_name)[-1] + "/" + key
        calibration_args["docker_host_calibration_folder"] = dhcf
    results = calibrator(calibration_args)
    # Fixed parameters are stored as well, so that the operational runs use the same values as the calibration
    results["parameters"].update(fixed)
    new_parameters = edit_parameters(args["lake_parameters_dir"], key, results)
    with open(os.path.join(calibration_folder, "calibration_setup.json"), "w") as f:
        json.dump({"calibrated": calibration_parameters, "fixed": fixed, "notes": notes,
                   "start": start.isoformat(), "end": end.isoformat()}, f, indent=4)
    model = Simstrat(new_parameters["key"], new_parameters, args)
    model.process()


def main(arg_file=False, overwrite_args={}):
    config = CalibratorConfig()
    overwrite_args["overwrite_simulation"] = True
    overwrite_args["run"] = True
    overwrite_args["upload"] = False
    overwrite_args["forecast"] = False
    overwrite_args["post_process"] = False
    args, lake_parameters = config.load(arg_file, overwrite_args)
    for i, lp in enumerate(lake_parameters):
        lp["port"] = 4005 + i
    if args["log"]:
        log = Logger(path=args["simulation_dir"])
    else:
        log = Logger()
    log.initialise("Simstrat Operational Calibration")
    log.inputs("Arguments", args)
    if args["download_observations"]:
        log.info("Downloading observations from {}".format(args["observations_url"]))
        download_observations(args["observations_url"], args["observation_dir"])
    run_parallel_tasks(lake_parameters, args, task, log)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description='Run Simstrat on an operational basis')
    parser.add_argument('arg_file', type=verify_arg_file, help='Name of the argument file in /args')
    parser.add_argument('args', nargs='*', metavar='key=value', help='Additional args in key=value format. This overwrites values in the argument file.')
    args = parser.parse_args()
    arg_file = args.arg_file
    overwrite_args = process_args(args)
    main(arg_file=arg_file, overwrite_args=overwrite_args)
