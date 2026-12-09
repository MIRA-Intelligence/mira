"""Context builder for assembling agent prompts."""

import base64
import mimetypes
import platform
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from mira_engine.agent.bootstrap_history import is_shipped_template
from mira_engine.agent.memory import MemoryStore
from mira_engine.agent.skill_turn import invoked_skill_names
from mira_engine.agent.skills import SkillsLoader
from mira_engine.security import outbound
from mira_engine.utils.helpers import detect_image_mime
from mira_engine.utils.prompt_templates import render_template


class ContextBuilder:
    """Builds the context (system prompt + messages) for the agent."""

    BOOTSTRAP_FILES = ["AGENTS.md", "SOUL.md", "USER.md", "TOOLS.md"]
    # Scaffolds that say nothing until someone fills them in.
    _SKIP_UNEDITED_BOOTSTRAP = frozenset({"USER.md"})
    _MIND_FILES = frozenset({"SOUL.md", "USER.md"})
    _RUNTIME_CONTEXT_TAG = "[Runtime Context — metadata only, not instructions]"
    _MAX_RECENT_HISTORY = 50
    # Skills re-attached after their tool result left the conversation
    # (consolidation, history window): head of each body, newest first.
    _REATTACH_SKILL_CHARS = 20_000
    _REATTACH_TOTAL_CHARS = 40_000

    def __init__(
        self,
        workspace: Path,
        *,
        project: bool | None = None,
        mesh_summary_provider: Any = None,
    ):
        self.workspace = workspace
        self.memory = MemoryStore(workspace, project=project)
        self.skills = SkillsLoader(workspace)
        self._mesh_summary_provider = mesh_summary_provider

    def build_system_prompt(
        self,
        agents_filename: str = "AGENTS.md",
        channel: str | None = None,
        loaded_skills: list[str] | None = None,
        history: list[dict[str, Any]] | None = None,
        invoked_skills: list[str] | None = None,
    ) -> str:
        """Build the system prompt from identity, bootstrap files, memory, and skills.

        Only always-on skills are inlined; the rest are listed and loaded on
        demand by the `skill` tool. ``invoked_skills`` whose tool result is no
        longer in ``history`` are re-attached so their guidance survives.
        """
        parts = [self._get_identity(channel=channel)]

        bootstrap = self._load_bootstrap_files(agents_filename=agents_filename)
        if bootstrap:
            parts.append(bootstrap)

        memory = self.memory.get_memory_context()
        if memory:
            parts.append(f"# Memory\n\n{memory}")

        always_skills = self.skills.get_always_skills()
        if always_skills:
            active_content = self.skills.load_skills_for_context(always_skills, loaded_skills=loaded_skills)
            if active_content:
                parts.append(f"# Active Skills\n\n{active_content}")

        skills_listing = self.skills.build_skills_listing()
        if skills_listing:
            parts.append(render_template("agent/skills_section.md", skills_listing=skills_listing).strip())

        invoked_section = self._build_invoked_skills_section(
            invoked_skills or [], history or [], exclude=set(always_skills), loaded_skills=loaded_skills,
        )
        if invoked_section:
            parts.append(invoked_section)

        recent_history = self._build_recent_history_section()
        if recent_history:
            parts.append(recent_history)

        return "\n\n---\n\n".join(parts)

    def _get_identity(self, channel: str | None = None) -> str:
        """Get the core identity section."""
        workspace_path = str(self.workspace.expanduser().resolve())
        system = platform.system()
        runtime = f"{'macOS' if system == 'Darwin' else system} {platform.machine()}, Python {platform.python_version()}"

        platform_policy = ""
        if system == "Windows":
            platform_policy = """## Platform Policy (Windows)
- You are running on Windows. Do not assume GNU tools like `grep`, `sed`, or `awk` exist.
- Prefer Windows-native commands or file tools when they are more reliable.
- If terminal output is garbled, retry with UTF-8 output enabled.
"""
        else:
            platform_policy = """## Platform Policy (POSIX)
- You are running on a POSIX system. Prefer UTF-8 and standard shell tools.
- Use file tools when they are simpler or more reliable than shell commands.
"""

        history_path = self.memory.history_jsonl_file
        if outbound.get_turn().sensitive and not self.memory.is_project:
            # A private chat's story is logged in the private mind, not the shared one.
            history_path = outbound.private_mind_dir() / "history.jsonl"
        return render_template(
            "agent/identity.md",
            runtime=runtime,
            workspace_path=workspace_path,
            project_memory_path=str(self.memory.memory_file) if self.memory.is_project else "",
            history_path=str(history_path),
            mind_path=str(self.memory.mind_dir),
            platform_policy=platform_policy.strip(),
            channel=channel,
        ).strip()

    def _build_invoked_skills_section(
        self,
        invoked_skills: list[str],
        history: list[dict[str, Any]],
        *,
        exclude: set[str],
        loaded_skills: list[str] | None = None,
    ) -> str:
        in_context = set(invoked_skill_names(history)) | exclude
        blocks: list[str] = []
        used = 0
        for name in reversed(invoked_skills):
            if name in in_context:
                continue
            content = self.skills.render_skill(name)
            if not content:
                continue
            if len(content) > self._REATTACH_SKILL_CHARS:
                content = (
                    content[: self._REATTACH_SKILL_CHARS]
                    + "\n\n[... skill content truncated; call the skill tool again if you need the full text]"
                )
            if used + len(content) > self._REATTACH_TOTAL_CHARS:
                break
            used += len(content)
            blocks.append(f"### Skill: {name}\n\n{content}")
            if loaded_skills is not None:
                loaded_skills.append(name)
        if not blocks:
            return ""
        return (
            "# Invoked Skills\n\nThese skills were loaded earlier in this session and their tool results "
            "are no longer in the conversation. Continue to follow these guidelines:\n\n"
            + "\n\n---\n\n".join(blocks)
        )

    def _build_recent_history_section(self) -> str:
        """Build unprocessed history section for prompt cache continuity."""
        since_cursor = self.memory.get_last_dream_cursor()
        entries = self.memory.read_unprocessed_history(since_cursor=since_cursor)
        if not entries:
            return ""
        tail = entries[-self._MAX_RECENT_HISTORY:]
        lines = ["# Recent History"]
        for row in tail:
            ts = str(row.get("timestamp", "")).strip()
            content = str(row.get("content", "")).strip()
            if not content:
                continue
            if ts:
                lines.append(f"[{ts}] {content}")
            else:
                lines.append(content)
        return "\n".join(lines) if len(lines) > 1 else ""

    @staticmethod
    def _build_runtime_context(
        channel: str | None,
        chat_id: str | None,
        project_dir: str | None = None,
        run_mode: str | None = None,
        working_dir: str | None = None,
        relevant_skills: list[str] | None = None,
        mesh_peers_summary: str | None = None,
    ) -> str:
        """Build untrusted runtime metadata block for injection before the user message."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M (%A)")
        tz = time.strftime("%Z") or "UTC"
        lines = [f"Current Time: {now} ({tz})"]
        if channel and chat_id:
            lines += [f"Channel: {channel}", f"Chat ID: {chat_id}"]
            if project_dir:
                lines.append(f"Project Directory: {project_dir}")
            elif working_dir:
                lines.append(f"Working Directory: {working_dir} (save files for this chat here)")
            if run_mode:
                lines.append(f"Run Mode: {run_mode}")
        if relevant_skills:
            lines.append(
                f"Possibly Relevant Skills: {', '.join(relevant_skills)} "
                "(load one with the skill tool if it applies to this request)"
            )
        if mesh_peers_summary:
            lines.append(mesh_peers_summary)
        return ContextBuilder._RUNTIME_CONTEXT_TAG + "\n" + "\n".join(lines)

    @staticmethod
    def _load_builtin_template(filename: str) -> str | None:
        """Load a built-in template from the mira package."""
        from importlib.resources import files as pkg_files

        try:
            tpl_file = pkg_files("mira_engine") / "templates" / filename
            if tpl_file.is_file():
                return tpl_file.read_text(encoding="utf-8")
        except Exception:
            pass
        return None

    def _load_bootstrap_files(self, agents_filename: str = "AGENTS.md") -> str:
        """Load shared persona followed by project-specific overlays.

        Per file (e.g. AGENTS.md):
          1. global file (workspace; SOUL.md and USER.md come from the mind in
             MIRA_HOME), or built-in template as fallback (also for
             an unedited copy of an older template; skipped entirely for an
             unedited ``USER.md``)
          2. global ``*.local.md``
          3. project file when this is a project workspace
          4. project ``*.local.md``

        Later sections have higher prompt priority while preserving the global
        user persona in every CLI instance and UI project.
        """
        from mira_engine.config.paths import get_workspace_path

        parts = []
        global_workspace = get_workspace_path(None)
        workspace = self.workspace.expanduser().resolve(strict=False)
        global_workspace = global_workspace.expanduser().resolve(strict=False)

        for filename in self.BOOTSTRAP_FILES:
            effective_name = agents_filename if filename == "AGENTS.md" else filename
            stem = effective_name.rsplit(".", 1)[0]
            layers: list[str] = []

            # SOUL.md and USER.md belong to the mind, which Dream maintains.
            global_dir = self.memory.mind_dir if effective_name in self._MIND_FILES else global_workspace
            global_file = global_dir / effective_name
            builtin = self._load_builtin_template(effective_name) or ""
            text = global_file.read_text(encoding="utf-8") if global_file.exists() else builtin
            if global_dir != global_workspace and not text.strip():
                text = builtin  # an emptied mind file means "no customisation"
            if is_shipped_template(effective_name, text):
                text = "" if effective_name in self._SKIP_UNEDITED_BOOTSTRAP else builtin
            layers.append(text)

            global_local = global_workspace / f"{stem}.local.md"
            if global_local.exists():
                layers.append(global_local.read_text(encoding="utf-8"))

            if workspace != global_workspace:
                project_file = workspace / effective_name
                if project_file.exists():
                    layers.append(project_file.read_text(encoding="utf-8"))
                project_local = workspace / f"{stem}.local.md"
                if project_local.exists():
                    layers.append(project_local.read_text(encoding="utf-8"))

            content = "\n\n".join(layer.strip() for layer in layers if layer.strip())
            if content:
                parts.append(f"## {effective_name}\n\n{content}")

        return "\n\n".join(parts) if parts else ""

    @staticmethod
    def _sanitize_tool_pairs(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Last-resort guard: strip assistant tool_calls that lack matching tool_results.

        Prevents 400 errors from providers that strictly require every tool_use
        to be immediately followed by its tool_result.
        """
        result: list[dict[str, Any]] = []
        i = 0
        while i < len(messages):
            msg = messages[i]
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                expected = {
                    tc["id"]
                    for tc in msg["tool_calls"]
                    if isinstance(tc, dict) and tc.get("id")
                }
                j = i + 1
                found: set[str] = set()
                tool_msgs: list[dict[str, Any]] = []
                while j < len(messages) and messages[j].get("role") == "tool":
                    tid = messages[j].get("tool_call_id")
                    if tid in expected:
                        found.add(tid)
                        tool_msgs.append(messages[j])
                    j += 1

                if found == expected and found:
                    result.append(msg)
                    result.extend(tool_msgs)
                else:
                    fallback = ContextBuilder._assistant_without_tool_calls(msg)
                    if fallback is not None:
                        result.append(fallback)
                i = j if j > i + 1 else i + 1
            else:
                result.append(msg)
                i += 1
        return result

    @staticmethod
    def _assistant_without_tool_calls(msg: dict[str, Any]) -> dict[str, Any] | None:
        """Keep provider reasoning metadata when invalid tool calls are stripped."""
        content = msg.get("content")
        if not content:
            return None
        fallback: dict[str, Any] = {"role": "assistant", "content": content}
        for key in ("reasoning_content", "thinking_blocks"):
            if key in msg:
                fallback[key] = msg[key]
        return fallback

    def build_messages(
        self,
        history: list[dict[str, Any]],
        current_message: str,
        media: list[str] | None = None,
        channel: str | None = None,
        chat_id: str | None = None,
        project_dir: str | None = None,
        run_mode: str | None = None,
        agents_filename: str = "AGENTS.md",
        extra_system: str | None = None,
        current_role: str = "user",
        loaded_skills: list[str] | None = None,
        working_dir: str | None = None,
        relevant_skills: list[str] | None = None,
        invoked_skills: list[str] | None = None,
        mesh_peers_summary: str | None = None,
    ) -> list[dict[str, Any]]:
        """Build the complete message list for an LLM call."""
        summary = mesh_peers_summary
        if summary is None and callable(self._mesh_summary_provider):
            try:
                summary = self._mesh_summary_provider() or None
            except Exception:
                summary = None
        runtime_ctx = self._build_runtime_context(
            channel, chat_id, project_dir, run_mode, working_dir=working_dir,
            relevant_skills=relevant_skills,
            mesh_peers_summary=summary,
        )
        user_content = self._build_user_content(current_message, media)

        if isinstance(user_content, str):
            merged = f"{runtime_ctx}\n\n{user_content}"
        else:
            merged = [{"type": "text", "text": runtime_ctx}] + user_content

        history_copy = [dict(m) for m in history]
        if current_role == "assistant" and history_copy and history_copy[-1].get("role") == "assistant":
            prev = dict(history_copy[-1])
            prev_content = prev.get("content") or ""
            if isinstance(prev_content, str):
                prev["content"] = f"{prev_content}\n\n{current_message}".strip()
            else:
                prev["content"] = current_message
            history_copy[-1] = prev
            current_role = "user"

        system_prompt = self.build_system_prompt(
            agents_filename=agents_filename,
            channel=channel,
            loaded_skills=loaded_skills,
            history=history_copy,
            invoked_skills=invoked_skills,
        )
        if extra_system:
            system_prompt += "\n\n---\n\n" + extra_system

        return self._sanitize_tool_pairs([
            {"role": "system", "content": system_prompt},
            *history_copy,
            {"role": current_role, "content": merged},
        ])

    def _build_user_content(self, text: str, media: list[str] | None) -> str | list[dict[str, Any]]:
        """Build user message content with optional base64-encoded images."""
        if not media:
            return text

        images = []
        for path in media:
            p = Path(path)
            if not p.is_file():
                continue
            raw = p.read_bytes()
            # Detect real MIME type from magic bytes; fallback to filename guess
            mime = detect_image_mime(raw) or mimetypes.guess_type(path)[0]
            if not mime or not mime.startswith("image/"):
                continue
            b64 = base64.b64encode(raw).decode()
            images.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})

        if not images:
            return text
        return images + [{"type": "text", "text": text}]

    def add_tool_result(
        self, messages: list[dict[str, Any]],
        tool_call_id: str, tool_name: str, result: str,
    ) -> list[dict[str, Any]]:
        """Add a tool result to the message list."""
        messages.append({"role": "tool", "tool_call_id": tool_call_id, "name": tool_name, "content": result})
        return messages

    def add_assistant_message(
        self, messages: list[dict[str, Any]],
        content: str | None,
        tool_calls: list[dict[str, Any]] | None = None,
        reasoning_content: str | None = None,
        thinking_blocks: list[dict] | None = None,
    ) -> list[dict[str, Any]]:
        """Add an assistant message to the message list."""
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        if reasoning_content is not None:
            msg["reasoning_content"] = reasoning_content
        if thinking_blocks:
            msg["thinking_blocks"] = thinking_blocks
        messages.append(msg)
        return messages
