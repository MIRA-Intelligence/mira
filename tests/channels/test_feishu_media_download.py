from __future__ import annotations

from pathlib import Path

import pytest

from mira_engine.bus.queue import MessageBus
from mira_engine.channels import feishu as feishu_module
from mira_engine.channels.feishu import FeishuChannel, FeishuConfig


def _make_channel() -> FeishuChannel:
    return FeishuChannel(
        FeishuConfig(app_id="app", app_secret="secret", allow_from=["*"]),
        MessageBus(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("msg_type", "remote_name"),
    [
        ("file", "../../escaped.pdf"),
        ("file", "/etc/passwd"),
        ("file", r"..\..\win_escape.pdf"),
        ("file", "bad\x00name.pdf"),
        ("file", ".."),
        ("image", "../evil.png"),
        ("audio", "../../voice"),
    ],
)
async def test_feishu_download_and_save_media_blocks_path_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, msg_type: str, remote_name: str
) -> None:
    channel = _make_channel()
    media_root = tmp_path / "media"
    monkeypatch.setattr(
        feishu_module,
        "get_media_dir",
        lambda channel_name=None: (media_root / channel_name if channel_name else media_root),
    )
    payload = b"feishu-media-bytes"
    if msg_type == "image":
        monkeypatch.setattr(channel, "_download_image_sync", lambda _mid, _key: (payload, remote_name))
        content_json = {"image_key": "img_1234567890abcdef"}
    else:
        monkeypatch.setattr(channel, "_download_file_sync", lambda _mid, _key, _rt: (payload, remote_name))
        content_json = {"file_key": "file_1234567890abcdef"}

    saved, content_text = await channel._download_and_save_media(msg_type, content_json, message_id="msg-1")

    assert saved is not None
    saved_path = Path(saved).resolve()
    feishu_root = (media_root / "feishu").resolve()
    assert saved_path.is_relative_to(feishu_root)
    assert saved_path.parent == feishu_root
    assert saved_path.read_bytes() == payload
    assert content_text.startswith(f"[{msg_type}: ")
    if msg_type == "audio":
        assert saved_path.name.endswith(".opus")
    assert not (tmp_path / "escaped.pdf").exists()
    assert not (media_root / "escaped.pdf").exists()


@pytest.mark.asyncio
async def test_feishu_download_and_save_media_does_not_overwrite_duplicate_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = _make_channel()
    media_root = tmp_path / "media"
    monkeypatch.setattr(
        feishu_module,
        "get_media_dir",
        lambda channel_name=None: (media_root / channel_name if channel_name else media_root),
    )

    responses = iter([
        (b"first-audio", "clip.opus"),
        (b"second-audio", "clip.opus"),
    ])
    monkeypatch.setattr(channel, "_download_file_sync", lambda _mid, _key, _rt: next(responses))

    first, first_text = await channel._download_and_save_media("audio", {"file_key": "k1"}, message_id="m1")
    second, second_text = await channel._download_and_save_media("audio", {"file_key": "k2"}, message_id="m2")

    assert first is not None and second is not None
    assert first != second
    assert Path(first).read_bytes() == b"first-audio"
    assert Path(second).read_bytes() == b"second-audio"
    assert Path(second).name.endswith(".opus")
    assert first_text == "[audio: clip.opus]"
    assert second_text == "[audio: clip.opus]"
