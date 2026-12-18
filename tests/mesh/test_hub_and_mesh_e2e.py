"""End-to-end tests for symmetric multi-node LAN Mesh over real loopback WebSockets."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from mira_engine.config.schema import MeshConfig
from mira_engine.mesh.client import MeshCallError, MeshNodeClient
from mira_engine.mesh.executor import MeshToolExecutor
from mira_engine.mesh.hub import MeshHub

_PYTHON = "python" if sys.platform == "win32" else "python3"


async def _make_node(
    hub: MeshHub,
    *,
    node_id: str,
    display_name: str,
    workspace: Path,
    allow_inbound: bool = True,
    tags: list[str] | None = None,
) -> MeshNodeClient:
    workspace.mkdir(parents=True, exist_ok=True)
    executor = MeshToolExecutor(
        workspace=workspace,
        mesh_config=MeshConfig(
            allow_inbound_tools=allow_inbound,
            tags=tags or [],
        ),
        restrict_to_workspace=True,
    )
    client = MeshNodeClient(
        hub_url=hub.local_ws_url,
        node_id=node_id,
        display_name=display_name,
        token=hub.auth.static_token,
        executor=executor,
    )
    await client.start()
    assert await client.wait_connected(timeout_s=5.0) is True
    return client


@pytest.mark.asyncio
async def test_symmetric_three_node_mesh_tools_and_transfer(tmp_path: Path) -> None:
    hub = MeshHub(host="127.0.0.1", port=0, home=tmp_path / "hub")
    await hub.start()
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_c = tmp_path / "ws-c"
    node_a = node_b = node_c = None
    try:
        node_a = await _make_node(
            hub, node_id="laptop-a", display_name="Laptop A", workspace=ws_a, allow_inbound=True
        )
        node_b = await _make_node(
            hub,
            node_id="hospital-b",
            display_name="Hospital Server B",
            workspace=ws_b,
            allow_inbound=True,
            tags=["gpu", "offline"],
        )
        node_c = await _make_node(
            hub, node_id="lab-c", display_name="Lab C", workspace=ws_c, allow_inbound=True
        )

        # Wait briefly for presence broadcasts to converge.
        for _ in range(40):
            if len(node_a.list_peers()) == 3 and len(node_b.list_peers()) == 3:
                break
            await asyncio.sleep(0.05)
        assert {p.node_id for p in node_a.list_peers()} == {"laptop-a", "hospital-b", "lab-c"}

        # 1. A writes, edits, reads, searches, lists, and executes on offline B (zero LLM on B).
        write_res = await node_a.call_tool(
            node_id="hospital-b",
            tool="write_file",
            params={"path": "analysis.py", "content": "print('cohort=42')\n"},
        )
        assert "Successfully" in write_res or "analysis.py" in write_res

        edit_res = await node_a.call_tool(
            node_id="Hospital Server B",  # display_name alias resolution
            tool="edit_file",
            params={"path": "analysis.py", "old_text": "cohort=42", "new_text": "cohort=99"},
        )
        assert "Successfully" in edit_res or "Edited" in edit_res

        read_res = await node_a.call_tool(
            node_id="hospital-b",
            tool="read_file",
            params={"path": "analysis.py"},
        )
        assert "cohort=99" in read_res

        grep_res = await node_a.call_tool(
            node_id="hospital-b",
            tool="grep",
            params={"pattern": "cohort=99", "path": "."},
        )
        assert "analysis.py" in grep_res

        glob_res = await node_a.call_tool(
            node_id="hospital-b",
            tool="glob",
            params={"pattern": "*.py"},
        )
        assert "analysis.py" in glob_res

        list_res = await node_a.call_tool(
            node_id="hospital-b",
            tool="list_dir",
            params={"path": "."},
        )
        assert "analysis.py" in list_res

        exec_res = await node_a.call_tool(
            node_id="hospital-b",
            tool="exec",
            params={"command": f"{_PYTHON} analysis.py"},
        )
        assert "cohort=99" in exec_res

        # 2. Symmetric call: B can equally call tools on A and C!
        b_to_a = await node_b.call_tool(
            node_id="laptop-a",
            tool="write_file",
            params={"path": "from_b.txt", "content": "hello from B"},
        )
        assert "from_b.txt" in b_to_a or "Successfully" in b_to_a
        assert (ws_a / "from_b.txt").read_text(encoding="utf-8") == "hello from B"

        # Use a script so the command does not depend on shell-specific -c quoting.
        (ws_c / "compute.py").write_text("print(6 * 7)\n", encoding="utf-8")
        a_to_c = await node_a.call_tool(
            node_id="lab-c",
            tool="exec",
            params={"command": f"{_PYTHON} compute.py"},
        )
        assert "42" in a_to_c

        # 3. Binary file push and pull between A and B.
        binary_blob = bytes(range(256)) * 16
        push_meta = await node_a.push_file(
            node_id="hospital-b",
            remote_path="artifacts/input.bin",
            data=binary_blob,
        )
        assert push_meta["bytes"] == len(binary_blob)
        assert (ws_b / "artifacts" / "input.bin").read_bytes() == binary_blob

        pulled_bytes, pull_meta = await node_a.pull_file(
            node_id="hospital-b",
            remote_path="artifacts/input.bin",
        )
        assert pulled_bytes == binary_blob
        assert pull_meta["bytes"] == len(binary_blob)

        # 4. Presence broadcast on disconnect + offline fast-fail.
        await node_c.stop()
        node_c = None
        for _ in range(40):
            if "lab-c" not in {p.node_id for p in node_a.list_peers()}:
                break
            await asyncio.sleep(0.05)
        assert "lab-c" not in {p.node_id for p in node_a.list_peers()}

        with pytest.raises(MeshCallError) as exc:
            await node_a.call_tool(node_id="lab-c", tool="list_dir", params={"path": "."})
        assert exc.value.code == "peer_offline"
    finally:
        for node in (node_c, node_b, node_a):
            if node is not None:
                await node.stop()
        await hub.stop()


@pytest.mark.asyncio
async def test_duplicate_node_id_rejected_and_tool_cancel_propagates(tmp_path: Path) -> None:
    hub = MeshHub(host="127.0.0.1", port=0, home=tmp_path / "hub")
    await hub.start()
    node_a = node_b = dup_b = None
    try:
        node_a = await _make_node(hub, node_id="node-a", display_name="A", workspace=tmp_path / "a")
        node_b = await _make_node(hub, node_id="node-b", display_name="B", workspace=tmp_path / "b")

        # Duplicate node_id without replace=True is rejected immediately.
        dup_exec = MeshToolExecutor(
            workspace=tmp_path / "b2",
            mesh_config=MeshConfig(allow_inbound_tools=True),
        )
        dup_b = MeshNodeClient(
            hub_url=hub.local_ws_url,
            node_id="node-b",
            display_name="Dup B",
            token=hub.auth.static_token,
            executor=dup_exec,
        )
        await dup_b.start()
        for _ in range(40):
            if dup_b.state == "error":
                break
            await asyncio.sleep(0.05)
        assert dup_b.connected is False
        assert "duplicate_node_id" in dup_b.last_error

        # Start a slow command on B and cancel it from A -> cancels quickly via tool_cancel.
        (tmp_path / "b" / "slow.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        task = asyncio.create_task(
            node_a.call_tool(
                node_id="node-b",
                tool="exec",
                params={"command": f"{_PYTHON} slow.py"},
                timeout_s=30.0,
            )
        )
        # Give B a moment to start the subprocess.
        for _ in range(40):
            if node_b.executor._inflight:
                break
            await asyncio.sleep(0.05)
        assert node_b.executor._inflight

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        for _ in range(40):
            if not node_b.executor._inflight:
                break
            await asyncio.sleep(0.05)
        assert not node_b.executor._inflight
    finally:
        for node in (dup_b, node_b, node_a):
            if node is not None:
                await node.stop()
        await hub.stop()
