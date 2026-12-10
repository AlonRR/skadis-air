"""Run the load cases of the parts write-parts.mjs wrote, one run per (version, part, case, mesh level), each in its
own process, appended to .check/physics/results.jsonl as it finishes. A run already there is skipped, so a killed
batch loses one run and starts again where it stopped.

    uv run python run.py                          every version under .check/physics/parts, both mesh levels
    uv run python run.py --only skeleton-hook     parts whose name contains this
    uv run python run.py --versions today --levels 1

Each case is run once, at the reference modulus E_REF: for prescribed loads the stresses do not depend on the
modulus, so a material's deflection is this one's times E_REF / E (Q326, materials.py).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

ROOT = Path(__file__).resolve().parents[2]
PARTS = ROOT / ".check" / "physics" / "parts"
RESULTS = ROOT / ".check" / "physics" / "results.jsonl"
FAILURES = ROOT / ".check" / "physics" / "failures.jsonl"  # skipped by the next batch unless --retry-failed
E_REF = 1000.0  # MPa
# Poisson's ratio, from no sheet (C331); PHYSICS_NU sets another for the sensitivity runs, which go to their own file
NU = float(os.environ.get("PHYSICS_NU", "0.35"))
CONTACT_MM = 3.0  # a peak within this of a loaded face is the load's contact, not the part's own (C339)
# a run at another Poisson's ratio (C331's sensitivity) keeps its stresses apart, so it cannot overwrite a reported run's
FIELDS = ROOT / ".check" / "physics" / ("fields" if NU == 0.35 else f"fields-nu{NU:g}")
# the solid board factors with more fill; PHYSICS_SOLID_DIRECT raises its limit for a run watched for memory
SOLID_DIRECT_MAX = int(os.environ.get("PHYSICS_SOLID_DIRECT", "2200000"))
# and a lattice's: 3.1 million by default; PHYSICS_LATTICE_DIRECT raises it for a level 3 run watched for memory (C348)
LATTICE_DIRECT_MAX = int(os.environ.get("PHYSICS_LATTICE_DIRECT", "3100000"))
VOLUME_TOL = 0.01  # a mesh this far off the part's volume is refused (the brief's "about 1 %")
# a mesh try stopped past this, s: level 1's meshes took 3 to 83 s, and one try sat 13 minutes in a surface (C338)
MESH_CAP = float(os.environ.get("PHYSICS_MESH_CAP", "300"))
EXCLUDE_MM = 1.0  # stresses within this of a fixed surface are left out of the peak: a clamp's edge is singular (C338)

# Mesh levels (C338): (global size, size near the loads and supports), mm. Level 2, every size 0.85 and 0.8 times
# level 1's, is the convergence check: about 1.8 times the elements, which the direct solver still factors for most. The
# global size is the board type's, by its thinnest member: the solid board is a 5 mm plate, the lattices' members
# 3 mm (lightened) and 0.9 mm with a 0.4 mm flange (skeleton); the connectors are posts and bars 4 mm and more.
LEVELS = {
    "solid": {1: (1.5, 0.5), 2: (1.275, 0.4)},
    "lightened": {1: (1.0, 0.5), 2: (0.85, 0.4)},
    "skeleton": {1: (1.0, 0.5), 2: (0.85, 0.4)},
    "standoff": {1: (1.0, 0.5), 2: (0.85, 0.4)},
    "slot-clip": {1: (1.0, 0.5), 2: (0.85, 0.4)},
}
# The whole 160 mm board under one hook: coarser away from the hook and the screws, where the stress is low and smooth.
LEVELS_WHOLE = {
    "solid": {1: (2.0, 0.5), 2: (1.7, 0.4)},
    "lightened": {1: (1.5, 0.5), 2: (1.275, 0.4)},
    "skeleton": {1: (1.2, 0.5), 2: (1.02, 0.4)},
}


# Level 3 (C348): level 2's mesh with a ball of LEVEL3_SIZE round each of level 2's own peaks in the part (its peak
# and its stress across the layers), for a result that did not converge from level 1 to level 2: the peak's own
# convergence, at half level 2's finest size, where a whole board's level 3 would be past what this machine factors.
LEVEL3_RADIUS, LEVEL3_SIZE = 4.0, 0.2


def level3_spots(version: str, part: str, case_id: str) -> list:
    for line in RESULTS.read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            if (r["version"], r["part"], r["case"], r["level"]) == (version, part, case_id, 2):
                spots = [r["vmMember"]["at"], r["snMember"]["at"]]
                return [spots[0]] + ([spots[1]] if np.linalg.norm(np.subtract(*spots)) > 2.0 else [])
    raise ValueError(f"{version} {part} {case_id}: level 3 needs level 2's result")


def single_level(part: str) -> bool:
    """A window of a board (C334) is run at level 1 alone: it bounds the whole board's result, which is reported."""
    return "-hook-" in part


def kind_of(meta: dict) -> str:
    return "connector" if meta["type"] in ("standoff", "slot-clip") else "board"


# --- selecting boundary facets -----------------------------------------------------------------------------------


def select(sel: dict, cen: np.ndarray, nrm: np.ndarray) -> np.ndarray:
    ok = np.ones(len(cen), dtype=bool)
    if "box" in sel:
        lo, hi = np.array(sel["box"][0]), np.array(sel["box"][1])
        ok &= np.all((cen >= lo) & (cen <= hi), axis=1)
    if "normal" in sel:
        n = np.array(sel["normal"], dtype=float)
        if np.linalg.norm(n) > 0:
            ok &= nrm @ (n / np.linalg.norm(n)) >= sel.get("minDot", 0.9)
    if "rho" in sel:
        c = np.array(sel["rho"]["centre"])
        rho = np.hypot(cen[:, 0] - c[0], cen[:, 1] - c[1])
        ok &= (rho >= sel["rho"]["range"][0]) & (rho <= sel["rho"]["range"][1])
    return ok


def hook_patches(h: dict, cen: np.ndarray, nrm: np.ndarray, area: np.ndarray) -> dict:
    """The three places a hook bears on the board (C332): its rod on the slot's bottom end, down; its back tab on the
    back face below the slot, outward; its body on the front face round the slot 40 mm below, inward."""
    xs, ys = h["slot"]
    hw, hh, t, b = h["halfWidth"], h["halfHeight"], h["thickness"], h["widthMm"] / 2
    bottom = ys - hh
    x, y, z = cen[:, 0], cen[:, 1], cen[:, 2]
    across = np.abs(x - xs) <= b
    bearing = across & (nrm[:, 1] > 0.45) & (np.abs(nrm[:, 2]) < 0.3) & (y >= bottom - 0.05) & (y <= bottom + hw + 0.05)
    bearing &= (z > -0.01) & (z < t + 0.01)
    back = across & (nrm[:, 2] < -0.9) & (np.abs(z) < 0.05) & (y <= bottom) & (y >= bottom - h["dropMm"])
    lower = ys - h["pegBelowMm"]
    front = across & (nrm[:, 2] > 0.9) & (np.abs(z - t) < 0.05) & (np.abs(y - lower) <= hh + 1 + b)
    out = {}
    for name, m in (("bearing", bearing), ("back", back), ("front", front)):
        if not m.any():
            raise ValueError(f"hook at {h['slot']}: no facets for its {name} patch")
        out[name] = (m, float(area[m].sum()), float((cen[m, 1] * area[m]).sum() / area[m].sum()))
    w = h["force"]
    arm = out["back"][2] - out["front"][2]
    r = w * (h["depthMm"] + t / 2) / arm
    return {"patches": out, "R": r, "arm": arm}


def save_field(version, part, case_id, level, model, vm_of, layer, dfix, dload, keep: int = 30000) -> None:
    """The highest stresses at element corners, with where they are and how far from the held and loaded faces, so a
    peak can be read again another way without running the case again."""
    import fe

    vm = fe.von_mises(vm_of).ravel()
    sn = fe.normal_stress(vm_of, np.array(layer, dtype=float)).ravel()
    pts = model.mesh.p[:, model.mesh.t].reshape(3, -1)  # corner-major, as the stress arrays are (nel, 4)
    pts = pts.reshape(3, 4, -1).transpose(0, 2, 1).reshape(3, -1)
    chosen = np.unique(np.concatenate([np.argsort(vm)[::-1][:keep], np.argsort(sn)[::-1][:keep]]))
    out = FIELDS / version / part
    out.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out / f"{case_id}-L{level}.npz",
        vm=vm[chosen].astype(np.float32),
        sn=sn[chosen].astype(np.float32),
        xyz=pts[:, chosen].T.astype(np.float32),
        dfix=dfix.ravel()[chosen].astype(np.float32),
        dload=dload.ravel()[chosen].astype(np.float32),
    )


def save_surface(version, part, case_id, level, model, vm, bf, fixed_mask, loaded) -> None:
    """The part's skin with its stress, for the figures (figures.py): the boundary triangles, each surface point's von
    Mises stress averaged over every element corner there and the largest of them, and which triangles are held and
    which loaded. The largest at a corner is what the tables' peak reads; the average is what a figure colours."""
    tri = model.mesh.facets[:, bf]  # (3, n) vertex ids
    corners = model.mesh.t.ravel()  # corner-major (4, nel), as vm.T is
    values = vm.T.ravel()
    n = model.mesh.p.shape[1]
    count = np.bincount(corners, minlength=n)
    mean = np.bincount(corners, weights=values, minlength=n) / np.maximum(count, 1)
    top = np.full(n, -np.inf)
    np.maximum.at(top, corners, values)
    used, local = np.unique(tri, return_inverse=True)
    out = FIELDS / version / part
    out.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out / f"{case_id}-L{level}-surface.npz",
        xyz=model.mesh.p[:, used].T.astype(np.float32),
        tri=local.reshape(3, -1).T.astype(np.int32),
        vmMean=mean[used].astype(np.float32),
        vmMax=top[used].astype(np.float32),
        held=fixed_mask,
        loaded=loaded,
    )


def mesh_with_retries(stl: str, size: float, refine: list, volume: float):
    """gmsh's remeshed surfaces can cross in a tight spot ("a segment and a facet intersect") or fail to
    parametrise, and a 40 degree classification can misread a 45 degree taper, bulging the mesh. Each retry moves every
    node: sizes a few % smaller or larger, the surfaces classified at 30, 35 or 45 degrees, at 50 last, which keeps a
    45 degree chamfer in one patch with its neighbour; and the same STL with its long triangles split to 3 or 1.5 mm
    (`<name>-r3.stl`, `-r15.stl`, Manifold's refineToLength, the same solid), whose parametrisation fails less
    (C338). A mesh whose volume is more than VOLUME_TOL off the part's is refused and the next tried; past every try,
    the closest is used and the run records it. Returns the points, the tets and the attempt: [angle, scale, which
    STL]."""
    import fe

    attempts = [(40, 1.0, stl), (40, 0.97, stl), (40, 0.94, stl), (40, 1.03, stl)]
    for tag in ("r3", "r15"):
        refined = stl[: -len(".stl")] + f"-{tag}.stl"
        if Path(refined).exists():
            attempts += [(40, 1.0, refined), (30, 1.0, refined)]
    attempts += [(a, sc, stl) for a, sc in ((40, 0.91), (30, 1.0), (30, 0.97), (35, 1.0), (45, 1.0), (50, 1.0))]
    errors, best = [], None
    out = ROOT / ".check" / "physics" / "scratch" / f"mesh-{os.getpid()}.npz"
    out.parent.mkdir(parents=True, exist_ok=True)
    for angle, scale, path in attempts:
        print(f"mesh try: {angle} deg x{scale} {Path(path).name}", file=sys.stderr, flush=True)
        name = f"{angle} deg x{scale}{' refined' if path != stl else ''}"
        # each try in a process of its own, stopped past MESH_CAP: gmsh can sit in a surface it cannot mesh (C338)
        spec = {
            "stl": path,
            "size": size * scale,
            "angle": angle,
            "out": str(out),
            "refine": [
                {"centre": r.centre, "radius": r.radius, "size": r.size * scale, "grow": r.grow} for r in refine
            ],
        }
        proc = run_capped([sys.executable, str(Path(__file__).with_name("fe.py")), json.dumps(spec)], MESH_CAP)
        if proc is None:
            errors.append(f"{name}: no mesh in {MESH_CAP:.0f} s, stopped")
            continue
        if proc.returncode != 0 or not out.exists():
            last = [x for x in proc.stderr.strip().splitlines() if x.strip()][-1:] or ["?"]
            errors.append(f"{name}: {last[0]}")
            continue
        with np.load(out) as d:
            points, tets = d["points"], d["tets"]
        out.unlink()
        err = abs(fe.Model.of(points, tets).volume() / volume - 1)
        attempt = [angle, scale, Path(path).stem.rsplit("-", 1)[-1] if path != stl else "plain"]
        if err <= VOLUME_TOL:
            return points, tets, attempt
        errors.append(f"{angle} deg x{scale}: volume {100 * err:.2f} % off")
        if best is None or err < best[0]:
            best = (err, points, tets, attempt + ["volume over the limit"])
    if best is not None:
        return best[1], best[2], best[3]
    raise RuntimeError("meshing failed: " + "; ".join(errors))


# --- one run ----------------------------------------------------------------------------------------------------


def refine_balls(version: str, part: str, case_id: str, case: dict, level: int, fine: float) -> list:
    """The balls the mesh is finer in: the case's own, and at level 3 one round each of level 2's peaks."""
    import fe

    refine = [fe.Refine(tuple(r["centre"]), r["radius"], fine) for r in case.get("refine", [])]
    if level == 3:
        refine += [fe.Refine(tuple(c), LEVEL3_RADIUS, LEVEL3_SIZE) for c in level3_spots(version, part, case_id)]
    return refine


def held_facets(part: str, case_id: str, case: dict, cen: np.ndarray, nrm: np.ndarray, area: np.ndarray):
    """Which boundary facets the case holds, and the area held under each label."""
    mask = np.zeros(len(cen), dtype=bool)
    areas: dict = {}
    for sel in case["fixed"]:
        m = select(sel, cen, nrm)
        areas[sel["label"]] = round(areas.get(sel["label"], 0) + float(area[m].sum()), 3)
        if not m.any():
            raise ValueError(f"{part}/{case_id}: nothing selected for {sel['label']}")
        mask |= m
    return mask, areas


class Applied:
    """What the case's loads add up to: the load vector, the force and moment applied, the probes and the log."""

    def __init__(self, model, bf: np.ndarray, cen: np.ndarray, nrm: np.ndarray, area: np.ndarray) -> None:
        self.model, self.bf, self.cen, self.nrm, self.area = model, bf, cen, nrm, area
        self.f = np.zeros(model.ndof)
        self.applied = np.zeros(3)
        self.moment = np.zeros(3)
        self.log: list = []
        self.probes: list = []
        self.loaded = np.zeros(len(bf), dtype=bool)

    def hook(self, h: dict) -> None:
        hp = hook_patches(h, self.cen, self.nrm, self.area)
        pieces = [
            ("bearing", np.array([0, -h["force"], 0])),
            ("back", np.array([0, 0, hp["R"]])),
            ("front", np.array([0, 0, -hp["R"]])),
        ]
        for name, force in pieces:
            m = hp["patches"][name][0]
            self.loaded |= m
            self.f += self.model.traction_load(self.bf[m], force)
            self.applied += force
            c = (self.cen[m] * self.area[m, None]).sum(axis=0) / self.area[m].sum()
            self.moment += np.cross(c, force)
        self.probes.append(self.model.facet_nodes(self.bf[hp["patches"]["bearing"][0]]))
        self.log.append(
            {
                "hook": h["slot"],
                "W": h["force"],
                "R": round(hp["R"], 4),
                "arm": round(hp["arm"], 3),
                "areas": {n: round(v[1], 3) for n, v in hp["patches"].items()},
            }
        )

    def selected(self, part: str, case_id: str, load: dict) -> None:
        m = select(load["select"], self.cen, self.nrm)
        if not m.any():
            raise ValueError(f"{part}/{case_id}: nothing selected for {load['label']}")
        force = np.array(load["force"], dtype=float)
        self.loaded |= m
        self.f += self.model.traction_load(self.bf[m], force)
        self.applied += force
        self.probes.append(self.model.facet_nodes(self.bf[m]))
        self.log.append({"label": load["label"], "force": load["force"], "area": round(float(self.area[m].sum()), 3)})

    def add(self, part: str, case_id: str, load: dict) -> None:
        if "hook" in load:
            self.hook(load["hook"])
        else:
            self.selected(part, case_id, load)


def peak(model, dist, dload, values, sign: float = 1.0, beyond: float = EXCLUDE_MM, region: str = "all") -> dict:
    """The largest of `values` (times `sign`) at an element corner past `beyond` mm from the held faces, and in
    `region` ("member": past the load's contact, "contact": within it), with where it is."""
    ok = dist > beyond
    if region == "member":
        ok &= dload > CONTACT_MM
    elif region == "contact":
        ok &= dload <= CONTACT_MM
    if not ok.any():
        return {"value": None, "at": None}
    v = np.where(ok, sign * values, -np.inf)
    e, corner = np.unravel_index(np.argmax(v), v.shape)
    where = model.mesh.p[:, model.mesh.t[corner, e]]
    return {"value": float(sign * v[e, corner]), "at": [round(float(c), 2) for c in where]}


def hot_spots(model, dist, values, n: int = 6, apart: float = 4.0) -> list:
    """The highest values at up to n places at least `apart` mm from each other: the part's weak spots."""
    v = np.where(dist > EXCLUDE_MM, values, -np.inf).ravel()
    order = np.argsort(v)[::-1][:20000]
    found: list = []
    for k in order:
        e, corner = np.unravel_index(k, values.shape)
        at = model.mesh.p[:, model.mesh.t[corner, e]]
        if all(np.linalg.norm(at - np.array(f["at"])) >= apart for f in found):
            found.append({"value": float(v[k]), "at": [round(float(c), 2) for c in at]})
            if len(found) == n:
                break
    return found


def stress_peaks(model, dist, dload, vm, sn, tau) -> dict:
    return {
        "vm": peak(model, dist, dload, vm),
        "vm2": peak(model, dist, dload, vm, beyond=2.0),
        "vmSpots": hot_spots(model, dist, vm),
        "vmMember": peak(model, dist, dload, vm, region="member"),
        "vmContact": peak(model, dist, dload, vm, region="contact"),
        "snMember": peak(model, dist, dload, sn, region="member"),
        "tauMember": peak(model, dist, dload, tau, region="member"),
        "vmRaw": float(vm.max()),
        "sn": peak(model, dist, dload, sn),
        "snCompression": peak(model, dist, dload, sn, -1.0),
        "tau": peak(model, dist, dload, tau),
    }


def run_one(version: str, part: str, case_id: str, level: int) -> dict:
    import fe

    meta = json.loads((PARTS / version / f"{part}.json").read_text())
    case = next(c for c in meta["cases"] if c["id"] == case_id)
    levels = LEVELS_WHOLE if case.get("mesh") == "whole-160" else LEVELS
    size, fine = levels[meta["type"]][min(level, 2)]
    timer = fe.Timer()
    refine = refine_balls(version, part, case_id, case, level, fine)
    points, tets, attempt = mesh_with_retries(str(PARTS / version / f"{part}.stl"), size, refine, meta["volume"])
    points, tets, slivers = fe.drop_slivers(points, tets)
    timer.mark("mesh")
    model = fe.Model.of(points, tets)
    volume = model.volume()
    k = model.stiffness(E_REF, NU)
    timer.mark("assemble")
    bf, cen, nrm, area = model.boundary()

    fixed_mask, fixed_areas = held_facets(part, case_id, case, cen, nrm, area)
    fixed_nodes = model.facet_nodes(bf[fixed_mask])

    loads = Applied(model, bf, cen, nrm, area)
    for load in case["loads"]:
        loads.add(part, case_id, load)
    f, applied, loaded = loads.f, loads.applied, loads.loaded
    # nothing applied on a fixed node is lost: the load vector's sum is the applied force
    assert np.allclose(f.reshape(-1, 3).sum(axis=0), applied, atol=1e-9 * max(1, np.abs(applied).max()))
    timer.mark("loads")
    # a thin lattice factors with far less fill than the chunky solid board: 3.1 million unknowns direct, 2.2 for the
    # solid board, which conjugate gradients take past that (C338)
    u = model.solve(k, f, fixed_nodes, direct_max=SOLID_DIRECT_MAX if meta["type"] == "solid" else LATTICE_DIRECT_MAX)
    timer.mark("solve")
    # equilibrium: the supports' reactions balance what was applied
    reaction = (k @ u - f).reshape(-1, 3)[fixed_nodes].sum(axis=0)
    balance = float(np.abs(reaction + applied).max() / max(1e-12, np.abs(applied).max()))
    if balance > 1e-6:  # a solution that does not balance its loads is not one: a near-singular stiffness
        raise RuntimeError(f"the supports' reactions miss the applied load by {100 * balance:.1f} %")

    s = model.stresses(u, E_REF, NU)
    vm = fe.von_mises(s)
    layer = np.array(meta.get("layerNormal", [0, 0, 1]), dtype=float)
    sn = fe.normal_stress(s, layer)
    tau = fe.interlayer_shear(s, layer)
    fixed_points = model.mesh.p[:, np.unique(model.mesh.facets[:, bf[fixed_mask]])].T
    # each element corner's distance from the held faces: a value is read only where its own point is more than
    # EXCLUDE_MM from them (C338), as the stress at a clamp's edge grows without bound as the mesh is refined
    corner_points = model.mesh.p[:, model.mesh.t].reshape(3, -1).T  # (4 * nel, 3), corner-major
    dist = cKDTree(fixed_points).query(corner_points)[0].reshape(4, -1).T  # (nel, 4)
    # and from the loaded faces: within CONTACT_MM a peak is the load's contact, past it the part's own (C339)
    load_points = model.mesh.p[:, np.unique(model.mesh.facets[:, bf[loaded]])].T
    dload = cKDTree(load_points).query(corner_points)[0].reshape(4, -1).T
    save_field(
        version, part, case_id, level, model, vm_of=s, layer=meta.get("layerNormal", [0, 0, 1]), dfix=dist, dload=dload
    )
    save_surface(version, part, case_id, level, model, vm, bf, fixed_mask, loaded)
    timer.mark("stress")

    disp = u.reshape(-1, 3)
    mag = np.linalg.norm(disp, axis=1)
    worst = int(np.argmax(mag))
    probe = [float(np.linalg.norm(disp[p], axis=1).mean()) for p in loads.probes]
    return {
        "version": version,
        "part": part,
        "case": case_id,
        "level": level,
        "size": size,
        "fine": fine,
        "tets": int(model.mesh.t.shape[1]),
        "dofs": int(model.ndof),
        "meshAttempt": attempt,
        "slivers": slivers,
        "solver": getattr(model, "solved_by", None),
        "iterations": getattr(model, "iterations", None),
        "volume": round(volume, 2),
        "volumeManifold": round(meta["volume"], 2),
        "volumeErr": round(volume / meta["volume"] - 1, 5),
        "fixedAreas": fixed_areas,
        "loads": loads.log,
        "applied": applied.round(6).tolist(),
        "appliedMoment": loads.moment.round(5).tolist(),
        "balance": balance,
        "excludedCorners": int((dist <= EXCLUDE_MM).sum()),
        "elements": int(vm.shape[0]),
        **stress_peaks(model, dist, dload, vm, sn, tau),
        "umax": {"value": float(mag[worst]), "at": [round(float(c), 2) for c in model.nodes[:, worst]]},
        "uLoad": probe,
        "E": E_REF,
        "nu": NU,
        "times": timer.marks,
    }


# --- the batch ------------------------------------------------------------------------------------------------


def done_keys() -> set:
    keys = set()
    if RESULTS.exists():
        for line in RESULTS.read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                keys.add((r["version"], r["part"], r["case"], r["level"]))
    return keys


def run_capped(command: list, cap: float | None) -> subprocess.CompletedProcess | None:
    """Run a case's process, killed with every process under it past `cap` seconds (None: no cap). On Windows a
    venv's python.exe starts the interpreter as a child of its own, which a plain kill leaves running: one did, past its
    window, on 23 Oct 2026. Returns None for a run that was killed. On Windows the process, and every process it
    starts, runs below normal priority: the machine is the owner's, and what else runs on it comes first."""
    priority = subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=priority)
    try:
        out, err = proc.communicate(timeout=cap)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.kill()
        proc.communicate()
        return None
    return subprocess.CompletedProcess(command, proc.returncode, out, err)


def resave(version: str, part: str, case_id: str, level: int) -> int:
    """Run a reported case again, in a process of its own as the batch does, so that it saves its surface (runs
    reported before 23 Oct 2026, 14:00 saved none). A run is deterministic here (the same mesh and peaks to 1e-11 on
    v0.4.2's skeleton window), and this checks it: a run whose peaks differ from the reported one's by more than 1e-6
    is refused, its surface removed, so no figure shows a field that is not the table's."""
    reported = None
    for line in RESULTS.read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            if (r["version"], r["part"], r["case"], r["level"]) == (version, part, case_id, level):
                reported = r
    if reported is None:
        print(f"{version} {part} {case_id} L{level}: not reported, nothing to save again")
        return 1
    field = FIELDS / version / part / f"{case_id}-L{level}.npz"  # the tables read it: kept, and put back on a refusal
    kept = field.read_bytes() if field.exists() else None
    proc = subprocess.run(
        [sys.executable, __file__, "--one", version, part, case_id, str(level)], capture_output=True, text=True
    )
    again = next((json.loads(x) for x in reversed(proc.stdout.splitlines()) if x.startswith("{")), None)
    surface = FIELDS / version / part / f"{case_id}-L{level}-surface.npz"
    if proc.returncode != 0 or again is None:
        if kept is not None:
            field.write_bytes(kept)
        print(f"{version} {part} {case_id} L{level}: FAILED: {proc.stderr.strip().splitlines()[-1:]}")
        return 1
    worst = max(
        abs(again[k]["value"] - reported[k]["value"]) / abs(reported[k]["value"])
        for k in ("vmMember", "vmContact", "snMember")
        if reported[k]["value"]
    )
    if worst > 1e-6 or again["tets"] != reported["tets"]:
        surface.unlink(missing_ok=True)
        if kept is not None:
            field.write_bytes(kept)
        print(
            f"{version} {part} {case_id} L{level}: REFUSED: {again['tets']} tets against {reported['tets']}, "
            f"peaks {worst:.1e} apart"
        )
        return 1
    print(f"{version} {part} {case_id} L{level}: saved, {again['tets']} tets, peaks {worst:.1e} from the reported")
    return 0


def not_converged(version: str, part: str, case_id: str) -> bool | None:
    """Whether a case's peak in the part moved too far from level 1 to level 2, as the tables judge it (C338): level 3
    refines round the peak alone, so a case whose deflection alone moved is not one it can answer (C348)."""
    from tables import STRESS_TOL, load, row

    r = row(load(), version, part, case_id)
    return None if r is None or r["dvm"] is None else r["dvm"] >= STRESS_TOL


def level_one_row(version: str, part: str, case_id: str) -> dict | None:
    """The last level 1 result recorded for a case, or None."""
    if not RESULTS.exists():
        return None
    one = None
    for line in RESULTS.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if (r["version"], r["part"], r["case"], r["level"]) == (version, part, case_id, 1):
            one = r
    return one


def estimate(version: str, part: str, case_id: str, level: int) -> float | None:
    """A run's likely length in seconds, from its level 1 twin's. Measured on the first 13 pairs (23 Oct 2026): level 2
    has 1.4 to 1.65 times a lattice's unknowns and 1.72 times a solid board's, and took 1.6 to 2.3 times as long where
    PARDISO factors it; past that (a solid board's past 2.2 million unknowns) conjugate gradients take about 0.26 ms an
    unknown (the solid 160 mm board's level 2, 2.5 million unknowns in 478 s)."""
    one = level_one_row(version, part, case_id)
    if one is None:
        return None
    took = sum(one["times"].values()) + 20  # and the process's start
    if level == 1:
        return took
    if level == 3:
        return 1.3 * estimate(version, part, case_id, 2)
    solid = part.startswith("solid")
    dofs = (1.75 if solid else 1.65) * one["dofs"]
    limit = SOLID_DIRECT_MAX if solid else LATTICE_DIRECT_MAX
    return 2.6e-4 * dofs + 0.5 * took if dofs > limit else 2.3 * took


def build_todo(args: argparse.Namespace) -> list:
    """The runs still to do, in order: by version, part, case and level, then sorted by --order."""
    versions = args.versions.split(",") if args.versions else sorted(d.name for d in PARTS.iterdir() if d.is_dir())
    levels = [int(x) for x in args.levels.split(",")]
    done = done_keys()
    done_keys_only = set(done)
    if FAILURES.exists() and not args.retry_failed:
        for line in FAILURES.read_text().splitlines():
            if line.strip():
                f = json.loads(line)
                done.add((f["version"], f["part"], f["case"], f["level"]))
    todo = []
    for v in versions:
        for part in json.loads((PARTS / v / "index.json").read_text()):
            if args.only and args.only not in part:
                continue
            todo += part_runs(args, v, part, levels, done, done_keys_only)
    if args.order:
        pieces = args.order.split(",")
        todo.sort(key=lambda item: next((i for i, k in enumerate(pieces) if k in item[1]), len(pieces)))
    return todo


def part_runs(args: argparse.Namespace, v: str, part: str, levels: list, done: set, done_keys_only: set) -> list:
    """One part's runs not yet done, by case and level, the cases --cases names alone if it is given."""
    runs = []
    meta = json.loads((PARTS / v / f"{part}.json").read_text())
    for case in meta["cases"]:
        if args.cases and case["id"] not in args.cases.split(","):
            continue
        runs += case_runs(v, part, case["id"], levels, done, done_keys_only)
    return runs


def case_runs(v: str, part: str, case_id: str, levels: list, done: set, done_keys_only: set) -> list:
    """One case's runs not yet done, by level."""
    runs = []
    for lv in levels:
        if lv > 1 and single_level(part):
            continue
        # level 2 checks level 1's result: none, no check (the skeleton's wall, C346)
        if lv > 1 and (v, part, case_id, lv - 1) not in done_keys_only:
            continue
        # level 3 only where level 1 to level 2 did not converge (C348)
        if lv == 3 and not_converged(v, part, case_id) is not True:
            continue
        if (v, part, case_id, lv) not in done:
            runs.append((v, part, case_id, lv))
    return runs


def result_line(stdout: str) -> dict | None:
    """The run's result is its one JSON line; gmsh writes its own messages to the same stream, sometimes after it."""
    for line in reversed(stdout.strip().splitlines()):
        if not line.startswith("{"):
            continue
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return None


def record_failure(v: str, part: str, case: str, lv: int, why: str) -> None:
    with FAILURES.open("a") as fh:
        fh.write(json.dumps({"version": v, "part": part, "case": case, "level": lv, "error": why}) + "\n")


def run_item(tag: str, item: tuple, args: argparse.Namespace, started: float, longest: float) -> tuple[str, float]:
    """Run one item of the batch; its outcome, "left", "failed" or "done", and the seconds it took."""
    v, part, case, lv = item
    # a session's watch on a batch lasts 30 minutes: start no run that would likely outlast the budget, judged by
    # its level 1 twin where there is one, and take the next that fits
    guess = estimate(v, part, case, lv)
    if args.budget and time.time() - started + (guess if guess else 1.5 * longest) > args.budget:
        print(f"{tag} left for the next batch: {v} {part} {case} L{lv} (about {guess or 0:.0f} s)")
        return "left", 0.0
    t0 = time.time()
    cap = args.budget - (time.time() - started) - 15 if args.budget else None
    proc = run_capped([sys.executable, __file__, "--one", v, part, case, str(lv)], cap)
    if proc is None:  # outlasted what was left of the window: recorded, so the next window does not repeat it
        why = f"outlasted the window's {cap:.0f} s left; run it alone with --retry-failed"
        record_failure(v, part, case, lv, why)
        print(f"{tag} FAILED {v} {part} {case} L{lv}: {why}", flush=True)
        return "failed", 0.0
    if proc.returncode != 0:
        why = proc.stderr.strip().splitlines()[-1:] or ["?"]
        record_failure(v, part, case, lv, why[0])
        print(f"{tag} FAILED {v} {part} {case} L{lv}: {proc.stderr.strip().splitlines()[-1:]}", flush=True)
        return "failed", 0.0
    r = result_line(proc.stdout)
    if r is None or r.get("case") != case:
        print(f"{tag} FAILED {v} {part} {case} L{lv}: no result line", flush=True)
        return "failed", 0.0
    with RESULTS.open("a") as fh:
        fh.write(json.dumps(r) + "\n")
    print(
        f"{tag} {v} {part} {case} L{lv}: {r['tets']} tets, vol {100 * r['volumeErr']:+.2f} %, "
        f"vm {r['vm']['value']:.2f} MPa at {r['vm']['at']}, u {r['umax']['value']:.4f} mm, "
        f"{time.time() - t0:.0f} s",
        flush=True,
    )
    return "done", time.time() - t0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--one", nargs=4, metavar=("VERSION", "PART", "CASE", "LEVEL"))
    ap.add_argument(
        "--resave",
        nargs=4,
        metavar=("VERSION", "PART", "CASE", "LEVEL"),
        help="run a reported case again to save its surface for the figures, refused unless its peaks are the reported",
    )
    ap.add_argument("--versions")
    ap.add_argument("--only")
    ap.add_argument("--cases", help="case ids, comma-separated: these cases alone")
    ap.add_argument("--levels", default="1,2")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--budget", type=float, help="seconds: start no run that would likely end past them")
    ap.add_argument("--order", help="name pieces, comma-separated: parts containing the first run first, and so on")
    args = ap.parse_args()
    if args.one:
        v, p, c, lv = args.one
        print(json.dumps(run_one(v, p, c, int(lv))))
        return 0
    if args.resave:
        return resave(*args.resave[:3], int(args.resave[3]))
    todo = build_todo(args)
    print(f"{len(todo)} runs to do", flush=True)
    failed = 0
    started, longest, left = time.time(), 0.0, 0
    for i, item in enumerate(todo, 1):
        outcome, took = run_item(f"[{i}/{len(todo)}]", item, args, started, longest)
        failed += outcome == "failed"
        left += outcome == "left"
        longest = max(longest, took) if outcome == "done" else longest
    print(f"{len(todo)} runs, {len(todo) - failed - left} done, {failed} failed, {left} left", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
