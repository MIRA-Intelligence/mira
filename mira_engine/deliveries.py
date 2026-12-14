"""Explicit UI attachments. A ZIP signature is a hint, never an install grant."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO
from uuid import uuid4

from loguru import logger

from mira_engine.mcp_hub import bundle

CHECKS = "_attachment_checks"
MAX_ATTACHMENTS = 16
MAX_BYTES = 2 * 1024**3
_PROBE_BYTES = 128 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-f]{32}")


def enabled() -> bool:
    return os.getenv("MIRA_DELIVERY_CARDS", "1").strip().lower() not in {"0", "no", "false", "off"}


def local_file(root: Path, raw: str) -> Path:
    """Resolve only real files below the originating chat/project, never remote or hidden paths."""
    if not raw or not isinstance(raw, str) or not root.is_absolute() or root.resolve() != root:
        raise ValueError("invalid attachment root or name")
    if any(ord(ch) < 32 for ch in raw):
        raise ValueError("invalid attachment name")
    path = Path(raw)
    relative = (root / path).relative_to(root)
    if not relative.parts or any(
        part.startswith((".", "~")) or ":" in part or "\\" in part for part in relative.parts
    ):
        raise ValueError("invalid attachment path")
    target = root / relative
    if target.resolve(strict=True) != target:
        raise ValueError("attachment is not a direct file")
    info = target.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise ValueError("unsupported attachment")
    return target


def _open_file(path: Path) -> BinaryIO:
    """Keep validation and reading on the same file, not a later directory entry."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("unsupported attachment")

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    stream = open(path, "rb", opener=opener)
    if not os.path.samestat(info, os.fstat(stream.fileno())) or path.resolve() != path:
        stream.close()
        raise ValueError("attachment has changed")
    return stream


def _probe_zip(stream) -> dict[str, str]:
    """Bounded, in-memory recognition of the two bundle layouts accepted by the installer."""
    with zipfile.ZipFile(stream) as archive:
        entries = archive.infolist()
        if not entries or len(entries) > bundle.MAX_FILES:
            return {}
        files = {}
        total = 0
        for entry in entries:
            path = PurePosixPath(entry.filename.replace("\\", "/"))
            total += entry.file_size
            if (
                not path.parts
                or path.is_absolute()
                or ".." in path.parts
                or path in files
                or any(":" in part for part in path.parts)
                or stat.S_ISLNK(entry.external_attr >> 16)
                or entry.flag_bits & 1
                or total > bundle.MAX_EXTRACTED_BYTES
            ):
                return {}
            if not entry.is_dir() and not bundle._skipped(path.parts):
                files[path] = entry
        roots = {path.parts[0] for path in files}
        if len(roots) == 1 and all(len(p.parts) > 1 for p in files):
            files = {PurePosixPath(*p.parts[1:]): entry for p, entry in files.items()}

        def read(name: str) -> str:
            entry = files.get(PurePosixPath(name))
            if not entry or entry.file_size > _PROBE_BYTES:
                return ""
            return archive.read(entry).decode("utf-8", "replace")

        manifest = {}
        if PurePosixPath(bundle.MANIFEST) in files:
            manifest = json.loads(read(bundle.MANIFEST))
            if not isinstance(manifest, dict):
                return {}
        entry = manifest.get("entry")
        if entry is not None:
            if (
                not isinstance(entry, str)
                or not entry.endswith(".py")
                or PurePosixPath(entry) not in files
            ):
                return {}
        else:
            candidates = [p for p in files if p.suffix == ".py" and str(p.parent) in (".", "src")]
            for path in candidates[:16]:
                source = read(str(path))
                if "__main__" in source and re.search(r"\b(FastMCP|Server)\(", source):
                    break
            else:
                return {}
        python = manifest.get("python") or bundle._usage_python(
            read("USAGE.md") or read("README.md")
        )
        result = {"kind": "mcp_bundle"}
        if isinstance(python, str) and re.fullmatch(r"3\.\d+(\.\d+)?", python):
            result["python"] = python
        return result


def archive_contents(stream: BinaryIO) -> dict[str, Any]:
    """Read a short directory listing for the user's preview, without extracting a bundle."""
    with zipfile.ZipFile(stream) as archive:
        files = [item for item in archive.infolist() if not item.is_dir()]
        return {"total": len(files), "names": [item.filename[:256] for item in files[:50]]}


def capture(root: Path, paths: list[str]) -> list[dict[str, Any]]:
    """Snapshot explicit files only. One unreadable attachment must not drop the message."""
    cards: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for raw in paths[:MAX_ATTACHMENTS]:
        try:
            path = local_file(root, raw)
            if path in seen:
                continue
            seen.add(path)
            with _open_file(path) as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                size = os.fstat(stream.fileno()).st_size
                card = {
                    "id": uuid4().hex,
                    "path": path.relative_to(root).as_posix(),
                    "name": path.name,
                    "size": size,
                    "sha256": digest,
                    "kind": "file",
                    "verification": "unverified",
                }
                if path.suffix.lower() == ".zip":
                    try:
                        card.update(_probe_zip(stream))
                    except Exception:
                        # An invalid ZIP is still a downloadable file.
                        logger.debug("Could not recognize attachment as a bundle")
                cards.append(card)
        except (OSError, RuntimeError, ValueError, TypeError):
            continue
    return cards


def _binding(card: dict) -> str:
    return hashlib.sha256(f"{card['path']}\0{card['sha256']}".encode()).hexdigest()


def record_checks(metadata: dict, harness, passed: bool, cards: list[dict]) -> None:
    """Only host-observed gate success plus its pinned file map can promote a candidate."""
    if not cards or not enabled():
        return
    root = harness.discover_project_root() or harness.workspace
    if not root.is_relative_to(harness.workspace):
        return
    proofs = dict(metadata.get(CHECKS) or {})
    pinned = {}
    if passed and harness.spec.state_file:
        state = local_file(root, harness.spec.state_file)
        if state.stat().st_size <= 4 * 1024**2:
            pinned = (
                json.loads(state.read_text(encoding="utf-8")).get("completion", {}).get("files", {})
            )
    for card in cards:
        verdict = "failed" if not passed and harness.gate_failures else "unverified"
        if passed and isinstance(pinned, dict):
            path = harness.workspace / card["path"]
            if path.is_relative_to(root):
                digest = pinned.get(path.relative_to(root).as_posix())
                if digest:
                    verdict = _binding(card) if digest == card["sha256"] else "changed"
        proofs[card["id"]] = verdict
    # Keep session metadata bounded. Evicted cards retain their download, never a grant.
    metadata[CHECKS] = dict(list(proofs.items())[-128:])


def describe(card: dict, metadata: dict, active: bool) -> dict[str, Any]:
    """Project a stored attachment into the wire shape without trusting a saved UI badge."""
    if (
        not isinstance(card, dict)
        or not isinstance(card.get("id"), str)
        or not _ID.fullmatch(card["id"])
    ):
        return {}
    path = card.get("path")
    if (
        not isinstance(path, str)
        or not path
        or PurePosixPath(path).is_absolute()
        or any(p.startswith((".", "~")) or ":" in p or "\\" in p for p in PurePosixPath(path).parts)
        or PurePosixPath(path).name != card.get("name")
        or card.get("kind") not in ("file", "mcp_bundle")
        or type(card.get("size")) is not int
        or not 0 <= card["size"] <= MAX_BYTES
        or not isinstance(card.get("sha256"), str)
        or not _DIGEST.fullmatch(card["sha256"])
    ):
        return {}
    checks = metadata.get(CHECKS)
    proof = checks.get(card["id"]) if isinstance(checks, dict) else None
    verdict = "unverified"
    if card["kind"] == "mcp_bundle":
        if proof == _binding(card):
            verdict = "verified"
        elif proof in ("failed", "changed"):
            verdict = proof
        elif active and card.get("verification") == "pending":
            verdict = "pending"
    safe = {key: card[key] for key in ("id", "name", "path", "size", "sha256", "kind")}
    if isinstance(card.get("python"), str) and re.fullmatch(r"3\.\d+(\.\d+)?", card["python"]):
        safe["python"] = card["python"]
    return {**safe, "verification": verdict}


def checked_file(root: Path, card: dict) -> tuple[BinaryIO | None, dict]:
    """Never silently substitute the latest file at a reused path."""
    if card["verification"] == "changed":
        return None, card
    try:
        path = local_file(root, card["path"])
        stream = _open_file(path)
        try:
            if (
                os.fstat(stream.fileno()).st_size == card["size"]
                and hashlib.file_digest(stream, "sha256").hexdigest() == card["sha256"]
            ):
                stream.seek(0)
                return stream, card
        except BaseException:
            stream.close()
            raise
        stream.close()
    except FileNotFoundError:
        return None, {**card, "verification": "missing"}
    except (OSError, ValueError, RuntimeError):
        pass
    return None, {**card, "verification": "changed"}
