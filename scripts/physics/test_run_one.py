# SPDX-FileCopyrightText: 2026 Alon A. Rabinowitz
# SPDX-License-Identifier: MPL-2.0
"""Pins what run.py's run_one decides, returns and writes, with the solver faked: no gmsh, no factorisation.

    bash tests/test-physics-run-one.sh                  the pins, on scripts/physics/run.py
    PHYSICS_RUN_PY=<path> bash tests/test-physics-run-one.sh   the same pins on another copy of it (a seeded mutant)

The `fe` module run_one imports is a stand-in on sys.modules, and `mesh_with_retries` is replaced, so every branch of
run_one runs on a small synthetic part: a hook load and a selected load, a refined level 3, the whole-160 mesh, a case
nothing of which is selected, and a solution that does not balance. The expected values are what the code returned
before it was flattened (a characterisation), each one read against the synthetic part by hand
where it is simple enough to: R = W (depth + t/2) / arm, for one.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import scipy.sparse as sp

HERE = Path(__file__).resolve().parent
RUN_PY = Path(os.environ.get("PHYSICS_RUN_PY", HERE / "run.py"))


# --- the stand-in for fe ---------------------------------------------------------------------------------------


@dataclass
class Refine:
    centre: tuple
    radius: float
    size: float
    grow: float = 4.0


class Timer:
    def __init__(self) -> None:
        self.marks: dict = {}

    def mark(self, name: str) -> None:
        self.marks[name] = len(self.marks)


class Mesh:
    def __init__(self, p: np.ndarray, t: np.ndarray, facets: np.ndarray) -> None:
        self.p, self.t, self.facets = p, t, facets


def _stress(nel: int) -> np.ndarray:
    # distinct values at every element corner, so a peak's place is one place and a tie never decides anything
    return ((np.arange(nel * 4) * 7919) % 104729 + 1).reshape(nel, 4).astype(float)


class FakeFe:
    """What run_one reads of fe, with a log of what it was asked."""

    def __init__(self, geometry: dict, balance_scale: float = 1.0) -> None:
        self.geometry = geometry
        self.balance_scale = balance_scale
        self.calls: list = []
        self.Refine = Refine
        self.Timer = Timer
        self.model: FakeModel | None = None

    def drop_slivers(self, points, tets):
        self.calls.append(("drop_slivers", points.shape, tets.shape))
        return points, tets, 2

    def von_mises(self, s):
        return s

    def normal_stress(self, s, n):
        self.calls.append(("normal_stress", tuple(float(x) for x in n)))
        return s * (0.5 + float(n[2]))

    def interlayer_shear(self, s, n):
        return s * 0.25

    @property
    def Model(self):
        fake = self

        class _Model:
            @staticmethod
            def of(points, tets):
                fake.model = FakeModel(fake, points, tets)
                return fake.model

        return _Model


class FakeModel:
    def __init__(self, fe: FakeFe, points: np.ndarray, tets: np.ndarray) -> None:
        g = fe.geometry
        self.fe = fe
        self.mesh = Mesh(g["p"], g["t"], g["facets"])
        self.nodes = g["p"]
        self.ndof = 3 * g["p"].shape[1]
        self.solved_by = "fake-direct"
        self.iterations = 7

    def volume(self) -> float:
        return 100.0

    def stiffness(self, e, nu):
        self.fe.calls.append(("stiffness", e, nu))
        return sp.identity(self.ndof, format="csr")

    def boundary(self):
        g = self.fe.geometry
        return np.arange(g["facets"].shape[1]), g["cen"], g["nrm"], g["area"]

    def facet_nodes(self, facets):
        return np.unique(self.mesh.facets[:, facets])

    def traction_load(self, facets, force):
        nodes = self.facet_nodes(facets)
        f = np.zeros(self.ndof)
        f.reshape(-1, 3)[nodes] += np.asarray(force, dtype=float) / len(nodes)
        self.fe.calls.append(("traction", tuple(int(i) for i in facets), tuple(float(x) for x in force)))
        return f

    def solve(self, k, f, fixed_nodes, direct_max):
        self.fe.calls.append(("solve", tuple(int(i) for i in fixed_nodes), direct_max))
        u = f.copy()
        applied = f.reshape(-1, 3).sum(axis=0)
        # supports whose reactions are -applied (scaled for the unbalanced case): (k u - f) at them is u - f
        u.reshape(-1, 3)[fixed_nodes] += -applied * self.fe.balance_scale / len(fixed_nodes)
        return u

    def stresses(self, u, e, nu):
        self.fe.calls.append(("stresses", e, nu))
        return _stress(self.mesh.t.shape[1])


# --- the synthetic part ------------------------------------------------------------------------------------------

# one boundary facet per row: centroid, outward normal, area. 0-2 the hook's bearing, back and front patches (hook
# slot (0, 10): bottom 9, 3 mm each side); 3-4 held; 5 loaded; 6-7 bear on nothing
FACETS = [
    ((0.0, 9.5, 2.0), (0.0, 1.0, 0.0), 2.0),
    ((0.0, 6.0, 0.0), (0.0, 0.0, -1.0), 3.0),
    ((0.0, -30.0, 4.0), (0.0, 0.0, 1.0), 4.0),
    ((20.0, 0.0, 0.0), (-1.0, 0.0, 0.0), 5.0),
    ((20.0, 5.0, 0.0), (-1.0, 0.0, 0.0), 6.0),
    ((0.0, 0.0, 8.0), (0.0, 0.0, 1.0), 7.0),
    ((50.0, 50.0, 50.0), (1.0, 0.0, 0.0), 1.0),
    ((60.0, 50.0, 50.0), (1.0, 0.0, 0.0), 1.0),
]


def geometry() -> dict:
    cen = np.array([f[0] for f in FACETS])
    nrm = np.array([f[1] for f in FACETS])
    area = np.array([f[2] for f in FACETS])
    nf = len(FACETS)
    offsets = np.array([(0.0, 0.0, 0.0), (0.4, 0.0, 0.0), (0.0, 0.4, 0.0)])
    p = np.concatenate([cen[i] + offsets for i in range(nf)]).T  # (3, 3 * nf): each facet its own three nodes
    facets = np.arange(3 * nf).reshape(nf, 3).T
    t = np.arange(24).reshape(4, 6)  # six tetrahedra over the first 24 nodes
    return {"p": p, "t": t, "facets": facets, "cen": cen, "nrm": nrm, "area": area}


HOOK = {
    "slot": [0.0, 10.0],
    "halfWidth": 2.0,
    "halfHeight": 1.0,
    "thickness": 4.0,
    "widthMm": 6.0,
    "dropMm": 5.0,
    "pegBelowMm": 40.0,
    "depthMm": 10.0,
    "force": 2.0,
}
FIXED = [
    {"label": "wall", "box": [[19.0, -1.0, -1.0], [21.0, 1.0, 1.0]]},
    {"label": "wall", "box": [[19.0, 4.0, -1.0], [21.0, 6.0, 1.0]], "normal": [-1, 0, 0]},
]
SELECTED = {"label": "pull", "select": {"normal": [0, 0, 1], "rho": {"centre": [0, 0], "range": [0, 1]}}, "force": [0, 0, -3]}


def part(**over) -> dict:
    meta = {
        "type": "skeleton",
        "volume": 100.0,
        "cases": [{"id": "c", "fixed": FIXED, "loads": [{"hook": HOOK}, SELECTED]}],
    }
    meta.update(over)
    return meta


def digest(path: Path) -> str:
    """A saved .npz by its arrays' bytes, in key order: the file's own bytes carry a timestamp."""
    h = hashlib.sha256()
    with np.load(path) as z:
        for key in sorted(z.files):
            h.update(key.encode())
            h.update(np.ascontiguousarray(z[key]).tobytes())
    return h.hexdigest()[:16]


PEAKS = (
    "excludedCorners", "vm", "vm2", "vmSpots", "vmMember", "vmContact", "snMember", "tauMember", "vmRaw", "sn",
    "snCompression", "tau", "umax", "uLoad",
)  # fmt: skip
EXPECT_PEAKS = {'excludedCorners': 6, 'sn': {'at': [0.0, 6.0, 0.0], 'value': 142543.5}, 'snCompression': {'at': [0.0, 9.5, 2.0], 'value': 1.5}, 'snMember': {'at': [50.0, 50.4, 50.0], 'value': 130665.0}, 'tau': {'at': [0.0, 6.0, 0.0], 'value': 23757.25}, 'tauMember': {'at': [50.0, 50.4, 50.0], 'value': 21777.5}, 'uLoad': [0.6666666666666666, 1.0], 'umax': {'at': [0.0, 0.0, 8.0], 'value': 1.0}, 'vm': {'at': [0.0, 6.0, 0.0], 'value': 95029.0}, 'vm2': {'at': [0.0, 6.0, 0.0], 'value': 95029.0}, 'vmContact': {'at': [0.0, 6.0, 0.0], 'value': 95029.0}, 'vmMember': {'at': [50.0, 50.4, 50.0], 'value': 87110.0}, 'vmRaw': 102948.0, 'vmSpots': [{'at': [0.0, 6.0, 0.0], 'value': 95029.0}, {'at': [50.0, 50.4, 50.0], 'value': 87110.0}, {'at': [60.0, 50.4, 50.0], 'value': 77409.0}, {'at': [0.0, -29.6, 4.0], 'value': 71272.0}, {'at': [0.0, 0.4, 8.0], 'value': 69490.0}, {'at': [0.0, 9.9, 2.0], 'value': 63353.0}]}
EXPECT_FILES = {'c-L1-surface.npz': '689f245c38c1b635', 'c-L1.npz': 'cc93c6e47301d57c'}

# --- the pins -----------------------------------------------------------------------------------------------------


class RunOne(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("physics_run_under_test", RUN_PY)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        run = self.mod
        self.saved = {k: getattr(run, k) for k in ("PARTS", "RESULTS", "FIELDS", "mesh_with_retries")}
        self.addCleanup(lambda: [setattr(run, k, v) for k, v in self.saved.items()])
        run.PARTS, run.RESULTS, run.FIELDS = self.tmp / "parts", self.tmp / "results.jsonl", self.tmp / "fields"
        (run.PARTS / "v").mkdir(parents=True)
        self.meshed: list = []

        def fake_mesh(stl, size, refine, volume):
            self.meshed.append((Path(stl).name, size, refine, volume))
            return np.zeros((3, 4)), np.zeros((4, 1), dtype=int), ["fake attempt"]

        run.mesh_with_retries = fake_mesh
        self.addCleanup(lambda: sys.modules.pop("fe", None))

    def go(self, meta: dict, level: int = 1, balance_scale: float = 1.0):
        (self.mod.PARTS / "v" / "p.json").write_text(json.dumps(meta))
        self.fe = FakeFe(geometry(), balance_scale)
        sys.modules["fe"] = self.fe
        return self.mod.run_one("v", "p", "c", level)

    def direct_max(self):
        (limit,) = [c[2] for c in self.fe.calls if c[0] == "solve"]
        return limit

    def test_hook_and_selected_loads_level_1(self) -> None:
        r = self.go(part())
        self.assertEqual(self.meshed, [("p.stl", 1.0, [], 100.0)])
        self.assertEqual((r["version"], r["part"], r["case"], r["level"], r["size"], r["fine"]), ("v", "p", "c", 1, 1.0, 0.5))
        self.assertEqual((r["tets"], r["dofs"], r["meshAttempt"], r["slivers"]), (6, 72, ["fake attempt"], 2))
        self.assertEqual((r["solver"], r["iterations"], r["E"], r["nu"]), ("fake-direct", 7, 1000.0, 0.35))
        self.assertEqual((r["volume"], r["volumeManifold"], r["volumeErr"]), (100.0, 100.0, 0.0))
        # a held area is summed over both selections of its label
        self.assertEqual(r["fixedAreas"], {"wall": 11.0})
        # the hook: R = 2 (10 + 2) / (6 - (-30)) = 2/3, its patches' areas, then the selected load; its moment 4 + 4 + 20 = 28 about x
        self.assertEqual(
            r["loads"],
            [
                {"hook": [0.0, 10.0], "W": 2.0, "R": 0.6667, "arm": 36.0, "areas": {"bearing": 2.0, "back": 3.0, "front": 4.0}},
                {"label": "pull", "force": [0, 0, -3], "area": 7.0},
            ],
        )
        self.assertEqual(r["applied"], [0.0, -2.0, -3.0])
        self.assertEqual(r["appliedMoment"], [28.0, 0.0, 0.0])
        self.assertLess(r["balance"], 1e-12)
        self.assertEqual(r["excludedCorners"], 6)
        self.assertEqual(r["elements"], 6)
        self.assertEqual(list(r["times"]), ["mesh", "assemble", "loads", "solve", "stress"])
        self.assertEqual(self.fe.calls[0], ("drop_slivers", (3, 4), (4, 1)))
        # the layer normal defaults to z, and the solid board alone gets the solid board's direct limit
        self.assertIn(("normal_stress", (0.0, 0.0, 1.0)), self.fe.calls)
        self.assertEqual(self.direct_max(), self.mod.LATTICE_DIRECT_MAX)
        self.assertEqual(
            json.dumps({k: r[k] for k in PEAKS}, sort_keys=True), json.dumps(EXPECT_PEAKS, sort_keys=True)
        )
        self.assertEqual({p.name: digest(p) for p in sorted((self.mod.FIELDS / "v" / "p").iterdir())}, EXPECT_FILES)

    def test_whole_160_mesh_sizes_a_level_3_refinement_and_the_solid_limit(self) -> None:
        self.mod.RESULTS.write_text(
            json.dumps({"version": "v", "part": "p", "case": "c", "level": 2, "vmMember": {"at": [1, 2, 3]}, "snMember": {"at": [1, 2, 4]}})
            + "\n"
        )
        case = part(type="solid", layerNormal=[1, 0, 0])
        case["cases"][0]["mesh"] = "whole-160"
        case["cases"][0]["refine"] = [{"centre": [5, 6, 7], "radius": 2.5}]
        r = self.go(case, level=3)
        # whole-160 solid, level 3 uses level 2's sizes; a refinement of the case, then one ball round the one peak
        # (the second is within 2 mm of the first, so it is dropped)
        self.assertEqual((r["size"], r["fine"]), (1.7, 0.4))
        (name, size, refine, volume), = self.meshed
        self.assertEqual((name, size, volume), ("p.stl", 1.7, 100.0))
        self.assertEqual(
            refine,
            [Refine((5, 6, 7), 2.5, 0.4), Refine((1, 2, 3), self.mod.LEVEL3_RADIUS, self.mod.LEVEL3_SIZE)],
        )
        self.assertEqual(self.direct_max(), self.mod.SOLID_DIRECT_MAX)
        self.assertIn(("normal_stress", (1.0, 0.0, 0.0)), self.fe.calls)
        # the stand-in scales a normal stress by 0.5 + n_z: the peak run_one reports is read along the case's own layer
        self.assertEqual(r["sn"]["value"], 0.5 * r["vm"]["value"])
        self.assertTrue((self.mod.FIELDS / "v" / "p" / "c-L3.npz").exists())
        self.assertTrue((self.mod.FIELDS / "v" / "p" / "c-L3-surface.npz").exists())

    def test_level_3_keeps_a_second_peak_that_is_far_enough_away(self) -> None:
        self.mod.RESULTS.write_text(
            json.dumps({"version": "v", "part": "p", "case": "c", "level": 2, "vmMember": {"at": [1, 2, 3]}, "snMember": {"at": [1, 2, 9]}})
            + "\n"
        )
        self.go(part(), level=3)
        (_, _, refine, _), = self.meshed
        self.assertEqual([x.centre for x in refine], [(1, 2, 3), (1, 2, 9)])

    def test_level_3_without_level_2_is_refused(self) -> None:
        self.mod.RESULTS.write_text("")
        with self.assertRaisesRegex(ValueError, "v p c: level 3 needs level 2's result"):
            self.go(part(), level=3)

    def test_a_fixed_selection_that_selects_nothing_is_refused(self) -> None:
        meta = part()
        meta["cases"][0]["fixed"] = [{"label": "nowhere", "box": [[900, 900, 900], [901, 901, 901]]}]
        with self.assertRaisesRegex(ValueError, "p/c: nothing selected for nowhere"):
            self.go(meta)

    def test_a_load_that_selects_nothing_is_refused(self) -> None:
        meta = part()
        meta["cases"][0]["loads"] = [{"label": "air", "select": {"box": [[900, 900, 900], [901, 901, 901]]}, "force": [1, 0, 0]}]
        with self.assertRaisesRegex(ValueError, "p/c: nothing selected for air"):
            self.go(meta)

    def test_a_hook_with_no_facets_for_a_patch_is_refused(self) -> None:
        meta = part()
        meta["cases"][0]["loads"] = [{"hook": dict(HOOK, slot=[500.0, 10.0])}]
        with self.assertRaisesRegex(ValueError, "no facets for its bearing patch"):
            self.go(meta)

    def test_a_solution_that_does_not_balance_is_refused(self) -> None:
        with self.assertRaisesRegex(RuntimeError, r"the supports' reactions miss the applied load by 50\.0 %"):
            self.go(part(), balance_scale=0.5)

    def test_a_solution_just_inside_the_balance_limit_is_accepted(self) -> None:
        r = self.go(part(), balance_scale=1.0 + 5e-7)
        self.assertAlmostEqual(r["balance"], 5e-7, delta=1e-9)

    def test_a_load_only_case_with_no_hook_runs_and_a_case_is_found_by_id(self) -> None:
        meta = part()
        meta["cases"] = [
            {"id": "other", "fixed": [], "loads": []},
            {"id": "c", "fixed": FIXED, "loads": [SELECTED]},
        ]
        r = self.go(meta)
        self.assertEqual(r["loads"], [{"label": "pull", "force": [0, 0, -3], "area": 7.0}])
        self.assertEqual(r["applied"], [0.0, 0.0, -3.0])


if __name__ == "__main__":
    unittest.main()
