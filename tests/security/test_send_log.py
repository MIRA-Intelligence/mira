"""Send log (security/send_log.py): one record per provider request, payloads for private sessions only."""

from __future__ import annotations

import csv
import io
import json
import stat
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from mira_engine.config.schema import Config, DataTermsConfig
from mira_engine.providers.data_terms import terms_for
from mira_engine.security import outbound, send_log
from mira_engine.security.outbound import TurnScope
from tests.test_ui_channel import ui_channel  # noqa: F401 - fixture

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")

PRIVATE = TurnScope(session_key="project:p1:ui:chat-a", channel="ui", chat_id="chat-a", sensitivity="sensitive")
NORMAL = TurnScope(session_key="ui:chat-b", channel="ui", chat_id="chat-b")
IMAGE = "data:image/png;base64," + "iVBORw0KGgo" * 40


@pytest.fixture(autouse=True)
def _scope():
    send_log.configure(None)
    token = outbound.current_turn.set(None)
    yield
    outbound.current_turn.reset(token)
    send_log.configure(None)


def _body(text: str = "患者 张三 的化验结果") -> dict:
    return {
        "model": "gpt-x",
        "api_key": "sk-secret",
        "extra_headers": {"Authorization": "Bearer secret"},
        "messages": [
            {"role": "system", "content": "You are Mira."},
            {"role": "user", "content": [{"type": "text", "text": text},
                                         {"type": "image_url", "image_url": {"url": IMAGE}}]},
        ],
        "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
        "temperature": 0.2,
    }


def _all() -> list[dict]:
    return list(send_log.records())


# ── what is recorded ─────────────────────────────────────────────────


def test_body_keeps_content_and_never_credentials() -> None:
    payload, stats = send_log.describe_body(_body())
    text = json.dumps(payload, ensure_ascii=False)
    assert "sk-secret" not in text and "Bearer" not in text
    assert "患者 张三" in text and payload["tools"] == ["read_file"]
    assert "iVBORw0KGgo" not in text and "[image, " in text
    assert stats == {"messages": 2, "characters": stats["characters"], "images": 1, "tools": 1}
    assert stats["characters"] > len("患者 张三 的化验结果")


def test_anthropic_image_source_is_summarised() -> None:
    body = {"messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD" * 100}}]}]}
    payload, stats = send_log.describe_body(body)
    assert stats["images"] == 1 and "QUJD" not in json.dumps(payload)


def test_private_session_keeps_the_payload_normal_only_size_and_hash() -> None:
    outbound.set_turn(PRIVATE)
    send_log.llm_request("openai", "gpt-x", "https://api.openai.com/v1", _body())
    outbound.set_turn(NORMAL)
    send_log.llm_request("openai", "gpt-x", "https://api.openai.com/v1", _body())
    private, normal = _all()
    assert private["payload"]["messages"][1]["content"][0]["text"] == "患者 张三 的化验结果"
    assert private["project"] == "p1" and private["chat_id"] == "chat-a"
    assert private["endpoint"] == "api.openai.com" and private["provider"] == "openai"
    assert "payload" not in normal and "张三" not in json.dumps(normal, ensure_ascii=False)
    assert normal["sha256"] == private["sha256"] and normal["messages"] == 2


def test_request_outside_a_turn_is_recorded_without_payload() -> None:
    send_log.llm_request("anthropic", "claude", None, _body())
    [record] = _all()
    assert record["session"] == "" and record["sensitivity"] == "normal" and "payload" not in record


def test_a_failing_log_never_stops_the_request(monkeypatch) -> None:
    monkeypatch.setattr(send_log, "describe_body", MagicMock(side_effect=RuntimeError("boom")))
    send_log.llm_request("openai", "gpt-x", None, _body())  # no exception
    assert _all() == []


# ── storage ──────────────────────────────────────────────────────────


@posix_only
def test_log_is_readable_by_the_user_only() -> None:
    send_log.append({"kind": "llm", "chat_id": "x"})
    [path] = list(send_log.log_dir().glob("*.jsonl"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert path.parent.parent.name == "private"


def test_old_days_are_deleted_after_the_retention() -> None:
    directory = send_log.log_dir()
    directory.mkdir(parents=True)
    today = date.today()
    keep = directory / f"{(today - timedelta(days=6)).isoformat()}.jsonl"
    drop = directory / f"{(today - timedelta(days=7)).isoformat()}.jsonl"
    other = directory / "notes.jsonl"
    for path in (keep, drop, other):
        path.write_text("{}\n")
    send_log.configure(7)
    send_log.append({"kind": "llm"})
    assert keep.exists() and other.exists() and not drop.exists()


def test_session_page_find_and_export() -> None:
    outbound.set_turn(PRIVATE)
    for _ in range(3):
        send_log.llm_request("openai", "gpt-x", None, _body())
    outbound.set_turn(NORMAL)
    send_log.llm_request("openai", "gpt-x", None, _body())

    page = send_log.session_page("chat-a", limit=2)
    assert page["total"] == 3 and page["next_offset"] == 2
    assert all(r["has_payload"] and "payload" not in r for r in page["records"])
    newest = page["records"][0]
    assert newest["id"] == _all()[2]["id"]
    assert send_log.find("chat-a", newest["id"])["payload"]["model"] == "gpt-x"
    assert send_log.find("chat-b", newest["id"]) is None  # another conversation's record

    rows = list(csv.DictReader(io.StringIO(send_log.export_csv(send_log.records(project="p1")))))
    assert len(rows) == 3 and json.loads(rows[0]["payload"])["model"] == "gpt-x"
    lines = send_log.export_jsonl(send_log.records(chat_id="chat-b")).splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["chat_id"] == "chat-b"
    assert list(send_log.records(since=date.today() + timedelta(days=1))) == []


# ── one record per request a provider sends ──────────────────────────


async def test_openai_compat_records_each_request_including_the_fallback() -> None:
    from mira_engine.providers.openai_compat_provider import OpenAICompatProvider

    provider = OpenAICompatProvider(api_key="k", api_base="https://api.example.com/v1", default_model="m")
    provider.log_name = "custom"
    provider._client = MagicMock()
    provider._client.responses.create = AsyncMock(side_effect=RuntimeError("responses unsupported"))
    provider._client.chat.completions.create = AsyncMock(return_value=MagicMock())
    with patch.object(provider, "_should_use_responses_api", return_value=True), \
            patch.object(provider, "_should_fallback_from_responses_error", return_value=True), \
            patch.object(provider, "_parse", return_value=MagicMock()):
        await provider.chat([{"role": "user", "content": "hi"}])
    records = _all()
    assert len(records) == 2  # the Responses attempt and the Chat Completions fallback
    assert {r["provider"] for r in records} == {"custom"}
    assert {r["endpoint"] for r in records} == {"api.example.com"}


async def test_litellm_stream_falling_back_to_blocking_records_two_requests() -> None:
    from mira_engine.providers import litellm_provider
    from mira_engine.providers.litellm_provider import LiteLLMProvider

    provider = LiteLLMProvider(api_key="sk-secret", default_model="anthropic/claude", provider_name="anthropic")
    calls = AsyncMock(side_effect=[RuntimeError("no stream"), MagicMock()])
    with patch.object(litellm_provider, "acompletion", calls), \
            patch.object(provider, "_parse_response", return_value=MagicMock()):
        await provider.chat_stream([{"role": "user", "content": "hi"}])
    records = _all()
    assert calls.await_count == 2 and len(records) == 2
    assert "sk-secret" not in json.dumps(records)


async def test_azure_records_one_request() -> None:
    from mira_engine.providers.azure_openai_provider import AzureOpenAIProvider

    provider = AzureOpenAIProvider(api_key="k", api_base="https://x.openai.azure.com", default_model="dep")
    provider._client = MagicMock()
    provider._client.responses.create = AsyncMock(side_effect=RuntimeError("down"))
    await provider.chat([{"role": "user", "content": "hi"}])
    [record] = _all()
    assert record["endpoint"] == "x.openai.azure.com" and record["model"] == "dep"


def test_nvidia_records_each_rate_limited_attempt(monkeypatch) -> None:
    import urllib.error

    from mira_engine.providers import nvidia_provider
    from mira_engine.providers.nvidia_provider import NvidiaProvider

    provider = NvidiaProvider(api_key="k", api_base="https://inference.example.com/v1", default_model="m")
    limited = urllib.error.HTTPError("u", 429, "slow down", {}, io.BytesIO(b"{}"))
    ok = MagicMock()
    ok.__enter__.return_value = SimpleNamespace(read=lambda: b"{}", getcode=lambda: 200,
                                                headers=SimpleNamespace(items=lambda: []))
    monkeypatch.setattr(nvidia_provider.urllib.request, "urlopen", MagicMock(side_effect=[limited, ok]))
    monkeypatch.setattr(nvidia_provider, "_is_retryable_rate_limit", lambda *_: True)
    monkeypatch.setattr(nvidia_provider, "_retry_delay_seconds", lambda *_: 0)
    assert provider._post_json("https://inference.example.com/v1/chat/completions", {"model": "m"})[0] == 200
    assert len(_all()) == 2


async def test_codex_records_the_request_it_posts(monkeypatch) -> None:
    from mira_engine.providers import openai_codex_provider

    real_client = httpx.AsyncClient

    def client(**kwargs):
        kwargs.pop("proxy", None)
        kwargs.pop("verify", None)
        return real_client(transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="no")), **kwargs)

    monkeypatch.setattr(openai_codex_provider.httpx, "AsyncClient", client)
    outbound.set_turn(PRIVATE)
    with pytest.raises(Exception):
        await openai_codex_provider._request_codex_once(
            "https://chatgpt.com/backend-api/codex/responses", {"chatgpt-account-id": "a"},
            {"model": "gpt-5", "instructions": "be brief", "input": [{"role": "user", "content": "病历"}]},
            verify=True)
    [record] = _all()
    assert record["provider"] == "openai_codex" and record["payload"]["input"][0]["content"] == "病历"


def test_factory_names_the_provider_for_the_log() -> None:
    from mira_engine.providers.factory import make_provider

    config = Config.model_validate({
        "agents": {"defaults": {"model": "deepseek-chat", "provider": "deepseek"}},
        "providers": {"deepseek": {"apiKey": "k"}},
    })
    assert make_provider(config).log_name == "deepseek"


# ── data terms ───────────────────────────────────────────────────────


def _config(provider: str, model: str, **settings) -> Config:
    return Config.model_validate({
        "agents": {"defaults": {"model": model, "provider": provider}},
        "providers": {provider: {"apiKey": "k", **settings}},
    })


def test_known_provider_has_builtin_terms() -> None:
    terms = terms_for(_config("anthropic", "claude-sonnet"), "anthropic", "claude-sonnet")
    assert (terms.training, terms.retention_days, terms.origin) == ("no", 30, "builtin")
    assert terms.source.startswith("https://")
    assert terms.note and terms.note_zh and terms.verified_at


def test_every_builtin_cloud_provider_has_verified_terms() -> None:
    from mira_engine.providers.registry import PROVIDERS

    for spec in PROVIDERS:
        if spec.is_local or spec.name == "custom":
            continue
        cfg = _config(spec.name, "test-model")
        terms = terms_for(cfg, spec.name, "test-model")
        assert terms.origin == "builtin", f"provider {spec.name} missing built-in data terms"
        assert terms.training in {"no", "yes", "depends"}, f"provider {spec.name} has unexpected training={terms.training}"
        assert terms.source.startswith("https://"), f"provider {spec.name} missing https source URL"
        assert terms.note and terms.note_zh, f"provider {spec.name} missing EN/ZH note"
        assert terms.verified_at, f"provider {spec.name} missing verified_at"


def test_custom_endpoint_infers_known_provider_by_host_and_unknown_stays_unknown() -> None:
    ds_custom = _config("custom", "deepseek-chat", apiBase="https://api.deepseek.com/v1")
    ds_terms = terms_for(ds_custom, "custom", "deepseek-chat")
    assert (ds_terms.provider, ds_terms.training, ds_terms.origin) == ("deepseek", "yes", "builtin")

    paratera_custom = _config("custom", "GLM-5.4", apiBase="https://llmapi.paratera.com/v1")
    pt_terms = terms_for(paratera_custom, "custom", "GLM-5.4")
    assert (pt_terms.provider, pt_terms.training, pt_terms.origin) == ("paratera", "depends", "builtin")

    unknown_custom = _config("custom", "my-model", apiBase="https://private-proxy.example.org/v1")
    unknown_terms = terms_for(unknown_custom, "custom", "my-model")
    assert (unknown_terms.training, unknown_terms.origin) == ("unknown", "unknown")


def test_provider_specific_distinctions() -> None:
    assert terms_for(_config("dashscope", "qwen-max"), "dashscope", "qwen-max").training == "no"
    assert terms_for(_config("dashscope_token_plan", "qwen-max"), "dashscope_token_plan", "qwen-max").training == "depends"
    assert terms_for(_config("volcengine", "doubao"), "volcengine", "doubao").retention_days == 0
    assert terms_for(_config("siliconflow", "deepseek-v3"), "siliconflow", "deepseek-v3").retention_days == 0
    assert terms_for(_config("mira_ai", "GLM-5.4"), "mira_ai", "GLM-5.4").training == "depends"


def test_local_server_is_local() -> None:
    config = _config("openai", "gpt-x", apiBase="http://192.168.1.20:8000/v1")
    assert terms_for(config, "openai", "gpt-x").training == "local"
    assert terms_for(_config("ollama", "llama3"), "ollama", "llama3").training == "local"


def test_config_overrides_the_builtin_terms() -> None:
    config = _config("openai", "gpt-x", dataTerms={"training": "no", "retentionDays": 0, "note": "ZDR agreement"})
    terms = terms_for(config, "openai", "gpt-x")
    assert (terms.retention_days, terms.note, terms.origin) == (0, "ZDR agreement", "config")
    assert isinstance(config.providers.openai.data_terms, DataTermsConfig)


def test_runtime_payload_carries_the_badge(tmp_path: Path) -> None:
    from mira_engine.config.ui_runtime import build_ui_runtime_payload

    payload = build_ui_runtime_payload(_config("anthropic", "claude-sonnet"), projects_root=tmp_path,
                                       config_path=tmp_path / "config.json", persisted=True)
    assert payload["runtime"]["data_terms"]["provider"] == "anthropic"
    assert payload["runtime"]["data_terms"]["training"] == "no"


# ── no agent sees the log ────────────────────────────────────────────


async def test_agent_file_tools_cannot_open_private_records(tmp_path: Path) -> None:
    from mira_engine.agent.tools.filesystem import ListDirTool, ReadFileTool
    from mira_engine.agent.tools.search import GlobTool, GrepTool
    from mira_engine.config.paths import get_home_dir

    outbound.set_turn(PRIVATE)
    send_log.llm_request("openai", "gpt-x", None, _body("secret-marker-42"))
    outbound.current_turn.set(None)
    home = get_home_dir()
    [log_file] = list(send_log.log_dir().glob("*.jsonl"))
    (home / "notes.txt").write_text("secret-marker-42 is fine here")

    read = await ReadFileTool(workspace=home).execute(path=str(log_file))
    assert "private records" in read and "secret-marker-42" not in read
    grep = await GrepTool(workspace=home).execute(pattern="secret-marker-42", path=str(home),
                                                  output_mode="files_with_matches")
    assert "notes.txt" in grep and "send-log" not in grep
    listing = await ListDirTool(workspace=home).execute(path=str(home), recursive=True)
    assert "notes.txt" in listing and "send-log" not in listing
    found = await GlobTool(workspace=home).execute(pattern="**/*.jsonl", path=str(home))
    assert "send-log" not in found


def test_no_sandbox_mounts_private_records() -> None:
    from mira_engine.agent.tools.sandbox import SandboxSpec, private_dirs
    from mira_engine.config.paths import get_home_dir

    private = (get_home_dir() / "private").resolve()
    assert private in private_dirs()
    with pytest.raises(ValueError, match="private"):
        SandboxSpec.build("/tmp", read_only_paths=[str(private / "send-log")])


# ── UI endpoints ─────────────────────────────────────────────────────


async def test_ui_endpoints_page_fetch_and_export(ui_channel) -> None:  # noqa: F811 - fixture
    outbound.set_turn(PRIVATE)
    send_log.llm_request("openai", "gpt-x", None, _body())
    outbound.set_turn(NORMAL)
    send_log.llm_request("openai", "gpt-x", None, _body())

    request = SimpleNamespace(match_info={"session_id": "chat-a"}, query={})
    page = json.loads((await ui_channel._handle_send_log(request)).text)
    [record] = page["records"]
    assert record["has_payload"] and "payload" not in record
    request.query["limit"] = "0"
    assert (await ui_channel._handle_send_log(request)).status == 400

    request = SimpleNamespace(match_info={"session_id": "chat-a", "record_id": record["id"]})
    full = json.loads((await ui_channel._handle_send_log_record(request)).text)
    assert full["payload"]["messages"][1]["content"][0]["text"] == "患者 张三 的化验结果"
    request.match_info["session_id"] = "chat-b"
    assert (await ui_channel._handle_send_log_record(request)).status == 404

    export = await ui_channel._handle_send_log_export(SimpleNamespace(query={"format": "csv", "session": "chat-b"}))
    assert export.content_type == "text/csv" and "attachment" in export.headers["Content-Disposition"]
    assert len(list(csv.DictReader(io.StringIO(export.text)))) == 1
    export = await ui_channel._handle_send_log_export(SimpleNamespace(query={"project": "p1"}))
    assert [json.loads(line)["chat_id"] for line in export.text.splitlines()] == ["chat-a"]
    bad = await ui_channel._handle_send_log_export(SimpleNamespace(query={"from": "yesterday"}))
    assert bad.status == 400
