"""Prepare the Engine FAQ from the pinned public manual.

    git submodule update --init vendor/mira-docs
    python scripts/sync_mira_faq.py

The generated Markdown is build output. Update the docs gitlink to change
the manual version. A separate checkout and --ref can be used for review.
"""

import argparse
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "vendor" / "mira-docs"
SKILLS = ROOT / "mira_engine" / "builtin_skills"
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


def snapshot(repo: Path, ref: str = "HEAD") -> dict[str, str]:
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args]).decode()

    if not (repo / "docs/variables.md").is_file():
        raise ValueError("Run git submodule update --init vendor/mira-docs")
    # Docker mounts only the docs directory. Git checkouts always use committed files.
    if (repo / ".git").exists():
        sha = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()
        paths = git("ls-tree", "-r", "--name-only", sha, "docs/").splitlines()
    else:
        if ref != "HEAD":
            raise ValueError("--ref requires a Git checkout")
        sha = None
        paths = sorted(p.relative_to(repo).as_posix() for p in (repo / "docs").rglob("*") if p.is_file())

    def read(name):
        if sha is None:
            return (repo / "docs" / name).read_text(encoding="utf-8")
        return git("show", f"{sha}:docs/{name}").replace("\r\n", "\n")

    variables = dict(re.findall(r"`(PROJECT_[A-Z_]+)\s*=\s*([^`]+)`", read("variables.md")))
    version = re.search(r"^title: MIRA (\d+\.\d+\.\d+)", read("updates.md"), re.M)
    if not version:
        raise ValueError("Check the release baseline in docs/updates.md")
    pages = {}
    for path in paths:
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
        if filename in pages or not re.fullmatch(r"/[a-zA-Z0-9/_-]*", route):
            raise ValueError(f"Unexpected or duplicate route in {path}")
        body = re.sub(r"\{\{(PROJECT_[A-Z_]+)\}\}", lambda m: variables[m[1]], body)
        url = "https://mira-intelligence.github.io/docs" + route.rstrip("/")
        pages[filename] = markdown(body, f"[MIRA Docs {version[1]}]({url})")
    if not pages:
        raise ValueError("No public pages found")
    print(f"{len(pages)} pages from {sha or repo}")
    return pages


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, nargs="?", default=DOCS)
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    snapshot_files = snapshot(args.repo, args.ref)
    stale = {p.name for p in DEST.glob("*.md")} - snapshot_files.keys()
    if args.check and stale:
        raise SystemExit(f"Outdated pages: {sorted(stale)}")
    if not args.check:
        DEST.mkdir(parents=True, exist_ok=True)
        for name in stale:
            (DEST / name).unlink()
    for name, content in snapshot_files.items():
        dest = DEST / name
        if args.check:
            if not dest.is_file() or dest.read_text(encoding="utf-8") != content:
                raise SystemExit(f"Offline page differs: {name}")
        elif not dest.exists() or dest.read_bytes() != content.encode("utf-8"):
            dest.write_bytes(content.encode("utf-8"))
