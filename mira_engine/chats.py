"""Working directories for UI Quick Chat conversations.

Each chat gets ``<workspace>/chats/<chat-id>/``, next to ``<workspace>/projects/``.
It is the default ``exec`` working directory for the chat's turns and the folder
the UI resource explorer opens for it.

Before this layout, the prompt told the model "Project Directory:
projects/<chat-id>" without saying what it was relative to, so files ended up
in ``<workspace>/.mira/projects/<chat-id>`` or ``<workspace>/projects/<chat-id>``.
A chat that already has such a folder keeps using it.

A private chat works in ``MIRA_HOME/private/chats/<chat-id>/`` instead; files
from before it became private stay where they were.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from mira_engine.projects import validate_project_id
from mira_engine.utils.private_dirs import open_private_directory

CHATS_DIRNAME = "chats"
_LEGACY_CHAT_PARENTS = (Path(".mira") / "projects", Path("projects"))


def chat_workdir(workspace: Path, chat_id: str) -> Path:
    """Return the chat's working directory without creating it.

    Raises ``ValueError`` for ids that cannot be a single path component.
    """
    chat_id = validate_project_id(chat_id)
    root = workspace.expanduser().resolve()
    current = root / CHATS_DIRNAME / chat_id
    if current.is_dir():
        return current
    for parent in _LEGACY_CHAT_PARENTS:
        legacy = root / parent / chat_id
        if legacy.is_dir():
            return legacy
    return current


def private_chat_workdir(chat_id: str) -> Path:
    """A private chat's folder: ``MIRA_HOME/private/chats/<chat-id>``.

    Only that chat's own turns can see it; normal sessions' tools cannot.
    """
    from mira_engine.config.loader import get_home_dir

    return get_home_dir().expanduser().resolve() / "private" / CHATS_DIRNAME / validate_project_id(chat_id)


def _ensure_private_workdir(path: Path) -> Path:
    with open_private_directory(path):
        pass
    return path


def ensure_private_chat_workdir(chat_id: str) -> Path:
    return _ensure_private_workdir(private_chat_workdir(chat_id))


def ensure_private_channel_workdir(session_key: str) -> Path:
    """Non-UI sessions get a separate namespace from user-selected Quick Chat IDs."""
    from mira_engine.config.loader import get_home_dir

    key = hashlib.sha256(session_key.encode("utf-8")).hexdigest()
    return _ensure_private_workdir(get_home_dir().expanduser().resolve() / "private" / "channels" / key)


def ensure_chat_workdir(workspace: Path, chat_id: str) -> Path:
    """Return the chat's working directory, creating it if needed."""
    path = chat_workdir(workspace, chat_id)
    path.mkdir(parents=True, exist_ok=True)
    return path
