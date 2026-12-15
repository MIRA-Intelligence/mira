"""Tests for Mira LAN Mesh wire protocol framing and validation."""

from __future__ import annotations

import json

import pytest

from mira_engine.mesh.protocol import (
    FRAME_HELLO,
    FRAME_TOOL_REQUEST,
    MESH_PROTOCOL_VERSION,
    MeshProtocolError,
    PeerCapabilities,
    PeerInfo,
    decode_frame,
    encode_frame,
    make_frame,
    sanitize_node_id,
    truncate_tool_result,
    validate_node_id,
)


def test_make_encode_decode_roundtrip() -> None:
    frame = make_frame(FRAME_TOOL_REQUEST, from_node="a", to_node="b", tool="exec", params={"command": "echo hi"})
    raw = encode_frame(frame)
    parsed = decode_frame(raw)
    assert parsed["type"] == FRAME_TOOL_REQUEST
    assert parsed["protocol"] == MESH_PROTOCOL_VERSION
    assert parsed["tool"] == "exec"
    assert parsed["params"] == {"command": "echo hi"}


def test_decode_rejects_malformed_and_invalid_frames() -> None:
    with pytest.raises(MeshProtocolError) as exc:
        decode_frame("not-json{")
    assert exc.value.code == "invalid_frame"

    with pytest.raises(MeshProtocolError) as exc:
        decode_frame(json.dumps(["array-not-object"]))
    assert exc.value.code == "invalid_frame"

    with pytest.raises(MeshProtocolError) as exc:
        decode_frame(json.dumps({"type": "unknown_op", "protocol": 1, "id": "1"}))
    assert exc.value.code == "invalid_frame"

    with pytest.raises(MeshProtocolError) as exc:
        decode_frame(json.dumps({"type": FRAME_HELLO, "protocol": 99, "id": "1"}))
    assert exc.value.code == "protocol_mismatch"

    with pytest.raises(MeshProtocolError) as exc:
        decode_frame(json.dumps({"type": FRAME_HELLO, "protocol": 1, "id": ""}))
    assert exc.value.code == "invalid_frame"


def test_frame_size_limit_enforced() -> None:
    frame = make_frame(FRAME_HELLO, blob="x" * 1024)
    with pytest.raises(MeshProtocolError) as exc:
        encode_frame(frame, max_bytes=256)
    assert exc.value.code == "frame_too_large"

    raw = encode_frame(frame, max_bytes=4096)
    with pytest.raises(MeshProtocolError) as exc:
        decode_frame(raw, max_bytes=256)
    assert exc.value.code == "frame_too_large"


def test_node_id_validation_and_sanitization() -> None:
    assert validate_node_id("hospital-gpu_01.lan") == "hospital-gpu_01.lan"
    with pytest.raises(ValueError):
        validate_node_id("")
    with pytest.raises(ValueError):
        validate_node_id("-starts-with-dash")
    with pytest.raises(ValueError):
        validate_node_id("bad/slash")
    assert sanitize_node_id("Hospital GPU #1!") == "hospital-gpu-1"
    assert sanitize_node_id("!!!", fallback="node-x") == "node-x"


def test_peer_info_roundtrip() -> None:
    caps = PeerCapabilities(
        tools=("exec", "read_file"),
        accept_inbound=True,
        platform="Linux x86_64",
        hostname="srv-01",
        workspace="/data/work",
        sandbox="bwrap",
        restrict_to_workspace=True,
        mira_version="0.5.0",
        tags=("gpu", "hospital"),
    )
    info = PeerInfo(node_id="srv-01", display_name="Hospital Server", capabilities=caps)
    rebuilt = PeerInfo.from_dict(info.to_dict())
    assert rebuilt == info


def test_truncate_tool_result_preserves_multimodal_blocks() -> None:
    blocks = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]
    assert truncate_tool_result(blocks, max_chars=10) == blocks

    long_text = "A" * 500
    truncated = truncate_tool_result(long_text, max_chars=100)
    assert "truncated by mesh node" in truncated
    assert len(truncated) < len(long_text)
