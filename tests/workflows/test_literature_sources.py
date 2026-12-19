import json
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from mira_engine.agent.tools import mcp
from mira_engine.agent.tools.registry import ToolRegistry
from mira_engine.agent.tools.web import WebSearchTool
from mira_engine.config.schema import MCPServerConfig
from mira_engine.modules.literature_search import LiteratureSearchTool
from mira_engine.modules.tools import PubMedSearchTool
from mira_engine.workflows import JsonWorkflowRepository, WorkflowError, WorkflowService
from mira_engine.workflows.literature import catalog, change_source


@pytest.fixture(autouse=True)
def isolate_home(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_HOME", str(tmp_path / "home"))


def setup_run(tmp_path, sources, enabled=True, registry=None):
    project = tmp_path / "PRJ-lit"
    (project / ".mira").mkdir(parents=True)
    (project / ".mira" / "project.json").write_text('{"schema_version":1,"id":"PRJ-lit"}')
    service = WorkflowService(JsonWorkflowRepository(project, project.name))
    run = service.create_run(
        command_id="go",
        module_type="initiation",
        enqueue=True,
        module_data={"literature_review": {"enabled": enabled, "sources": sources}},
    )
    service.claim_run(run.run_id, lease_owner="test")
    tools = registry if registry is not None else ToolRegistry()
    for tool in (PubMedSearchTool(), LiteratureSearchTool(tools)):
        tools.register(tool)
        tool.set_project_context(project.name, str(project))
        tool.set_workflow_run_context(run.run_id)
    return service, run.run_id, tools


def submit(service, run_id, refs):
    service.command_run(
        run_id,
        command_id="save",
        command_type="record_research_result",
        expected_revision=service.repository.load_run(run_id).revision,
        payload={"research_result": {"references": refs}},
    )
    return service.repository.load_run(run_id).module_data["research_result"]


@pytest.mark.parametrize(
    "domain",
    [
        "localhost",
        "127.0.0.1",
        "site.org/path",
        "site.org?q=1",
        "a.io OR site:b.io",
        "https://user@site.org",
        "file:///a",
        "x.org:8080",
    ],
)
def test_reject_invalid_domains(domain):
    with pytest.raises(ValueError):
        change_source({"kind": "web", "label": "Journal", "domain": domain})


async def test_mixed_web_and_pubmed_evidence_and_doi(tmp_path, monkeypatch):
    key = change_source({"kind": "web", "label": "Journal", "domain": "https://Example.org/"})[
        "changed"
    ]
    service, rid, tools = setup_run(tmp_path, ["pubmed", "arxiv", key])
    pub_url = "https://pubmed.ncbi.nlm.nih.gov/42/"
    arxiv_url = "https://arxiv.org/abs/2301.12345"
    journal = "https://papers.example.org/article"
    web = WebSearchTool()
    tools.register(web)

    async def search(query, count):
        assert query in {"site:arxiv.org MRI", "site:example.org MRI"}
        return web._format_results(
            query,
            [
                ("Preprint", arxiv_url, "Evidence"),
                ("Paper", journal, ""),
                ("Spoof", "https://badexample.org/article", ""),
            ],
        )

    monkeypatch.setattr(web, "execute", search)
    for source, url in (("arxiv", arxiv_url), (key, journal)):
        data = json.loads(
            await tools.execute("literature_search", {"source": source, "query": "MRI"})
        )
        assert [a["url"] for a in data["articles"]] == [url]
    pub = tools.get("pubmed_search")
    assert pub._run_search_count() == 0
    pub._record_search(
        query="MRI", status="completed", articles=[{"url": pub_url, "doi": "10.1000/ABC"}]
    )
    refs = [
        {"title": "Article", "id": "1", "source": "PubMed", "url": pub_url},
        {"title": "Preprint", "id": "2", "source": "arXiv", "url": arxiv_url},
        {
            "title": "Article",
            "id": "3",
            "source": key,
            "url": journal,
            "authors": "Zhang",
            "doi": "https://doi.org/10.1000/abc",
        },
    ]
    for bad in ({"source": "PubMed"}, {"url": "https://fake.org/"}, {"source": "crossref"}):
        with pytest.raises(WorkflowError, match="exact URL"):
            submit(service, rid, [*refs[:2], {**refs[2], **bad}])
    result = submit(service, rid, refs)
    assert [r["source"] for r in result["references"]] == ["PubMed", "arXiv"]
    assert result["references"][0]["authors"] == "Zhang"
    assert {s["source"] for s in result["searches"]} == {key, "arxiv", "pubmed"}
    change_source({}, key, delete=True)
    assert not catalog()["sources"]
    assert (
        service.repository.load_run(rid).module_data["literature_review"]["custom"][key]["label"]
        == "Journal"
    )


@pytest.mark.parametrize("kind", ["wos", "scopus"])
@pytest.mark.parametrize("pubmed_success", [True, False])
async def test_database_request_and_audit(tmp_path, monkeypatch, kind, pubmed_success):
    api_key = "secret-for-testing"
    name = "Web of Science" if kind == "wos" else "Scopus"
    key = change_source({"kind": kind, "label": name, "api_key": api_key})["changed"]
    service, rid, tools = setup_run(tmp_path, ["pubmed", key])
    pub_url = "https://pubmed.ncbi.nlm.nih.gov/567/"
    tools.get("pubmed_search")._record_search(
        query="test",
        status="completed" if pubmed_success else "failed",
        articles=[{"url": pub_url}] if pubmed_success else [],
    )
    url = "https://www.webofscience.com/wos/woscc/full-record/WOS:001"
    query = "TS=(MRI)" if kind == "wos" else "TITLE-ABS-KEY(MRI)"

    def handle(req):
        if kind == "wos":
            assert req.url.host == "api.clarivate.com" and req.headers["X-ApiKey"] == api_key
            assert req.url.params["q"] == query
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "title": "Paper",
                            "links": {"record": url},
                            "identifiers": {"doi": "10.1000/test"},
                        }
                    ]
                },
            )
        assert req.url.host == "api.elsevier.com" and req.headers["X-ELS-APIKey"] == api_key
        assert req.url.params["query"] == query
        return httpx.Response(
            200,
            json={
                "search-results": {"entry": [{"dc:title": "Paper", "prism:doi": "10.1000/test"}]}
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    params = {"source": key, "query": query}
    result = json.loads(await tools.execute("literature_search", params))
    link = result["articles"][0]["url"]
    assert link == (url if kind == "wos" else "https://doi.org/10.1000/test")
    refs = [{"id": "r", "title": "Paper", "url": link, "source": key}]
    if pubmed_success:
        refs.append({"id": "p", "title": "Other paper", "url": pub_url, "source": "pubmed"})
    saved = submit(service, rid, refs)
    assert len(saved["references"]) == len(refs)
    assert saved["references"][0]["source"] == name
    assert saved["references"][0]["doi"] == "10.1000/test"
    assert api_key not in str((result, catalog(), service.repository.load_run(rid)))


async def test_no_silent_fallback_or_credential_leak(tmp_path, monkeypatch):
    key = change_source({"kind": "wos", "label": "WoS", "api_key": "test-secret"})["changed"]
    service, rid, tools = setup_run(tmp_path, [key])
    client = httpx.AsyncClient

    def deny(req):
        return httpx.Response(403, text="echo test-secret")

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(deny), **kw)
    )
    result = await tools.execute("literature_search", {"source": key, "query": "MRI"})
    assert "403" in result
    run = service.repository.load_run(rid)
    assert run.module_data["research_searches"][0]["status"] == "failed"
    assert "test-secret" not in str((result, run))
    assert "not selected" in await tools.execute("pubmed_search", {"query": "x"})
    assert "not selected" in await tools.execute(
        "literature_search", {"source": "arxiv", "query": "x"}
    )
    with pytest.raises(WorkflowError, match="exact URL"):
        submit(service, rid, [{"id": "1", "title": "Paper", "url": "https://fake.org/"}])


async def test_mcp_uses_registered_tool_and_respects_registry_guard(tmp_path, monkeypatch):
    from mcp import types

    definition = types.Tool(
        name="lookup", inputSchema={"type": "object", "properties": {"q": {"type": "string"}}}
    )
    session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[definition])),
        call_tool=AsyncMock(
            return_value=types.CallToolResult(
                content=[types.TextContent(type="text", text="MRI paper DOI: 10.1000/test")]
            )
        ),
    )
    monkeypatch.setattr(mcp, "connect_mcp_session", AsyncMock(return_value=session))
    monkeypatch.setattr(mcp, "_mcp_status", {})
    tools = ToolRegistry()
    async with AsyncExitStack() as stack:
        await mcp.connect_mcp_servers(
            {"library": MCPServerConfig(command="mock", permission="auto")}, tools, stack
        )
        (choice,) = catalog()["tools"]
        key = change_source({"kind": "mcp", "tool": choice["tool"], "label": "Local index"})[
            "changed"
        ]
        service, rid, _ = setup_run(tmp_path, [key], registry=tools)
        with tools.restrict_to({"literature_search"}):
            assert "Error" in await tools.execute(
                "literature_search", {"source": key, "query": "MRI"}
            )
        session.call_tool.assert_not_called()
        result = json.loads(
            await tools.execute("literature_search", {"source": key, "query": "MRI"})
        )
        session.call_tool.assert_awaited_once_with("lookup", arguments={"q": "MRI"})
        assert result["articles"] == [{"url": "https://doi.org/10.1000/test"}]
        assert [
            e["status"] for e in service.repository.load_run(rid).module_data["research_searches"]
        ] == ["failed", "completed"]

        session.call_tool.return_value = types.CallToolResult(
            isError=True,
            content=[
                types.TextContent(
                    type="text", text="See https://example.org/help for troubleshooting."
                )
            ],
        )
        assert "Error" in await tools.execute("literature_search", {"source": key, "query": "MRI"})
        last = service.repository.load_run(rid).module_data["research_searches"][-1]
        assert last["status"] == "failed" and not last["evidence_urls"]
        session.call_tool.return_value = types.CallToolResult(
            content=[types.TextContent(type="text", text="[Paper](https://example.org/MRI(2))")]
        )
        result = json.loads(
            await tools.execute("literature_search", {"source": key, "query": "MRI"})
        )
        assert result["articles"] == [{"url": "https://example.org/MRI(2)"}]


async def test_outbound_denial_and_changed_source_never_send(tmp_path, monkeypatch):
    from mira_engine.security import outbound

    key = change_source({"kind": "web", "domain": "example.org", "label": "Journal"})["changed"]
    service, rid, tools = setup_run(tmp_path, [key])
    web = WebSearchTool()
    tools.register(web)
    search = AsyncMock()
    monkeypatch.setattr(web, "execute", search)
    check = AsyncMock(return_value=SimpleNamespace(action="deny", reason="private"))
    monkeypatch.setattr(outbound, "request", check)
    params = {"source": key, "query": "MRI"}
    assert "Nothing was sent" in await tools.execute("literature_search", params)
    assert (
        service.repository.load_run(rid).module_data["research_searches"][0]["status"]
        == "unavailable"
    )
    change_source({"kind": "web", "domain": "other.org", "label": "Journal"}, key)
    assert "removed or changed" in await tools.execute("literature_search", params)
    search.assert_not_called()
    check.assert_awaited_once()


async def test_disabled_sources_cannot_be_called(tmp_path):
    _, _, tools = setup_run(tmp_path, ["pubmed", "arxiv"], enabled=False)
    assert "not selected" in await tools.execute("pubmed_search", {"query": "MRI"})
    assert "not selected" in await tools.execute(
        "literature_search", {"source": "arxiv", "query": "MRI"}
    )
