from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from mira_engine.channels import ui as ui_mod
from mira_engine.mcp_hub import bundle as bundle_mod


def test_extract_zip_into_references_enforces_entry_and_byte_limits_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_dir = tmp_path / "proj"
    references_dir = project_dir / "references"
    references_dir.mkdir(parents=True)

    # 1. Too many entries
    many_zip = references_dir / "many.zip"
    with zipfile.ZipFile(many_zip, "w") as zf:
        for i in range(10):
            zf.writestr(f"paper_{i}.txt", f"content {i}")

    monkeypatch.setattr(ui_mod, "_MAX_REF_ZIP_ENTRIES", 5)
    with pytest.raises(ValueError, match="entries"):
        ui_mod._extract_zip_into_references(many_zip, references_dir, project_dir)
    assert not (references_dir / "many").exists()

    # 2. Exceeds extracted byte budget
    monkeypatch.setattr(ui_mod, "_MAX_REF_ZIP_ENTRIES", 100)
    monkeypatch.setattr(ui_mod, "_MAX_REF_ZIP_EXTRACTED_BYTES", 200)
    big_zip = references_dir / "big.zip"
    with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", "A" * 150)
        zf.writestr("b.txt", "B" * 150)

    with pytest.raises(ValueError, match="size|large|limit|bytes"):
        ui_mod._extract_zip_into_references(big_zip, references_dir, project_dir)
    assert not (references_dir / "big").exists()

    # 3. Symlink entry refused
    sym_zip = references_dir / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777) << 16
        zf.writestr(info, "/etc/passwd")

    with pytest.raises(ValueError, match="symlink"):
        ui_mod._extract_zip_into_references(sym_zip, references_dir, project_dir)
    assert not (references_dir / "sym").exists()


def test_mcp_bundle_stage_archive_counts_actual_extracted_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "mira-home"))
    monkeypatch.setattr(bundle_mod, "MAX_EXTRACTED_BYTES", 100)

    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("server.py", "x" * 150)

    with pytest.raises(bundle_mod.BundleError, match="larger"):
        bundle_mod.stage_archive(archive, "tok-limit")
    assert not (tmp_path / "mira-home" / "runtime" / "mcp-staging" / "tok-limit").exists()
