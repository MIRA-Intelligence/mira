"""Classification cannot grant permissions. Mixed or opaque commands stay outside pauses."""

import pytest

from mira_engine.agent.guards.exploration import is_exploration


@pytest.mark.parametrize("command", [
    'cd ~/Code/mira && rg -n "my key" . | head -30',
    'which mira; mira --help 2>&1 | head -60',
    'ls -la ~/.mira/ 2>&1 | head -50; echo "---"; pwd',
    "sed -n '120,200p' module.py",
    "strings -a binary | grep oauth | sort",
    "git status --short && git diff",
    "find . -name '*.json' 2>/dev/null",
    "/bin/cat foo | wc -l",
])
def test_known_lookups(command):
    assert is_exploration("exec", {"command": command})
    assert not is_exploration("exec", {"command": command, "background": True})


@pytest.mark.parametrize("command", [
    "cd . && python train.py", "pytest | head -30", "rg x | bash", "ls; npm test",
    "cat input > out", "git diff --output=patch.txt", "git reset", "sed -i s/a/b/ file",
    "rg x && cp x y", "find . -type f -delete", "echo done", "cat $(run_task)",
    "ls &", "cat 'oops", "grep foo\npython job.py", "ls | tee out", None, {}, "a" * 9000,
])
def test_non_lookups(command):
    assert not is_exploration("exec", {"command": command})
