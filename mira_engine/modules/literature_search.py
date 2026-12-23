"""Source-scoped literature search with per-run provenance."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from mira_engine.agent.tools.mcp import MCPToolError, MCPToolWrapper
from mira_engine.agent.tools.registry import BlockedToolResult, ToolRegistry
from mira_engine.agent.tools.web import WebSearchResults
from mira_engine.security.outbound import OutboundRequest, url_host
from mira_engine.workflows import JsonWorkflowRepository
from mira_engine.workflows.literature import APIS, resolve_source

from .tools import AuditedSearchTool


class _SearchDenied(Exception):
    """Propagate policy decisions without treating them as search results."""


def _trim_link(value: str) -> str:
    value = value.rstrip(".,;")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1]
    return value


def _link(value: Any, domain: str | None = None) -> bool:
    if not isinstance(value, str) or len(value) > 4000 or re.search(r"[\s\\]", value):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
    except ValueError:
        return False
    return bool(
        url.scheme in ("https", "http")
        and host
        and url.username is None
        and (not domain or host == domain or host.endswith("." + domain))
    )


def _api_rows(kind: str, data: dict) -> list[dict]:
    rows = []
    if kind == "wos":
        for hit in data["hits"]:
            doi = (hit.get("identifiers") or {}).get("doi")
            url = (hit.get("links") or {}).get("record")
            source = hit.get("source") or {}
            authors = (hit.get("names") or {}).get("authors") or []
            rows.append(
                {
                    "title": hit.get("title"),
                    "authors": ", ".join(a.get("displayName", "") for a in authors),
                    "year": source.get("publishYear"),
                    "venue": source.get("sourceTitle"),
                    "doi": doi,
                    "url": url,
                }
            )
    else:
        results = data["search-results"]
        if str(results.get("opensearch:totalResults")) == "0":
            return []
        for hit in results["entry"]:
            url = next(
                (link.get("@href") for link in hit.get("link", []) if link.get("@ref") == "scopus"),
                None,
            )
            rows.append(
                {
                    "title": hit.get("dc:title"),
                    "authors": hit.get("dc:creator"),
                    "year": (hit.get("prism:coverDate") or "")[:4],
                    "venue": hit.get("prism:publicationName"),
                    "doi": hit.get("prism:doi"),
                    "url": url,
                }
            )
    for row in rows:
        if not _link(row["url"]) and row["doi"]:
            row["url"] = "https://doi.org/" + row["doi"]
    return [row for row in rows if _link(row["url"])]


class LiteratureSearchTool(AuditedSearchTool):
    name = "literature_search"
    description = (
        "Search one selected literature source other than PubMed. Use its exact configuration key. "
        "Cite only returned URLs, using the returned source key."
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {"type": "string", "maxLength": 100},
            "query": {"type": "string", "minLength": 1, "maxLength": 4000},
            "count": {"type": "integer", "minimum": 1, "maximum": 10},
        },
        "required": ["source", "query"],
        "additionalProperties": False,
    }

    def __init__(self, registry: ToolRegistry, *, proxy: str | None = None):
        super().__init__(proxy=proxy)
        self.registry = registry

    def _source(self, key: str) -> dict | None:
        context = self._context.get()
        if not context or not context[2]:
            return None
        project_id, project_dir, run_id = context
        run = JsonWorkflowRepository(project_dir, project_id).load_run(run_id)
        review = run.module_data.get("literature_review") or {}
        if (
            run.module_type != "initiation"
            or run.status not in {"running", "completed"}
            or not review.get("enabled")
            or key not in review.get("sources", [])
        ):
            return None
        item = resolve_source(key)
        if item and key.startswith("custom_"):
            snapshot = review.get("custom", {}).get(key)
            if snapshot != {k: v for k, v in item.items() if k != "api_key"}:
                return None
        return item

    def outbound_request(self, params: dict[str, Any]) -> OutboundRequest | None:
        # Delegated web and MCP calls go through ToolRegistry.execute and its own policy.
        item = self._source(params["source"])
        if item and item["kind"] in APIS:
            return OutboundRequest(
                tool=self.name,
                kind="network",
                target=url_host(APIS[item["kind"]][1]),
                summary=params["query"],
            )
        return None

    async def _delegate(self, tool: str, params: dict) -> str:
        response = await self.registry.execute(tool, params)
        if isinstance(response, BlockedToolResult) or response.startswith(
            "Error: blocked by Mira's outbound gate"
        ):
            raise _SearchDenied(response)
        return response

    async def _search(self, item: dict, query: str, count: int) -> tuple[list[dict], str]:
        kind = item["kind"]
        if kind == "web":
            domain = item["domain"]
            response = await self._delegate(
                "web_search", {"query": f"site:{domain} {query}", "count": count}
            )
            if response.startswith("No results"):
                return [], ""
            if not isinstance(response, WebSearchResults):
                raise ValueError("web search unavailable")
            return [
                {"title": title, "url": url, "summary": snippet}
                for title, url, snippet in response.rows
                if _link(url, domain)
            ][:count], ""
        if kind == "mcp":
            tool = self.registry.get(item["tool"])
            if (
                not isinstance(tool, MCPToolWrapper)
                or tool.server_name != item["server"]
                or tool.original_name != item["original"]
                or tool.literature_field != item["field"]
            ):
                raise ValueError("MCP tool unavailable")
            response = await self._delegate(tool.name, {item["field"]: query})
            if isinstance(response, MCPToolError) or response.startswith(
                ("Error", "(MCP tool", '{"workflow_')
            ):
                raise ValueError("MCP call unavailable")
            text = response[:32000]
            urls = [_trim_link(u) for u in re.findall(r"""https?://[^\s<>"'\]{}]+""", text)]
            urls += [
                "https://doi.org/" + _trim_link(doi)
                for doi in re.findall(r"(?i)(?<!/)\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", text)
            ]
            return [{"url": url} for url in dict.fromkeys(urls) if _link(url)][:count], text

        if kind == "wos":
            params = {"db": "WOS", "q": query, "limit": count}
            header = "X-ApiKey"
        else:
            params = {"query": query, "count": count}
            header = "X-ELS-APIKey"
        # Never follow redirects with a database credential.
        async with httpx.AsyncClient(
            proxy=self.proxy, timeout=30, follow_redirects=False
        ) as client:
            response = await client.get(
                APIS[kind][1],
                params=params,
                headers={header: item["api_key"], "Accept": "application/json"},
            )
            response.raise_for_status()
            return _api_rows(kind, response.json())[:count], ""

    async def execute(self, *, source: str, query: str, count: int = 10) -> str:
        item = self._source(source)
        if not item:
            return "Error: source not selected, removed or changed. Check the run's literature configuration."
        if not query.strip() or len(query) > 4000:
            return "Error: invalid query"
        if self._run_search_count(source) >= self._MAX_SEARCHES_PER_RUN:
            return (
                "Error: search budget reached for this source. Use the evidence already returned."
            )
        try:
            articles, text = await self._search(item, query.strip(), min(max(count, 1), 10))
        except _SearchDenied as exc:
            self._record_search(
                source=source,
                query=query,
                status="unavailable",
                articles=[],
                detail="Blocked by policy",
            )
            return str(exc)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            detail = (
                f"HTTP {exc.response.status_code}"
                if isinstance(exc, httpx.HTTPStatusError)
                else "Search unavailable"
            )
            self._record_search(
                source=source, query=query, status="failed", articles=[], detail=detail
            )
            return f"Error: {item['label']} — {detail}. Check access and source configuration."
        self._record_search(source=source, query=query, status="completed", articles=articles)
        return json.dumps(
            {
                "source": source,
                "label": item["label"],
                "articles": articles,
                "returned": len(articles),
                "mcp_text": text,
            },
            ensure_ascii=False,
        )
