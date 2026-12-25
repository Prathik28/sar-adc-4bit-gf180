"""First-order wiring-capacitance ESTIMATE of the laid-out converter (not a signoff extraction).

Geometry comes from the same connectivity extraction as the LVS check, on the layout built by top.py.
Coefficients are the nominal GF180MCU values of the open_pdks Magic technology file
(RTimothyEdwards/open_pdks, gf180mcu/magic/gf180mcu-extract.tech, "variants ()"; aF/um^2 and aF/um):

  substrate   C = area * areacap + perimeter * perimcap           (poly outside diffusion, Metal1..Metal4)
  overlap     C = overlap area * 59.027                           (adjacent metal layers, different nets)
  sidewall    C = facing length * k / (spacing + offset)          (same layer, different nets, spacing < 2 um)

Simplifications: no shielding of the substrate terms by other metal, no fringe between layers, no coupling
between non-adjacent layers, no resistance, nothing inside the devices (their models carry it) and nothing
between the two plates of a MIM capacitor (the MIM model carries it).
Run: python parasitics.py            (writes ../results/parasitics_estimate.json)
"""
import sys, json, pathlib, collections
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import klayout.db as db
import top, lvs_lite

LAYERS = ["L30_0", "L34_0", "L36_0", "L42_0", "L46_0"]           # poly, metal1..metal4
AREA = {"L30_0": 110.670, "L34_0": 29.304, "L36_0": 15.016, "L42_0": 10.094, "L46_0": 7.602}
PERIM = {"L30_0": 50.695, "L34_0": 40.002, "L36_0": 33.938, "L42_0": 30.707, "L46_0": 28.614}
SIDE = {"L30_0": (11.156, -0.082), "L34_0": (33.896, 0.034), "L36_0": (45.790, 0.116),
        "L42_0": (54.507, 0.188), "L46_0": (61.684, 0.250)}
OVERLAP = 59.027                                                 # metal n to metal n+1
ADJACENT = [("L34_0", "L36_0"), ("L36_0", "L42_0"), ("L42_0", "L46_0")]
SIDE_MAX = 2.0                                                   # um
CAP_NETS = ["b0", "b1", "b2", "b3", "bt"]


def estimate():
    info = top.build(verbose=False)
    ly, cell = info["ly"], info["top"]
    l2n, m1 = lvs_lite.extract(ly, cell, top.sub_boxes(info))
    pins = {n: ps[0]["probe"] for n, ps in info["dig"]["pins"].items()}
    for n, ps in info["ana"]["pins"].items():
        pins.setdefault(n, (ps[0]["probe"][0] + info["ADX"], ps[0]["probe"][1]))
    nets = {}
    for name, (x, y) in pins.items():
        nets[name] = l2n.probe_net(m1, db.DPoint(x, y))

    comp = db.Region(cell.begin_shapes_rec(ly.layer(22, 0))).merged()
    fuse = db.Region(cell.begin_shapes_rec(ly.layer(75, 0))).merged()
    geo = {}
    for name, net in nets.items():
        g = {}
        for lay in LAYERS:
            r = l2n.shapes_of_net(net, l2n.layer_by_name(lay), True)
            r = r.dup()
            r.flatten()
            r = r.merged()
            if lay == "L30_0":
                r -= comp                                        # gate over diffusion belongs to the device
            if lay == "L46_0":
                r -= fuse                                        # Metal4 top plate: inside the MIM model
            g[lay] = r
        geo[name] = g

    ground = collections.defaultdict(float)                      # aF
    coupling = collections.defaultdict(float)                    # aF, key = sorted net pair
    for name, g in geo.items():
        for lay, r in g.items():
            ground[name] += r.area() / 1e6 * AREA[lay] + r.perimeter() / 1e3 * PERIM[lay]

    names = sorted(geo)
    boxes = {n: {lay: geo[n][lay].bbox() for lay in LAYERS} for n in names}
    far = round(SIDE_MAX * 1000)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            key = (a, b)
            for lo, hi in ADJACENT:                              # crossings and overlaps
                for x, y in ((a, b), (b, a)):
                    if boxes[x][lo].empty() or boxes[y][hi].empty() or not boxes[x][lo].touches(boxes[y][hi]):
                        continue
                    area = (geo[x][lo] & geo[y][hi]).area() / 1e6
                    coupling[key] += area * OVERLAP
            for lay in LAYERS:                                   # side by side on one layer
                ba, bb = boxes[a][lay], boxes[b][lay]
                if ba.empty() or bb.empty() or not ba.enlarged(far, far).touches(bb):
                    continue
                pairs = geo[a][lay].separation_check(geo[b][lay], far, False, db.Region.Projection)
                k, off = SIDE[lay]
                for ep in pairs.each():
                    e1, e2 = ep.first, ep.second
                    horizontal = e1.dy_abs() == 0
                    lo1, hi1 = sorted((e1.p1.x, e1.p2.x) if horizontal else (e1.p1.y, e1.p2.y))
                    lo2, hi2 = sorted((e2.p1.x, e2.p2.x) if horizontal else (e2.p1.y, e2.p2.y))
                    length = max(0, min(hi1, hi2) - max(lo1, lo2)) / 1000
                    sep = abs((e1.p1.y - e2.p1.y) if horizontal else (e1.p1.x - e2.p1.x)) / 1000
                    if sep > 0:
                        coupling[key] += length * k / (sep + off)
    return info, ground, coupling


def summarise(ground, coupling):
    per_net = collections.defaultdict(float)
    for (a, b), c in coupling.items():
        per_net[a] += c
        per_net[b] += c
    nets = {n: dict(ground_fF=round(ground[n] / 1000, 3), coupling_fF=round(per_net[n] / 1000, 3)) for n in ground}
    partners = lambda x: {(b if a == x else a): round(c / 1000, 4) for (a, b), c in coupling.items()
                          if x in (a, b) and c > 0}
    top_p = partners("top")
    return dict(
        note="estimate from layout geometry, not a signoff extraction; see layout/parasitics.py",
        top_plate=dict(ground_fF=nets["top"]["ground_fF"], coupling_fF=nets["top"]["coupling_fF"],
                       to_bottom_plates_fF={n: top_p.get(n, 0.0) for n in CAP_NETS},
                       to_other_nets_fF=dict(sorted(((n, c) for n, c in top_p.items() if n not in CAP_NETS), key=lambda t: -t[1]))),
        nets=nets,
        coupling_all_fF=[[a, b, round(c / 1000, 4)] for (a, b), c in sorted(coupling.items()) if c >= 50],   # pairs >= 0.05 fF
    )


if __name__ == "__main__":
    info, ground, coupling = estimate()
    res = summarise(ground, coupling)
    out = pathlib.Path(__file__).resolve().parent.parent / "results" / "parasitics_estimate.json"
    out.write_text(json.dumps(res, indent=1))
    t = res["top_plate"]
    print("nets:", len(res["nets"]), "| top plate: ground", t["ground_fF"], "fF, coupling", t["coupling_fF"], "fF")
    print("top -> bottom plates (fF):", t["to_bottom_plates_fF"])
    print("top -> others:", list(t["to_other_nets_fF"].items())[:8])
    big = sorted(res["nets"].items(), key=lambda kv: -(kv[1]["ground_fF"] + kv[1]["coupling_fF"]))[:8]
    print("largest nets:", [(n, v["ground_fF"], v["coupling_fF"]) for n, v in big])
    print("capacitor nets:", {n: res["nets"][n] for n in CAP_NETS})
