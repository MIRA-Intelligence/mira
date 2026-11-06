"""Fixtures for the segmentation MCP tests: a fake *tool environment*.

TotalSegmentator is expected to live in its own environment (``uv tool install``),
so the tests build a miniature one — a ``bin/`` directory holding a stub
interpreter (which answers the metadata and hardware probes) plus the console
scripts the distribution installs. Nothing here needs torch, GPU or network.
"""

from __future__ import annotations

import os
import site
import sys
from pathlib import Path

import pytest

#: Answers the two one-liners the engine runs through the tool interpreter.
STUB_PYTHON = """#!/bin/sh
case "$*" in
  *mira:task-weights*) echo '{"total": {"default": ["Dataset291_part1"], "fastest": ["Dataset298_total_6mm"]}, "total_mr": {"default": ["Dataset850_mr"]}}' ;;
  *importlib.metadata*) echo "2.11.0" ;;
  *"json.dumps(out)"*) echo '{"cpu_count": 8, "ram_bytes": 34359738368, "ram_available_bytes": 17179869184, "torch": "2.5.0", "cuda_available": false, "mps_available": false}' ;;
  *) echo "" ;;
esac
"""

#: A stand-in for the real CLI: writes one mask, statistics.json and run_report.json.
STUB_CLI = """#!/usr/bin/env python3
\"\"\"Fake TotalSegmentator CLI: the same flags, a tiny output tree.\"\"\"
import json
import os
import sys
import time
from pathlib import Path

argv = sys.argv[1:]
input_path = output = task = device = None
report = statistics = None
statistics_on = False
ml = False
i = 0
while i < len(argv):
    arg = argv[i]
    if arg in ("-i", "--task", "-o", "--device", "--report", "--statistics", "--roi_subset"):
        values = []
        j = i + 1
        while j < len(argv) and not argv[j].startswith("-"):
            values.append(argv[j])
            if arg != "--roi_subset":
                break
            j += 1
        if arg == "-i":
            input_path = values[0]
        elif arg == "-o":
            output = values[0]
        elif arg == "--task":
            task = values[0]
        elif arg == "--device":
            device = values[0]
        elif arg == "--report":
            report = values[0]
        elif arg == "--statistics":
            statistics = values[0]
            statistics_on = True
        i = j
        continue
    if arg == "--ml":
        ml = True
    i += 1

if not input_path or not output:
    print("fake TotalSegmentator: -i and -o are required", file=sys.stderr)
    sys.exit(2)
if os.environ.get("FAKE_TS_FAIL_ON") and os.environ["FAKE_TS_FAIL_ON"] in str(input_path):
    print("fake TotalSegmentator: refusing on purpose", file=sys.stderr)
    sys.exit(1)

time.sleep(float(os.environ.get("FAKE_TS_SLEEP", "0.05")))
out = Path(output)
if ml:
    # upstream documents -o as the multilabel *file* when --ml is used
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"multilabel")
else:
    out.mkdir(parents=True, exist_ok=True)
    (out / "liver.nii.gz").write_bytes(b"mask")
    (out / "spleen.nii.gz").write_bytes(b"mask")
if statistics_on and statistics:
    Path(statistics).write_text(json.dumps({"liver": {"volume": 1400.0, "intensity": 55.2}}), encoding="utf-8")
if report:
    Path(report).write_text(json.dumps({"task": task, "device": device, "input": str(input_path)}), encoding="utf-8")
print(f"fake TotalSegmentator done: {input_path}")
"""

STUB_INFO = """#!/bin/sh
echo '{"totalsegmentator_version": "2.18.0", "tasks": {"total": {"modality": "CT", "license_required": false, "classes": {"1": "spleen", "2": "kidney_right", "3": "kidney_left"}}, "total_mr": {"modality": "MR", "license_required": false, "classes": {"1": "brain"}}}}'
"""

STUB_MCP = """#!/bin/sh
echo "fake totalseg_mcp"
"""

#: Stands in for uv on PATH. It answers ``--version`` because ``detect_uv()``
#: rejects anything it cannot parse, and the installer tests assert on the argv.
STUB_PACKAGE_MANAGER = """#!/bin/sh
case "$1" in
  --version) echo "uv 9.9.9" ;;
  *) echo "fake uv $*" ;;
esac
"""


def _inside(path: str, base: Path) -> bool:
    """Is the PATH entry *path* (a directory or a directory holding it) under *base*?"""
    try:
        resolved = Path(path).resolve()
    except OSError:  # pragma: no cover - unreadable PATH entry
        return False
    return resolved == base or base in resolved.parents


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every probe — cache, weights, license, tool environments — in tmp.

    Two doors lead back to the developer's machine and both are closed here:

    * The environment scan walks the login home (``~/.local/share/uv/tools``,
      ``~/.local/pipx/venvs``, ``~/miniconda3``, …) *whatever PATH says*, so a real
      ``uv tool install`` would make these tests see TotalSegmentator as installed
      (and run it for real). HOME and the XDG roots derived from it are pinned here.
    * It also looks next to any ``totalseg_mcp``/``TotalSegmentator`` found on
      PATH, which is where the developer's own ``~/.local/bin`` shims live. PATH
      entries inside the real login home are dropped; a stub package manager takes
      their place, so ``install_commands()`` still has something to resolve.
    """
    home = tmp_path / "mira-home"
    home.mkdir()
    real_home = Path(os.environ["HOME"]).resolve() if os.environ.get("HOME") else None
    fake_home = tmp_path / "home"
    (fake_home / ".local" / "bin").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(fake_home / ".cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
    monkeypatch.setenv("MIRA_HOME", str(home))
    # Subprocesses (the MCP server, the installer worker) are started as
    # ``sys.executable -m mira_engine …`` with HOME in their environment, and the
    # engine's dependencies live in the interpreter's user site-packages, which is
    # derived from HOME — so pinning HOME alone would leave them without loguru.
    # Symlink the real user site into the fake home: children keep importing the
    # engine (and a child's own ``~/.mira`` stays inside the tmp tree, because
    # MIRA_HOME is not forwarded to an MCP stdio child, only HOME is).
    real_site = Path(site.getusersitepackages())
    if real_site.is_dir():
        try:
            relative = real_site.relative_to(site.getuserbase())
        except ValueError:  # pragma: no cover - non-standard layout
            relative = Path("lib") / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        fake_site = fake_home / ".local" / relative
        fake_site.parent.mkdir(parents=True, exist_ok=True)
        try:
            fake_site.symlink_to(real_site, target_is_directory=True)
        except OSError:  # pragma: no cover - filesystem without symlinks
            pass
    monkeypatch.setenv("TOTALSEG_HOME_DIR", str(tmp_path / "totalsegmentator"))
    monkeypatch.delenv("TOTALSEG_WEIGHTS_PATH", raising=False)

    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    uv = stub_bin / "uv"
    uv.write_text(STUB_PACKAGE_MANAGER, encoding="utf-8")
    uv.chmod(0o755)
    kept = [
        entry
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and not (real_home and _inside(entry, real_home))
    ]
    monkeypatch.setenv("PATH", os.pathsep.join([str(stub_bin), *kept]))
    return home


@pytest.fixture()
def fake_tool_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A miniature install of TotalSegmentator, in MIRA's own tool directory.

    The layout matches what ``uv tool install`` produces under
    ``UV_TOOL_DIR`` (``toolenv/<name>/bin``), so the environment scan finds it as
    a *MIRA-managed* install — which is what the worker verifies before it
    reports success. It is also put first on PATH, because the developer's real
    ``~/.local/bin`` is where an unmanaged install would otherwise be found.
    """
    from mira_mcps.segmentation import environment

    bin_dir = environment.toolenv_dir() / "totalsegmentator" / "bin"
    bin_dir.mkdir(parents=True)
    for name, script in (
        ("python", STUB_PYTHON),
        ("TotalSegmentator", STUB_CLI),
        ("totalseg_mcp", STUB_MCP),
        ("totalseg_info", STUB_INFO),
        ("totalseg_set_license", STUB_MCP),
    ):
        path = bin_dir / name
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("FAKE_TS_FAIL_ON", raising=False)
    # The fixture's HOME pins TOTALSEG_HOME_DIR to tmp_path/totalsegmentator; a
    # MIRA install keeps it in its own tool dir, so point it there for the
    # tests that exercise the managed layout.
    monkeypatch.setenv("TOTALSEG_HOME_DIR", str(environment.tool_home()))
    # the fake env's cache must not leak between tests
    environment._catalog_cache.clear()
    monkeypatch.setattr(environment, "cache_path", lambda: tmp_path / "environment.json")
    return bin_dir


@pytest.fixture()
def project_dir(tmp_path: Path) -> Path:
    """A minimal MIRA project: the ``task_plan.json`` marker is what discovery keys on."""
    project = tmp_path / "workspace" / "PRJ-0001"
    (project / "data").mkdir(parents=True)
    (project / "task_plan.json").write_text("{}", encoding="utf-8")
    return project


@pytest.fixture()
def nifti_input(project_dir: Path) -> Path:
    """Three subjects under ``data/raw``, names chosen to exercise key sanitising."""
    raw = project_dir / "data" / "raw"
    (raw / "sub-01").mkdir(parents=True)
    (raw / "sub-02").mkdir(parents=True)
    (raw / "sub-01" / "T1w.nii.gz").write_bytes(b"nifti")
    (raw / "sub-02" / "T1w.nii.gz").write_bytes(b"nifti")
    (raw / "sub 03 scan.nii").write_bytes(b"nifti")
    return raw
