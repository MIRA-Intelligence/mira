from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def test_pyinstaller_spec_preserves_onefile_until_mac_bundle_opt_in() -> None:
    spec = _read("mira-engine.spec")

    assert 'sys.platform == "darwin" and os.environ.get("MIRA_MACOS_ONEDIR") == "1"' in spec
    windows_branch, non_windows_branch = spec.split('if sys.platform == "win32" or mac_bundle:', 1)[1].split("else:", 1)

    assert "exclude_binaries=True" in windows_branch
    assert "COLLECT(" in windows_branch
    assert "a.binaries" in windows_branch
    assert "a.datas" in windows_branch
    assert 'name="mira-engine"' in windows_branch

    assert "COLLECT(" not in non_windows_branch
    assert "a.binaries" in non_windows_branch
    assert "a.datas" in non_windows_branch


def test_frozen_bootstrap_precedes_facade_and_includes_ca_bundle() -> None:
    # The public facade imports the HTTP clients, some of which cache contexts.
    init = _read("mira_engine/__init__.py")
    assert init.index("ensure_ca_bundle()") < init.index("from mira_engine.mira_engine import")
    assert "'certifi'" in _read("mira-engine.spec")


def test_release_checks_frozen_tls_before_collecting_assets() -> None:
    workflow = _read(".github/workflows/agent-release.yml")
    assert (
        workflow.index("pyinstaller --clean mira-engine.spec")
        < workflow.index("python scripts/smoke_frozen_tls.py")
        < workflow.index("Collect release artifacts")
    )


def test_agent_release_uses_windows_onedir_zip_artifact() -> None:
    workflow = _read(".github/workflows/agent-release.yml")

    assert 'Path("dist") / "mira-engine" / exe_name' in workflow
    assert 'src = Path("dist") / "mira-engine"' in workflow
    assert 'exe = src / "mira-engine.exe"' in workflow
    assert "mira-engine-windows-x86_64.zip" in workflow
    assert "mira-engine-windows-x86_64.exe" not in workflow
    assert "path.relative_to(src.parent).as_posix()" in workflow


def test_service_cli_does_not_load_model_runtime():
    import subprocess
    import sys

    subprocess.run([sys.executable, "-c", (
        "import sys; from mira_engine.cli.agent_service import app; "
        "assert 'mira_engine.mira_engine' not in sys.modules; "
        "assert 'mira_engine.agent.loop' not in sys.modules"
    )], cwd=ROOT, check=True)


def test_mac_release_packages_both_engine_layouts_before_publishing() -> None:
    workflow = _read(".github/workflows/agent-release.yml")
    assert (
        workflow.index("pyinstaller --clean mira-engine.spec")
        < workflow.index("MIRA_MACOS_ONEDIR: '1'")
        < workflow.index("--distpath build/mac-dist")
        < workflow.index('python -m pip install "trustme')
        < workflow.index("MIRA_FROZEN_ENGINE: build/mac-dist/mira-engine/mira-engine")
        < workflow.index("Collect release artifacts")
    )
    assert "cp dist/mira-engine release-artifacts/mira-engine-macos-${ARCH}" in workflow
    assert 'mira-engine-macos-${ARCH}-onedir.tar.gz" -C build/mac-dist mira-engine' in workflow
