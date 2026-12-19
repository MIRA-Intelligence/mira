"""Classify foreground discovery for progress feedback only, never for permissions."""

from __future__ import annotations

import re
import shlex

_LOOKUPS = {"list_dir", "read_file", "glob", "grep", "web_search", "web_fetch"}
_INSPECT = {
    "ls", "pwd", "tree", "du", "stat", "file", "strings", "cat", "head", "tail", "wc",
    "grep", "egrep", "fgrep", "rg", "ag", "which", "whereis", "locate", "ps", "lsof",
    "cut", "tr", "jq", "uname", "whoami", "readlink", "realpath",
}
_NEUTRAL = {"cd", "echo", "printf", "true", "false", ":"}
_SEPARATORS = {"|", "&&", "||", ";"}


def _inspect_only(argv: list[str]) -> bool:
    command, *args = argv
    name = command.rsplit("/", 1)[-1]
    if name == "find":
        return not any(a in {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf"}
                       for a in args)
    if name == "sed":
        # Recognise line-range previews, excluding in-place edits and scripts.
        return (len(args) >= 2 and args[0] == "-n"
                and bool(re.fullmatch(r"\d+(?:,(?:\d+|\$))?p", args[1])))
    if name == "git":
        if any(a.startswith("--output") for a in args):
            return False
        return bool(args) and args[0] in {"status", "show", "log", "diff", "grep", "ls-files", "rev-parse"}
    if name == "sort":
        return not any(a.startswith(("-o", "--output")) for a in args)
    if name in {"mira", "mira-engine", "codex"}:
        return args == ["status"] or bool(args) and args[-1] in {"--help", "-h", "--version"}
    return name in _INSPECT


def is_exploration(name: str, arguments: object) -> bool:
    if name != "exec":
        return name in _LOOKUPS
    if not isinstance(arguments, dict) or arguments.get("background"):
        return False
    command = arguments.get("command")
    if not isinstance(command, str) or not command or len(command) > 4096:
        return False
    # A mixed pipeline can be a build, a test, or a write. Count it only if
    # every substantive command is a known inspection. Never evaluate shell text.
    if any(mark in command for mark in ("\n", "`", "$(", "<", "\x00")):
        return False
    command = re.sub(r"(?<!\S)2>(?:&1|/dev/null)(?=\s|[;|&]|$)", " ", command)
    if ">" in command:
        return False
    lexer = shlex.shlex(command, posix=True, punctuation_chars="|;&")
    lexer.whitespace_split = True
    seen = False
    argv: list[str] = []
    try:
        for token in lexer:
            if token and all(c in "|;&" for c in token) and token not in _SEPARATORS:
                return False
            if token not in _SEPARATORS:
                argv.append(token)
                continue
            if not argv:
                return False
            if argv[0] not in _NEUTRAL:
                if not _inspect_only(argv):
                    return False
                seen = True
            argv = []
    except ValueError:
        return False
    if argv and argv[0] not in _NEUTRAL:
        return _inspect_only(argv)
    return seen
