"""Refresh mira-faq's public text from a trusted, committed mira-docs checkout.

    python scripts/sync_mira_faq.py ../mira-docs --ref origin/main

Review new topics against SKILL.md. Maintain preview.md separately.
"""

import argparse
import re
import subprocess
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[1] / "mira_engine" / "skills" / "builtin_skills"
DEST = SKILLS / "tools" / "mira-faq" / "references"


def markdown(body: str, source: str) -> str:
    """Keep headings, paragraphs, examples and table rows. Drop site-only markup."""
    body = re.sub(r"(?ms)^import (?:\{.*?\}|\w+) from ['\"]@.*?;\s*", "", body)
    body = re.sub(r"(?ms)^<ScenarioPicker\n.*?^/>|<!--.*?-->", "", body)
    body = re.sub(r'(?m)^<Scenario .*?title="([^"]+)">', r"## \1", body)
    body = re.sub(r"(?m)^<summary>(.+)</summary>", r"### \1", body)
    body = re.sub(r"(?ms)^```mermaid.*?^```\s*$", "", body)
    lines = []
    fence = False
    for line in body.splitlines():
        if line.startswith("```"):
            fence = not fence
        elif not fence:
            if re.match(r"^\s*(?:</?(?:Scenario|Tabs?|TabItem|details|img)|\[?!\[)", line):
                continue
            if not line.strip() and (not lines or not lines[-1]):
                continue
            line = re.sub(r"^(#+ .+?)\s*\{#.*?\}$", r"\1", line)
            line = re.sub(r"\[([^]]+)\]\((?:\.|/|#)[^)]*\)", r"\1", line)
        lines.append(line.rstrip())
    if not lines or not lines[0].startswith("# ") or fence:
        raise ValueError(f"Check title or code fences for {source}")
    lines[1:1] = ["", source]
    return "\n".join(lines).rstrip() + "\n"


def snapshot(repo: Path, ref: str) -> dict[str, str]:
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args]).decode()

    sha = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()

    def read(name):
        return git("show", f"{sha}:docs/{name}").replace("\r\n", "\n")

    variables = dict(re.findall(r"`(PROJECT_[A-Z_]+)\s*=\s*([^`]+)`", read("variables.md")))
    version = re.search(r"^title: MIRA (\d+\.\d+\.\d+)", read("updates.md"), re.M)
    if not version:
        raise ValueError("Check the release baseline in docs/updates.md")
    pages = {}
    for path in git("ls-tree", "-r", "--name-only", sha, "docs/").splitlines():
        name = path.removeprefix("docs/")
        if not name.endswith((".md", ".mdx")) or name == "variables.md":
            continue
        body = read(name)
        front = ""
        if body.startswith("---\n"):
            front, body = body[4:].split("\n---\n", 1)
        if re.search(r"^(?:draft|unlisted):\s*true", front, re.M):
            continue
        slug = re.search(r"^slug:\s*(/\S*)", front, re.M)
        route = slug[1] if slug else "/" + re.sub(r"/(?:README|index)$", "", name.rsplit(".", 1)[0])
        filename = (route.rsplit("/", 1)[-1] or "intro") + ".md"
        if filename in pages or filename == "preview.md" or not re.fullmatch(r"/[a-zA-Z0-9/_-]*", route):
            raise ValueError(f"Unexpected or duplicate route in {path}")
        body = re.sub(r"\{\{(PROJECT_[A-Z_]+)\}\}", lambda m: variables[m[1]], body)
        url = "https://mira-intelligence.github.io/docs" + route.rstrip("/")
        pages[filename] = markdown(body, f"[MIRA Docs {version[1]}]({url})")
    if not pages:
        raise ValueError("No public pages found")
    print(f"{len(pages)} pages from {sha}")
    return pages


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("--ref", default="origin/main")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    snapshot_files = snapshot(args.repo, args.ref)
    stale = {p.name for p in DEST.glob("*.md")} - snapshot_files.keys() - {"preview.md"}
    if stale:
        raise SystemExit(f"Review removed or renamed pages before syncing: {sorted(stale)}")
    for name, content in snapshot_files.items():
        dest = DEST / name
        if args.check:
            if not dest.is_file() or dest.read_text(encoding="utf-8") != content:
                raise SystemExit(f"Offline page differs: {name}")
        else:
            dest.write_bytes(content.encode("utf-8"))
