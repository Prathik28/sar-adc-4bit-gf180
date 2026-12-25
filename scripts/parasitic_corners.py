#!/usr/bin/env python3
"""PVT, mismatch and noise runs with the estimated wiring capacitance (see parasitic_sim.py).

 pvt   : the 11 corners of run_batch.py, 64-step ramp, with wiring ("par")
 mm    : the 10 mismatch seeds, 64-step ramp, "flat" (no wiring) and "par" on the same netlist and seed
 noise : the 6 input-noise levels, sine test, "flat" and "par"
 slow  : the PVT corners that lose codes with wiring, again with every stimulus time doubled (half the clock rate)
The wiring capacitance is the nominal estimate in every corner (metal corners are not varied).
usage: parasitic_corners.py [-j 8] [--analyse-only]   (finished runs are reused if newer than the estimate)"""
import json, pathlib, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "layout")]
import analyze, run_batch, parasitic_sim as P, spicelib as L

EST = ROOT / "results/parasitics_estimate.json"
SLOW = ("ss_27_2.0", "tt_27_1.8", "ss_125_1.8")


def jobs():
    J = [("par", "pvt", n, a) for n, a in run_batch.pvt_jobs()]
    J += [(v, "mm", n, a) for n, a in run_batch.mm_jobs() for v in ("flat", "par")]
    J += [(v, "noise", n, a) for n, a in run_batch.noise_jobs() for v in ("flat", "par")]
    J += [("par", "slow", n, a) for n, a in run_batch.pvt_jobs() if n in SLOW]
    return J


def half_speed(netlist):
    """double every time of the clock, reset and input sources and the simulated span; edges and time step stay"""
    def twice(m):
        return re.sub(r"(?<![\w.])([0-9.]+)n\b", lambda t: f"{2 * float(t.group(1)):g}n", m.group(0))
    netlist = re.sub(r"^(?:VCK|VRST|VIN) .*$", twice, netlist, flags=re.M)
    return re.sub(r"(tran 20p )([0-9.]+)n", lambda m: f"{m.group(1)}{2 * float(m.group(2)):g}n", netlist)


def path(v, group, name, ext):
    return P.RUNS / f"{v}_{group}_{name}.{ext}"


def complete(log):
    """ngspice also reports data rows for a run it gave up on, so look for the abort message too"""
    t = log.read_text(errors="ignore") if log.exists() else ""
    return "No. of Data Rows" in t and "aborted" not in t


def run(job, est):
    v, group, name, args = job
    sp, txt, log = (path(v, group, name, e) for e in ("sp", "txt", "log"))
    if complete(log) and log.stat().st_mtime > EST.stat().st_mtime:
        return
    aborted = log.exists() and log.stat().st_mtime > EST.stat().st_mtime and "aborted" in log.read_text(errors="ignore")
    subprocess.run([sys.executable, str(ROOT / "scripts/adc_gen.py"), "--models", P.MODELS, "--out", str(sp),
                    "--data", str(txt)] + args, check=True)
    netlist = P.flatten(sp.read_text())
    netlist = P.annotate(netlist, est) if v == "par" else netlist
    sp.write_text(half_speed(netlist) if group == "slow" else netlist)
    # A noise-source time step can land exactly on a clock edge (10000 x 0.937 ns = 9.37 us) and ngspice then
    # aborts with "timestep too small". Retry such a run with the clock 1 ps later; the noise is unchanged.
    for clock_delay in ("10.001n",) if aborted else ("10n", "10.001n"):
        sp.write_text(re.sub(r"^(VCK clk 0 pulse\(0 \S+ )10n", r"\g<1>" + clock_delay, sp.read_text(), flags=re.M))
        with open(log, "w") as lf:
            subprocess.run(["ngspice", "-b", str(sp)], stdout=lf, stderr=subprocess.STDOUT, cwd=ROOT / "build/spice")
        if complete(log):
            print("done", v, group, name, "clock delay", clock_delay, flush=True)
            return
    print("FAILED", v, group, name, flush=True)


def ramp(v, group, name, vdd):
    """64-step ramp: raw metrics plus offset and best-fit INL, so an offset is not read as non-linearity"""
    m, codes, vin, T = analyze.ramp_metrics(path(v, group, name, "txt"), vdd, 64)
    lsb = vdd / 16
    k = np.arange(1, 16)
    ok = ~np.isnan(T)
    err = (T[ok] - k[ok] * lsb) / lsb
    fit = np.polyval(np.polyfit(k[ok], T[ok] / lsb, 1), k[ok])
    return dict(conversions=m["conversions"], codes_seen=m["codes_seen"], monotonic=m["monotonic"],
                monotonic_after_first=bool((np.diff(codes[1:]) >= 0).all()),
                dnl_max_abs_lsb=round(m["dnl_max_abs_lsb"], 3), inl_vs_ideal_max_abs_lsb=round(m["inl_max_abs_lsb"], 3),
                mean_shift_lsb=round(float(err.mean()), 3),
                inl_best_fit_max_abs_lsb=round(float(np.abs(T[ok] / lsb - fit).max()), 3),
                steps_with_code_error=m["steps_with_code_error"], max_abs_code_error_lsb=m["max_abs_code_error_lsb"])


def main():
    j = int(sys.argv[sys.argv.index("-j") + 1]) if "-j" in sys.argv else 8
    est = json.loads(EST.read_text())
    P.RUNS.mkdir(parents=True, exist_ok=True)
    if "--analyse-only" not in sys.argv:
        with ThreadPoolExecutor(j) as ex:
            list(ex.map(lambda job: run(job, est), jobs()))
    bad = [f"{v}_{g}_{n}" for v, g, n, _ in jobs() if not complete(path(v, g, n, "log"))]
    if bad:
        raise SystemExit(f"incomplete runs, not analysed: {bad}")
    out = dict(pvt=[], mm=[], noise=[], slow=[])
    for n, a in run_batch.pvt_jobs():
        vdd = float(a[a.index("--vdd") + 1])
        out["pvt"].append(dict(run=n, **ramp("par", "pvt", n, vdd)))
    for n, a in run_batch.pvt_jobs():
        if n in SLOW:
            out["slow"].append(dict(run=n, **ramp("par", "slow", n, float(a[a.index("--vdd") + 1]))))
    for n, _ in run_batch.mm_jobs():
        _, corner, seed = n.split("_")
        out["mm"].append(dict(corner=corner, seed=int(seed), flat=ramp("flat", "mm", n, 2.0), par=ramp("par", "mm", n, 2.0)))
    for n, a in run_batch.noise_jobs():
        row = dict(noise_mV_rms=float(a[a.index("--noise") + 1]))
        for v in ("flat", "par"):
            t, s = L.load(path(v, "noise", n, "txt"))
            codes = np.array([c for _, c, _ in L.conversions(t, s)][:128], float)
            sndr, enob, _, _ = analyze.sndr(codes, 13)
            row[v] = dict(samples=len(codes), SNDR_dB=round(float(sndr), 2), ENOB=round(float(enob), 3))
        out["noise"].append(row)
    (ROOT / "results/parasitic_corners.json").write_text(json.dumps(out, indent=1))
    for r in out["pvt"]:
        print("pvt", r["run"], {k: r[k] for k in ("codes_seen", "monotonic", "monotonic_after_first", "dnl_max_abs_lsb",
                                                  "mean_shift_lsb", "inl_best_fit_max_abs_lsb")})
    for r in out["slow"]:
        print("half speed", r["run"], {k: r[k] for k in ("codes_seen", "monotonic_after_first", "dnl_max_abs_lsb")})
    for r in out["mm"]:
        for v in ("flat", "par"):
            print("mm", r["corner"], r["seed"], v, {k: r[v][k] for k in ("codes_seen", "monotonic", "dnl_max_abs_lsb",
                                                                           "mean_shift_lsb", "inl_best_fit_max_abs_lsb")})
    for r in out["noise"]:
        print("noise", r["noise_mV_rms"], "flat", r["flat"]["ENOB"], "par", r["par"]["ENOB"])


if __name__ == "__main__":
    main()
