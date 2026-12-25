#!/usr/bin/env python3
"""Simulate the converter with the wiring capacitance estimated from its layout (results/parasitics_estimate.json,
written by layout/parasitics.py) and compare with the same netlist without it.

The wiring sits on internal nodes, so the netlist is flattened to leaf cells first. Two variants of the same
flat netlist are run: "flat" (control, only the original 20 fF top-plate capacitor) and "par" (that capacitor
replaced by the estimated ground and coupling capacitances). Tests: 256-step ramp and the 13-cycle sine.
usage: parasitic_sim.py [-j 6]"""
import json, os, pathlib, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "layout")]
import analyze, spicelib as L
import spicenet

MODELS = os.environ.get("GF180_MODELS", str(ROOT.parent / "tools/globalfoundries-pdk-libs-gf180mcu_fd_pr/models/ngspice"))
RUNS = ROOT / "build/spice/runs"
node = lambda n: "0" if n == "vss" else n.replace(".", "_")


def flatten(netlist):
    """replace the hierarchical digital instances of adc_130b.sp by leaf cells with flat node names"""
    out, inside, placed = [], False, False
    for ln in netlist.splitlines():
        low = ln.lower()
        if low.startswith(".subckt"): inside = True
        t = ln.split()
        digital = not inside and t and t[0][0] in "Xx" and t[-1] in spicenet.DIGITAL
        if digital:
            if not placed:
                out += [f"X{p.replace('.', '_')} " + " ".join(node(n) for n in nets) + f" {kind}"
                        for p, kind, nets in spicenet.digital_core()]
                placed = True
        else:
            out.append(ln)
        if low.startswith(".ends"): inside = False
    return "\n".join(out) + "\n"


def annotate(netlist, est):
    supply = {"vdd", "vss"}
    ground = {n: v["ground_fF"] for n, v in est["nets"].items() if n not in supply}
    coupling = []
    for a, b, c in est["coupling_all_fF"]:
        if a in supply and b in supply:
            continue
        if a in supply or b in supply:                  # the other side is an ideal supply: capacitance to ground
            ground[b if a in supply else a] += c
        else:
            coupling.append((a, b, c))
    lines = [f"Cg{i} {node(n)} 0 {c:.3f}f" for i, (n, c) in enumerate(sorted(ground.items())) if c > 0]
    lines += [f"Cc{i} {node(a)} {node(b)} {c:.4f}f" for i, (a, b, c) in enumerate(coupling)]
    assert "CPT top 0 20f\n" in netlist
    return netlist.replace("CPT top 0 20f\n", "* wiring capacitance estimated from the layout\n" + "\n".join(lines) + "\n")


def job(variant, name, vin, est):
    sp, txt, log = (RUNS / f"{variant}{name}.{e}" for e in ("sp", "txt", "log"))
    subprocess.run([sys.executable, str(ROOT / "scripts/adc_gen.py"), "--models", MODELS, "--out", str(sp),
                    "--data", str(txt), "--vin", vin], check=True)
    netlist = flatten(sp.read_text())
    if variant == "par":
        netlist = annotate(netlist, est)
    sp.write_text(netlist)
    with open(log, "w") as lf:
        subprocess.run(["ngspice", "-b", str(sp)], stdout=lf, stderr=subprocess.STDOUT, cwd=ROOT / "build/spice", check=True)
    print("done", variant, name, flush=True)


def sine(variant):
    t, s = L.load(RUNS / f"{variant}sine.txt")
    codes = np.array([c for _, c, _ in L.conversions(t, s)][:128], float)
    sndr, enob, sfdr, _ = analyze.sndr(codes, 13)
    return dict(samples=len(codes), SNDR_dB=round(float(sndr), 2), ENOB=round(float(enob), 3),
                SFDR_dB=round(float(sfdr), 2), codes=codes.astype(int).tolist())


def main():
    j = int(sys.argv[sys.argv.index("-j") + 1]) if "-j" in sys.argv else 6
    est = json.loads((ROOT / "results/parasitics_estimate.json").read_text())
    RUNS.mkdir(parents=True, exist_ok=True)
    tests = [(f"fine_q{i}", f"rampr:64:{i / 4}:{(i + 1) / 4}") for i in range(4)] + [("sine", "sine:13:128")]
    with ThreadPoolExecutor(j) as ex:
        list(ex.map(lambda a: job(*a, est), [(v, n, vin) for v in ("flat", "par") for n, vin in tests]))
    out = {}
    for v in ("flat", "par"):
        analyze.do_fine(f"{v}fine", f"parasitic_ramp256_{v}.json")
        ramp = json.loads((ROOT / f"results/parasitic_ramp256_{v}.json").read_text())
        s = sine(v)
        out[v] = dict(ramp=ramp, sine=s)
    changed = sum(a != b for a, b in zip(out["flat"]["sine"]["codes"], out["par"]["sine"]["codes"]))
    shift = [round((b - a) / 0.125, 4) for a, b in zip(out["flat"]["ramp"]["transitions_V"], out["par"]["ramp"]["transitions_V"])]
    out["sine_codes_changed"] = changed
    out["transition_shift_lsb"] = shift
    (ROOT / "results/parasitic_sim.json").write_text(json.dumps(out, indent=1))
    for v in ("flat", "par"):
        r, s = out[v]["ramp"], out[v]["sine"]
        (ROOT / f"results/parasitic_ramp256_{v}.json").unlink()
        print(f"{v:5} codes {r['codes_seen']}/16 monotonic {r['monotonic']} DNL {r['dnl_max_abs']:.3f} "
              f"INL {r['inl_vs_ideal_max_abs']:.3f} | ENOB {s['ENOB']} SNDR {s['SNDR_dB']} SFDR {s['SFDR_dB']}")
    print("sine samples whose code changed:", changed, "| transition shifts (LSB):", shift)


if __name__ == "__main__":
    main()
