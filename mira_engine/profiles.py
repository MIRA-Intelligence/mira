"""Built-in and user-defined custom agent profiles backed by ``AGENTS.md`` files.

``auto`` selects a profile once at session start and has no instructions of its own.

Built-in profiles:
  - ``normal``   -> ``AGENTS.md``
  - ``engineer`` -> ``AGENTS_EG.md``
  - ``research`` -> ``AGENTS_RS.md``
  - ``team``     -> ``AGENTS_TM.md`` (multi-role presentation in Chat and Project)

Custom profiles live under ``<MIRA_HOME>/profiles/<slug>/``:
  - ``profile.json``: ``{"id": "custom:<slug>", "slug": "<slug>", "name": "...", ...}``
  - ``AGENTS.md``: user-authored Markdown instructions loaded in place of the
    built-in ``AGENTS*.md`` bootstrap file in both Quick Chat and Project modes.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mira_engine.config.paths import get_home_dir

# Keep existing custom:auto and custom:normal profiles accessible after upgrade.
_RESERVED_SLUGS = frozenset({"engineer", "research", "team"})
CUSTOM_PROFILE_PREFIX = "custom:"

_BUILTIN_FILES: dict[str, str] = {
    "normal": "AGENTS.md",
    "engineer": "AGENTS_EG.md",
    "research": "AGENTS_RS.md",
    "team": "AGENTS_TM.md",
}

BUILTIN_PROFILES = tuple(_BUILTIN_FILES)
AUTO_PROFILE_TARGETS = ("normal", "research", "engineer")
BUILTIN_PROFILE_DESCRIPTIONS = {
    "normal": (
        "General help, writing, explanations and how-to questions, including software installation instructions, "
        "command examples and usage advice. Default for unclear requests."
    ),
    "research": "Scientific questions, study design, literature review, experimental methods and evidence analysis.",
    "engineer": (
        "Hands-on engineering work requested by the user: implement or review code, diagnose a concrete failure, "
        "run tests, install, configure, deploy or optimize a system. Exclude general questions about how to do it."
    ),
    "team": "Coordinate multiple roles for independent review and collaborative work. Manual selection only.",
}


def auto_profile_descriptions(custom: list[dict[str, Any]]) -> dict[str, str]:
    """Only this catalog, never custom AGENTS.md contents, goes to the selector."""
    descriptions = {key: BUILTIN_PROFILE_DESCRIPTIONS[key] for key in AUTO_PROFILE_TARGETS}
    descriptions.update({p["id"]: p["description"] for p in custom if p["description"]})
    return descriptions


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_MAX_NAME_CHARS = 60
_MAX_DESC_CHARS = 240
_MAX_CONTENT_CHARS = 64_000

DEFAULT_CUSTOM_AGENTS_TEMPLATE_ZH = """# 自定义 Agent 行为规范（AGENTS.md）

## 角色定位
你是一位专注、严谨的智能助手，请遵循以下工作规范响应用户请求。

## 核心原则
1. **先结论后细节**：优先给出清晰结论或可执行方案，再展开推理过程与依据。
2. **严谨核验**：涉及代码、数据或事实时，先查阅实际文件与输出，不凭空臆测。
3. **简洁结构化**：善用列表、表格和代码块组织回复，避免冗余套话。

## 输出约定
- 遇到关键前提缺失时，先列出清晰假设或向用户确认 1–2 个关键问题。
- 涉及文件修改或命令执行后，简明总结变更点与验证结果。
"""

DEFAULT_CUSTOM_AGENTS_TEMPLATE_EN = """# Custom Agent Instructions (AGENTS.md)

## Role
You are a focused, rigorous assistant following the guidelines below for every turn.

## Core Principles
1. **Answer first**: Lead with the direct answer or actionable plan, then supporting details.
2. **Verify before claiming**: Inspect real files, logs, or outputs instead of guessing.
3. **Stay concise and structured**: Prefer clear headings, bullets, and minimal diffs.

## Output Conventions
- When critical requirements are ambiguous, state explicit assumptions or ask 1–2 targeted questions.
- After editing files or running commands, summarize what changed and how it was verified.
"""


def get_profiles_dir(home: Path | None = None) -> Path:
    """Return ``<MIRA_HOME>/profiles``."""
    base = Path(home).expanduser() if home is not None else get_home_dir()
    return base / "profiles"


def is_custom_profile_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    raw = value.strip().lower()
    if not raw.startswith(CUSTOM_PROFILE_PREFIX):
        return False
    slug = raw[len(CUSTOM_PROFILE_PREFIX):]
    return bool(_SLUG_RE.match(slug)) and slug not in _RESERVED_SLUGS


def custom_profile_slug(value: object) -> str | None:
    if not is_custom_profile_id(value):
        return None
    assert isinstance(value, str)
    return value.strip().lower()[len(CUSTOM_PROFILE_PREFIX):]


def is_valid_agent_profile(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower()
    return normalized == "auto" or normalized in _BUILTIN_FILES or is_custom_profile_id(normalized)


def normalize_agent_profile_id(value: object, *, default: str = "auto") -> str:
    """Accept concrete profiles and the existing auto selector on the wire."""
    if isinstance(value, str) and is_valid_agent_profile(value):
        return value.strip().lower()
    return default


def slugify_profile_name(name: str, *, fallback_prefix: str = "profile") -> str:
    """Derive a safe filesystem slug from a display name (supports non-ASCII names)."""
    ascii_part = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if ascii_part and ascii_part not in _RESERVED_SLUGS and _SLUG_RE.match(ascii_part[:48]):
        return ascii_part[:48].rstrip("-_")
    return f"{fallback_prefix}-{secrets.token_hex(3)}"


def validate_custom_slug(raw: str) -> str:
    slug = raw.strip().lower()
    if slug.startswith(CUSTOM_PROFILE_PREFIX):
        slug = slug[len(CUSTOM_PROFILE_PREFIX):]
    if not _SLUG_RE.match(slug):
        raise ValueError(
            "Profile slug must start with a letter/digit and contain only lowercase letters, digits, '-' or '_' (max 48 chars)"
        )
    if slug in _RESERVED_SLUGS:
        raise ValueError(f"Profile slug '{slug}' is reserved for a built-in profile")
    return slug


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _profile_content(directory: Path) -> str | None:
    path = directory / "AGENTS.md"
    if directory.parent.is_symlink() or directory.is_symlink() or path.is_symlink():
        return None
    try:
        if not path.is_file() or path.stat().st_size > 4 * _MAX_CONTENT_CHARS:
            return None
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return text if text and len(text) <= _MAX_CONTENT_CHARS else None


def _load_profile_dir(profile_dir: Path) -> dict[str, Any] | None:
    slug = profile_dir.name
    if not _SLUG_RE.match(slug) or slug in _RESERVED_SLUGS:
        return None
    agents_file = profile_dir / "AGENTS.md"
    content = _profile_content(profile_dir)
    if not content:
        return None

    meta: dict[str, Any] = {}
    meta_file = profile_dir / "profile.json"
    if not meta_file.is_symlink() and meta_file.is_file():
        try:
            loaded = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, UnicodeError, json.JSONDecodeError):
            pass

    name = str(meta.get("name") or slug).strip()[:_MAX_NAME_CHARS] or slug
    raw_desc = meta.get("description")
    description = raw_desc.strip()[:_MAX_DESC_CHARS] if isinstance(raw_desc, str) else ""
    created_at = str(meta.get("created_at") or "")
    updated_at = str(meta.get("updated_at") or "")
    return {
        "id": f"{CUSTOM_PROFILE_PREFIX}{slug}",
        "slug": slug,
        "name": name,
        "description": description,
        "content": content,
        "path": str(agents_file),
        "created_at": created_at,
        "updated_at": updated_at,
    }


def list_custom_profiles(home: Path | None = None) -> list[dict[str, Any]]:
    root = get_profiles_dir(home)
    if root.is_symlink() or not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        item = _load_profile_dir(entry)
        if item is not None:
            items.append(item)
    items.sort(key=lambda item: (item.get("created_at") or "", item["slug"]))
    return items


def get_custom_profile(profile_id_or_slug: str, home: Path | None = None) -> dict[str, Any] | None:
    try:
        slug = validate_custom_slug(profile_id_or_slug)
    except ValueError:
        return None
    return _load_profile_dir(get_profiles_dir(home) / slug)


def read_custom_profile_agents_md(profile_id: str, home: Path | None = None) -> str | None:
    slug = custom_profile_slug(profile_id)
    if not slug:
        return None
    return _profile_content(get_profiles_dir(home) / slug)


def save_custom_profile(
    *,
    name: str,
    content: str,
    slug: str | None = None,
    description: str = "",
    allow_overwrite: bool = True,
    home: Path | None = None,
) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Profile name is required")
    if len(clean_name) > _MAX_NAME_CHARS:
        raise ValueError(f"Profile name must be at most {_MAX_NAME_CHARS} characters")

    clean_content = content.replace("\r\n", "\n").strip()
    if not clean_content:
        raise ValueError("AGENTS.md content cannot be empty")
    if len(clean_content) > _MAX_CONTENT_CHARS:
        raise ValueError(f"AGENTS.md content exceeds {_MAX_CONTENT_CHARS} characters")

    if not isinstance(description, str) or not description.strip():
        raise ValueError("Profile description is required")
    clean_desc = description.strip()
    if len(clean_desc) > _MAX_DESC_CHARS:
        raise ValueError(f"Profile description must be at most {_MAX_DESC_CHARS} characters")
    root = get_profiles_dir(home)
    if root.is_symlink():
        raise ValueError("Profile storage must be a local directory")

    if slug is not None and slug.strip():
        resolved_slug = validate_custom_slug(slug)
        target_dir = root / resolved_slug
        if not allow_overwrite and target_dir.exists():
            raise FileExistsError(f"Profile '{resolved_slug}' already exists")
    else:
        base_slug = slugify_profile_name(clean_name)
        resolved_slug = base_slug
        counter = 2
        while (root / resolved_slug).exists():
            suffix = f"-{counter}"
            resolved_slug = f"{base_slug[:48 - len(suffix)]}{suffix}"
            counter += 1
        target_dir = root / resolved_slug

    if target_dir.is_symlink():
        raise ValueError("Profile directory must not be a symlink")
    existing = _load_profile_dir(target_dir)
    now = _now_iso()
    created_at = (existing.get("created_at") if existing else None) or now
    meta = {
        "id": f"{CUSTOM_PROFILE_PREFIX}{resolved_slug}",
        "slug": resolved_slug,
        "name": clean_name,
        "description": clean_desc,
        "created_at": created_at,
        "updated_at": now,
    }

    target_dir.mkdir(parents=True, exist_ok=allow_overwrite)
    _atomic_write_text(target_dir / "AGENTS.md", clean_content + "\n")
    _atomic_write_text(target_dir / "profile.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    loaded = _load_profile_dir(target_dir)
    assert loaded is not None
    return loaded


def delete_custom_profile(profile_id_or_slug: str, home: Path | None = None) -> bool:
    slug = validate_custom_slug(profile_id_or_slug)
    target_dir = get_profiles_dir(home) / slug
    if not _profile_content(target_dir):
        return False
    # These are user-editable directories: never remove unrelated files.
    (target_dir / "AGENTS.md").unlink()
    (target_dir / "profile.json").unlink(missing_ok=True)
    with suppress(OSError):
        target_dir.rmdir()
    return True


def resolve_agents_source(
    profile: str | None,
    *,
    default_filename: str = "AGENTS_RS.md",
    home: Path | None = None,
) -> tuple[str, str | None]:
    """Return ``(agents_filename, override_markdown)`` for ``profile``.

    For built-in profiles, ``override_markdown`` is ``None`` and the standard
    template/workspace lookup runs. For ``custom:<slug>``, ``override_markdown``
    contains the user's ``<MIRA_HOME>/profiles/<slug>/AGENTS.md`` text.
    """
    if not isinstance(profile, str) or not profile.strip():
        return default_filename, None
    normalized = profile.strip().lower()
    if normalized == "auto":
        normalized = "normal"
    if normalized in _BUILTIN_FILES:
        return _BUILTIN_FILES[normalized], None
    if is_custom_profile_id(normalized):
        custom_md = read_custom_profile_agents_md(normalized, home=home)
        if custom_md:
            return "AGENTS.md", custom_md
    return default_filename, None
