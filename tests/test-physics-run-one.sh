#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Alon A. Rabinowitz
# SPDX-License-Identifier: MPL-2.0
#
# Pin what scripts/physics/run.py's run_one decides, returns and writes, with the solver faked (no gmsh, no real
# factorisation): scripts/physics/test_run_one.py. PHYSICS_RUN_PY=<path> runs the same pins on another copy of run.py
# (a seeded mutant, to show the pins catch one).
#
#   bash tests/test-physics-run-one.sh
set -u
here=$(cd "$(dirname "$0")" && pwd)
cd "$here/../scripts/physics" || exit 1
uv run --no-project --quiet --with 'numpy>=2.1,<3' --with 'scipy>=1.14,<2' python -I test_run_one.py -v
