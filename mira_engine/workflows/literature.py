"""Engine-local literature catalog and validation of run-scoped evidence."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from mira_engine.config.loader import get_home_dir
from mira_engine.utils.locks import interprocess_lock
from mira_engine.utils.private_dirs import open_private_directory

from .models import ResearchReference

WEB_SOURCES = {
    "google_scholar": ("Google Scholar", "scholar.google.com"),
    "arxiv": ("arXiv", "arxiv.org"),
    "semantic_scholar": ("Semantic Scholar", "semanticscholar.org"),
    "crossref": ("Crossref", "crossref.org"),
    "europe_pmc": ("Europe PMC", "europepmc.org"),
}
BUILTINS = {"pubmed": "PubMed", **{k: v[0] for k, v in WEB_SOURCES.items()}}
APIS = {
    "wos": ("Web of Science", "https://api.clarivate.com/apis/wos-starter/v1/documents"),
    "scopus": ("Scopus", "https://api.elsevier.com/content/search/scopus"),
}


def _path() -> Path:
    return get_home_dir().expanduser().resolve() / "private" / "literature-sources.json"


def _read() -> list[dict]:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


def _public(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "api_key"}


def mcp_choices() -> list[dict]:
    from mira_engine.agent.tools.mcp import mcp_status_snapshot

    return [
        tool
        for state in mcp_status_snapshot().values()
        if state["state"] == "connected"
        for tool in state.get("literature_tools", [])
    ]


def catalog() -> dict:
    return {"sources": [_public(row) for row in _read()], "tools": mcp_choices()}


def _domain(raw: str) -> str:
    parsed = urlsplit(raw if "://" in raw else "https://" + raw)
    host = (parsed.hostname or "").encode("idna").decode("ascii").lower()
    if (
        parsed.scheme not in ("https", "http")
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or ":" in parsed.netloc
        or len(host) > 253
        or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
        or host.endswith((".local", ".localhost", ".internal"))
    ):
        raise ValueError("invalid_domain")
    return host


def change_source(body: dict, key: str | None = None, *, delete: bool = False) -> dict:
    """Only a user action can change destinations. Replacing an API key never changes its host."""
    path = _path()
    with open_private_directory(path.parent), interprocess_lock(path):
        rows = _read()
        old = next((r for r in rows if r["key"] == key), None)
        if key and not old:
            raise ValueError("unknown_source")
        if delete:
            if not old:
                raise ValueError("unknown_source")
            rows.remove(old)
        else:
            kind = body.get("kind")
            if not isinstance(kind, str) or (old and old["kind"] != kind):
                raise ValueError("invalid_kind")
            label = body.get("label")
            if (
                not isinstance(label, str)
                or not 1 <= len(label.strip()) <= 70
                or not label.isprintable()
            ):
                raise ValueError("invalid_name")
            label = label.strip()
            names = [*BUILTINS.values(), *BUILTINS, *(r["label"] for r in rows if r != old)]
            if label.casefold() in {name.casefold() for name in names}:
                raise ValueError("duplicate_name")
            row = {"key": key or "custom_" + uuid4().hex, "kind": kind, "label": label}
            if kind == "web":
                row["domain"] = _domain(str(body.get("domain") or "").strip())
            elif kind in APIS:
                secret = body.get("api_key") or (old or {}).get("api_key")
                if not isinstance(secret, str) or not re.fullmatch(r"[!-~]{1,1024}", secret):
                    raise ValueError("invalid_api_key")
                row["api_key"] = secret
            elif kind == "mcp":
                choice = next(
                    (opt for opt in mcp_choices() if opt["tool"] == body.get("tool")), None
                )
                if not choice:
                    raise ValueError("invalid_tool")
                row.update(choice)
            else:
                raise ValueError("invalid_kind")
            if old:
                rows[rows.index(old)] = row
            else:
                rows.append(row)
        temp = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        )
        tmp = Path(temp.name)
        try:
            with temp:
                json.dump(rows, temp, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return {**catalog(), "changed": key if delete else row["key"]}


def resolve_source(key: str) -> dict | None:
    if key in WEB_SOURCES:
        label, domain = WEB_SOURCES[key]
        return {"key": key, "label": label, "domain": domain, "kind": "web"}
    return next((row for row in _read() if row["key"] == key), None)


def prepare_review(review: dict) -> dict:
    """Snapshot public metadata so saved runs survive source changes and never carry credentials."""
    if not isinstance(review, dict) or type(review.get("enabled")) is not bool:
        raise ValueError("invalid literature review")
    keys = review.get("sources", [])
    if not isinstance(keys, list) or any(not isinstance(k, str) for k in keys):
        raise ValueError("invalid literature sources")
    keys = list(dict.fromkeys(keys))
    if review["enabled"] and not keys:
        raise ValueError("choose at least one literature source")
    custom = (
        {row["key"]: _public(row) for row in _read()}
        if any(k not in BUILTINS for k in keys)
        else {}
    )
    if any(k not in BUILTINS and k not in custom for k in keys):
        raise ValueError("unknown literature source; refresh the source list")
    data = {"enabled": review["enabled"], "sources": keys}
    if custom:
        data["custom"] = {k: custom[k] for k in keys if k in custom}
    return data


def verified_references(review: dict, searches: list[dict], references: list[ResearchReference]):
    """Bind every external citation to a successful search from its own selected source."""
    from .service import WorkflowError

    selected = set(review.get("sources") or [])
    labels = {**BUILTINS, **{k: v["label"] for k, v in review.get("custom", {}).items()}}
    evidence: dict[str, set[str]] = {}
    dois = {}
    for entry in searches:
        source = entry["source"]
        if source in selected and entry["status"] == "completed" and entry["result_count"] > 0:
            for url in entry.get("evidence_urls", []):
                evidence.setdefault(url, set()).add(source)
                if doi := entry.get("evidence_dois", {}).get(url):
                    dois[source, url] = doi
    if selected == {"pubmed"} and not any("pubmed" in keys for keys in evidence.values()):
        raise WorkflowError(
            "literature_search_required",
            "PubMed was selected but no successful PubMed search is recorded",
            status=409,
        )
    if not references:
        raise WorkflowError(
            "literature_references_required",
            "enabled literature research must record at least one verifiable reference",
            status=409,
        )
    invalid = []
    unique: dict[str, ResearchReference] = {}
    for ref in references:
        matches = evidence.get(ref.url or "", set())
        if ref.source:
            matches = {
                s
                for s in matches
                if ref.source.strip().casefold()
                in {s.casefold(), labels.get(s, s).casefold(), s.replace("_", " ").casefold()}
            }
        if not matches:
            invalid.append(ref.id)
            continue
        source = sorted(matches)[0]
        ref.source = labels.get(source, source)
        recorded = dois.get((source, ref.url))
        if not recorded and re.match(r"^https?://(?:dx\.)?doi\.org/", ref.url, flags=re.I):
            recorded = ref.url
        doi = re.sub(
            r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)",
            "",
            (recorded or ref.doi or "").strip(),
            flags=re.I,
        )
        if doi:
            ref.doi = doi
        identity = (
            "doi:" + doi.casefold() if re.fullmatch(r"10\.\d{4,9}/\S+", doi) else "url:" + ref.url
        )
        if identity not in unique:
            unique[identity] = ref
        else:
            first = unique[identity]
            for field in ("authors", "year", "venue", "summary", "relevance"):
                if not getattr(first, field):
                    setattr(first, field, getattr(ref, field))
    if invalid:
        raise WorkflowError(
            "unverified_literature_references",
            "Use the exact URL and source returned by each selected source's successful search",
            status=409,
            details={"reference_ids": invalid},
        )
    return list(unique.values())
