"""``scripts/sleeper/capture_projection_baselines.py`` and its ``daily_baselines.sh`` wrapper."""

from __future__ import annotations

import gzip
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "sleeper"
_spec = importlib.util.spec_from_file_location(
    "_capture_baselines", _SCRIPTS / "capture_projection_baselines.py"
)
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _mod  # dataclasses resolve annotations through sys.modules
_spec.loader.exec_module(_mod)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"season": "2026", "season_type": "regular", "week": 13}, (2026, 13)),
        ({"season": "2026", "season_type": "pre", "week": 1}, None),
        ({"season": "2026", "season_type": "post", "week": 1}, None),
        ({"season": "2026", "season_type": "off", "week": 0}, None),
        ({"season": "2026", "season_type": "regular", "week": 0}, None),
    ],
)
def test_target_from_state(state: dict[str, object], expected: tuple[int, int] | None) -> None:
    target = _mod.target_from_state(state)
    assert (None if target is None else (target.season, target.week)) == expected


def test_baseline_path_uses_utc_stamp(tmp_path: Path) -> None:
    now = datetime(2026, 12, 6, 13, 0, tzinfo=UTC)
    path = _mod.baseline_path(tmp_path, "espn", _mod.Target(2026, 13), now)
    assert path == tmp_path / "espn_2026_w13_20261206T1300Z.json.gz"


def test_checks_reject_empty_payloads() -> None:
    assert _mod.check_sleeper(b'[{"player_id": "1"}]') == 1
    assert _mod.check_espn(b'{"players": [{"id": 1}]}') == 1
    for check, body in [
        (_mod.check_sleeper, b"[]"),
        (_mod.check_sleeper, b"{}"),
        (_mod.check_espn, b'{"players": []}'),
        (_mod.check_espn, b"[]"),
    ]:
        with pytest.raises(ValueError, match="expected a non-empty"):
            check(body)


def test_write_gz_round_trips_and_leaves_no_part_file(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "sleeper_2026_w13_x.json.gz"
    _mod.write_gz(path, b'[{"a": 1}]')
    assert json.loads(gzip.decompress(path.read_bytes())) == [{"a": 1}]
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def _run_wrapper(tmp_path: Path, branch: str) -> tuple[int, str]:
    script = tmp_path / "repo" / "scripts" / "sleeper" / "daily_baselines.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(_SCRIPTS / "daily_baselines.sh", script)
    bin_dir = tmp_path / ".local" / "bin"  # first on the PATH the script builds
    bin_dir.mkdir(parents=True)
    stubs = {
        "git": f'case "$1" in branch) echo {branch} ;; *) echo abc123 ;; esac',
        "uv": 'echo "ran $*"',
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


def test_wrapper_runs_capture_on_main(tmp_path: Path) -> None:
    code, out = _run_wrapper(tmp_path, "main")
    assert code == 0
    assert "ran run python scripts/sleeper/capture_projection_baselines.py" in out


def test_wrapper_refuses_other_branches(tmp_path: Path) -> None:
    code, out = _run_wrapper(tmp_path, "dev")
    assert code == 3
    assert "refusing" in out
    assert "ran run" not in out
