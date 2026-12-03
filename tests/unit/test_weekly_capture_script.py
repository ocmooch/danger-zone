"""Step gating of ``scripts/sleeper/weekly_capture.sh``, run with stub ``uv`` / ``git``."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "sleeper" / "weekly_capture.sh"


def _run(tmp_path: Path, failing: str) -> tuple[int, str]:
    script = tmp_path / "repo" / "scripts" / "sleeper" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    bin_dir = tmp_path / ".local" / "bin"  # first on the PATH the script builds
    bin_dir.mkdir(parents=True)
    stubs = {
        "git": 'case "$1" in branch) echo main ;; *) echo abc123 ;; esac',
        "uv": f'echo "ran $*"; case "$*" in *"{failing}"*) exit 7 ;; esac',
    }
    for name, body in stubs.items():
        (bin_dir / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    proc = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "HOME": str(tmp_path)},
    )
    return proc.returncode, proc.stdout


@pytest.mark.parametrize(
    ("failing", "projections_run", "exit_code"),
    [
        ("sleeper-league update", True, 7),
        ("sleeper-league capture", False, 7),
        ("backfill-projections", True, 7),
        ("nothing fails", True, 0),
    ],
)
def test_step_gating(tmp_path: Path, failing: str, projections_run: bool, exit_code: int) -> None:
    code, out = _run(tmp_path, failing)
    assert code == exit_code
    assert ("ran run ff-pipeline backfill-projections" in out) is projections_run
    assert "ran run ff-pipeline legacy verify" in out
