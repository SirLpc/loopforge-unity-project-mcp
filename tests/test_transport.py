import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import anyio
import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


TOKEN = "test-token-only-available-to-mcp"
P0 = {"get_project_info", "list_directory", "search_files", "search_code", "read_file", "read_document",
      "find_references", "get_packages"}
P1 = {"find_asset_by_guid", "get_asset_references", "get_git_log", "get_git_diff", "get_assembly_info"}
P2 = {"search_project", "get_unity_asset_objects"}


@pytest.fixture
def live_service(reference, tmp_path, request):
    workspace = Path(__file__).resolve().parents[1]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = {"Authorization": f"Bearer {TOKEN}"}
    url = f"http://127.0.0.1:{port}/mcp"
    config = tmp_path / "service.toml"
    config.write_text(
        f"[project]\nname='fixture'\nrepository_root='{reference.as_posix()}'\nunity_project_path='client'\n"
        f"[server]\nport={port}\nallowed_origins=['https://trusted.example']\n"
        f"[runtime]\nstate_dir='{(tmp_path / 'state').as_posix()}'\n",
        encoding="utf-8",
    )
    if getattr(request, "param", False):
        request.getfixturevalue("refresh_settings")
        with config.open("a", encoding="utf-8") as stream:
            stream.write("[refresh]\nenabled=true\n")
    output = tmp_path / "service.log"
    with output.open("wb") as logs:
        process = subprocess.Popen(
            [sys.executable, "-m", "unity_project_mcp.server", "--config", str(config)],
            cwd=workspace, env={**os.environ, "UNITY_MCP_TOKEN": TOKEN, "PYTHONPATH": str(workspace / "src")},
            stdout=logs, stderr=subprocess.STDOUT,
        )
        try:
            with httpx2.Client(trust_env=False) as client:
                for _ in range(100):
                    if process.poll() is not None:
                        pytest.fail(output.read_text(encoding="utf-8"))
                    try:
                        if client.get(url, timeout=0.25).status_code == 401:
                            break
                    except httpx2.TransportError:
                        time.sleep(0.05)
                else:
                    pytest.fail(f"MCP server did not start\n{output.read_text(encoding='utf-8')}")
            yield url, token, output, config
        finally:
            process.terminate()
            process.wait(timeout=5)


def test_auth_and_dns_rebinding(live_service):
    url, token, _, _ = live_service
    accept = {"Accept": "application/json, text/event-stream"}
    headers = {**token, **accept}
    payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "0.1"},
    }}
    with httpx2.Client(trust_env=False) as client:
        assert client.get(url).status_code == 401
        assert client.delete(url).status_code == 401
        assert client.post(url, json=payload, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post(url, json=payload, headers={**headers, "Host": "untrusted.example"}).status_code == 421
        assert client.post(url + "/", json=payload, headers={**headers, "Host": "untrusted.example"}).status_code == 421
        assert client.post(url, json=payload, headers={**headers, "Origin": "https://untrusted.example"}).status_code == 403
        duplicates = [*headers.items(), ("Origin", "https://trusted.example"), ("Origin", "https://untrusted.example")]
        assert client.post(url, json=payload, headers=duplicates).status_code == 403
        response = client.post(url, json=payload, headers=headers)
        assert response.status_code == 200 and response.json()["result"]["protocolVersion"] == "2025-06-18"


def test_loopforge_v042_wire_shape(live_service):
    url, token, _, _ = live_service
    headers = {**token, "Accept": "application/json, text/event-stream"}
    with httpx2.Client(trust_env=False, headers=headers, timeout=15) as client:
        def post(method, params=None, *, id=None):
            payload = {"jsonrpc": "2.0", "method": method}
            if id is not None:
                payload["id"] = id
            if params is not None:
                payload["params"] = params
            return client.post(url, json=payload)

        init = post("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "agentflow", "version": "1.0.0"},
        }, id=1)
        assert init.status_code == 200 and "result" in init.json()
        assert post("notifications/initialized").status_code == 202
        tools = {tool["name"]: tool for tool in post("tools/list", id=3).json()["result"]["tools"]}
        assert P0 <= tools.keys()
        search_parameters = tools["search_code"]["inputSchema"]["properties"]
        assert all(extension in search_parameters["extensions"]["description"] for extension in (".cs", ".anim", ".controller"))
        assert "200" in search_parameters["limit"]["description"]
        reverse_parameters = tools["get_asset_references"]["inputSchema"]["properties"]
        assert "Reverse only" in reverse_parameters["source_path"]["description"]
        for name in ("search_code", "find_references"):
            assert "cursor" in tools[name]["inputSchema"]["properties"]
            assert "cursor" not in tools[name]["inputSchema"].get("required", [])
        result = post("tools/call", {"name": "get_project_info", "arguments": {}}, id=4).json()["result"]
        assert not result.get("isError")
        info = json.loads(result["content"][0]["text"])
        assert info["data"][0]["unity_project_path"] == "client"
        arguments = {"query": "InventoryManager", "expected_commit": info["commit"], "limit": 1}
        first = post("tools/call", {"name": "search_code", "arguments": arguments}, id=5).json()["result"]
        cursor = json.loads(first["content"][0]["text"])["meta"]["next_cursor"]
        assert cursor
        second = post("tools/call", {
            "name": "search_code", "arguments": {**arguments, "cursor": cursor},
        }, id=6).json()["result"]
        assert not second.get("isError")
        data = json.loads(second["content"][0]["text"])["data"]
        assert [(row["path"], row["line"]) for row in data] == [("client/Assets/Scripts/InventoryManager.cs", 2)]


def test_real_mcp_client_discovers_and_calls_tools(live_service):
    url, token, log, _ = live_service

    async def run():
        async with httpx2.AsyncClient(headers=token, trust_env=False, timeout=15) as http:
            async with streamable_http_client(url, http_client=http) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=15) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    assert {tool.name for tool in tools} == P0 | P1 | P2
                    assert all(tool.annotations and tool.annotations.read_only_hint for tool in tools)
                    project_info = await session.call_tool("get_project_info")
                    assert not project_info.is_error
                    commit = project_info.structured_content["commit"]
                    assert len(commit) == 40
                    assert json.loads(project_info.content[0].text) == project_info.structured_content
                    for tool in tools:
                        if tool.name in P2:
                            assert "expected_commit" in tool.input_schema["required"]
                    overview = await session.call_tool("search_project", {
                        "query": "InventoryManager", "expected_commit": commit,
                    })
                    assert not overview.is_error
                    assert json.loads(overview.content[0].text) == overview.structured_content
                    assert overview.structured_content["data"][0]["match"] == "declaration_candidate"
                    objects = await session.call_tool("get_unity_asset_objects", {
                        "path": "client/Assets/Prefabs/Store.prefab", "expected_commit": commit,
                    })
                    assert not objects.is_error
                    assert json.loads(objects.content[0].text) == objects.structured_content
                    assert objects.structured_content["data"][0]["file_id"] == "1"
                    denied = await session.call_tool("get_unity_asset_objects", {
                        "path": "client/Assets/.env.local", "expected_commit": commit,
                    })
                    assert denied.is_error and denied.structured_content["error"]["code"] == "PATH_NOT_ALLOWED"
                    hits = await session.call_tool("search_files", {"query": "Inventory", "expected_commit": commit})
                    assert not hits.is_error and hits.structured_content["data"][0]["path"].startswith("client/")
                    result = await session.call_tool("read_file", {
                        "path": "client/Assets/Scripts/InventoryManager.cs", "start_line": 3,
                        "end_line": 3, "expected_commit": commit,
                    })
                    assert not result.is_error and result.structured_content["data"][0]["text"] == "  void Sell() {}"
                    history = await session.call_tool("get_git_log", {"expected_commit": commit, "limit": 1})
                    assert not history.is_error and history.structured_content["data"][0]["commit"] == commit
                    mismatch = await session.call_tool("read_file", {
                        "path": "client/Assets/Scripts/InventoryManager.cs", "expected_commit": "0" * 40,
                    })
                    assert mismatch.is_error and mismatch.structured_content["error"]["code"] == "COMMIT_MISMATCH"

    asyncio.run(run())
    smoke = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/smoke-test.py"), "--url", url],
        env={**os.environ, "UNITY_MCP_TOKEN": TOKEN}, capture_output=True, text=True, timeout=30, check=True,
    )
    assert set(json.loads(smoke.stdout)["tools"]) == P0 | P1 | P2
    logged = log.read_text(encoding="utf-8")
    assert "tool=read_file" in logged and "error=COMMIT_MISMATCH" in logged
    assert TOKEN not in logged and "InventoryManager" not in logged and "void Sell" not in logged


@pytest.mark.parametrize("live_service", [True], indirect=True)
def test_unpinned_project_info_refreshes_over_mcp(live_service, refresh_settings, reference):
    from conftest import git
    from test_refresh import advance

    url, token, _, _ = live_service
    _, writer, _ = refresh_settings
    old = git(reference, "rev-parse", "HEAD")
    updated = advance(writer)
    headers = {**token, "Accept": "application/json, text/event-stream"}
    with httpx2.Client(trust_env=False, headers=headers, timeout=25) as client:
        def call(method, params=None):
            response = client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
            response.raise_for_status()
            return response.json()["result"]

        assert "get_project_info" in {tool["name"] for tool in call("tools/list")["tools"]}
        before = call("tools/call", {"name": "get_project_info", "arguments": {"expected_commit": old}})
        assert not before.get("isError") and before["structuredContent"]["commit"] == old
        after = call("tools/call", {"name": "get_project_info", "arguments": {}})
        assert not after.get("isError")
        result = json.loads(after["content"][0]["text"])
        assert result["commit"] == updated
        assert result["meta"]["refresh"]["status"] == "updated"


def registered_mcp(service, monkeypatch):
    from unity_project_mcp import server

    make_mcp = server.MCPServer
    mcp = None

    def capture_mcp(*args, **kwargs):
        nonlocal mcp
        mcp = make_mcp(*args, **kwargs)
        return mcp

    with monkeypatch.context() as patch:
        patch.setattr(server, "MCPServer", capture_mcp)
        server.create_app(service, TOKEN)
    return mcp


@pytest.fixture
def refreshing_app(refresh_settings, monkeypatch):
    from unity_project_mcp.refresh import RefreshingProject

    settings, writer, _ = refresh_settings
    settings.limits.max_concurrent_queries = 1
    service = RefreshingProject(settings)
    mcp = registered_mcp(service, monkeypatch)

    def run(scenario):
        async def exercise():
            # Saturating the regular worker limiter must also leave refresh isolation intact.
            anyio.to_thread.current_default_thread_limiter().total_tokens = 1

            async def call(name, **arguments):
                response = await mcp.call_tool(name, arguments)
                result = response.model_dump(by_alias=True)
                assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
                return result

            await scenario(call)

        asyncio.run(exercise())

    return service, writer, run


@pytest.mark.parametrize("cancel", [None, "first", "second"])
def test_unpinned_info_waiters_leave_the_only_query_slot_available(refreshing_app, monkeypatch, cancel):
    from test_refresh import SCRIPT, advance

    service, writer, run = refreshing_app
    old = service.current.commit
    updated = advance(writer)
    fetch = service.fetch
    attempts = []

    async def scenario(call):
        loop = asyncio.get_running_loop()
        entered, finish = asyncio.Event(), Event()

        def blocked_fetch(deadline):
            attempts.append(True)
            loop.call_soon_threadsafe(entered.set)
            assert finish.wait(timeout=10)
            return fetch(deadline)

        monkeypatch.setattr(service, "fetch", blocked_fetch)
        pending = {"first": asyncio.create_task(call("get_project_info"))}
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            pending["second"] = asyncio.create_task(call("get_project_info"))
            read = await asyncio.wait_for(call("read_file", path=SCRIPT, expected_commit=old), timeout=5)
            assert not read.get("isError") and read["structuredContent"]["commit"] == old
            pinned = await asyncio.wait_for(call("get_project_info", expected_commit=old), timeout=5)
            assert not pinned.get("isError") and "refresh" not in pinned["structuredContent"]["meta"]
            assert all(not waiter.done() for waiter in pending.values())

            if cancel:
                waiter = pending.pop(cancel)
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(waiter, timeout=5)
                pending["replacement"] = asyncio.create_task(call("get_project_info"))
                pinned = await asyncio.wait_for(call("get_project_info", expected_commit=old), timeout=5)
                assert not pinned.get("isError") and all(not waiter.done() for waiter in pending.values())
        finally:
            finish.set()
            results = await asyncio.wait_for(asyncio.gather(*pending.values(), return_exceptions=True), timeout=10)

        assert len(attempts) == 1
        for result in results:
            assert not result.get("isError") and result["structuredContent"]["commit"] == updated
        assert results[0] == results[1]

    run(scenario)


def test_refresh_worker_error_clears_the_in_flight_result(refreshing_app, monkeypatch):
    from test_refresh import advance

    service, writer, run = refreshing_app
    updated = advance(writer)
    fetch = service.fetch

    def broken_fetch(_deadline):
        raise RuntimeError("simulated worker failure")

    async def scenario(call):
        monkeypatch.setattr(service, "fetch", broken_fetch)
        failed = await call("get_project_info")
        assert failed["isError"] and failed["structuredContent"]["error"]["code"] == "INTERNAL_ERROR"

        monkeypatch.setattr(service, "fetch", fetch)
        service.next_refresh_at = 0
        recovered = await call("get_project_info")
        assert not recovered.get("isError") and recovered["structuredContent"]["commit"] == updated

    run(scenario)


def test_unpinned_info_wait_is_bounded_by_the_query_timeout(refreshing_app, monkeypatch):
    service, _, run = refreshing_app

    async def scenario(call):
        loop = asyncio.get_running_loop()
        entered, finish = asyncio.Event(), Event()
        old = service.current.commit
        to_thread = asyncio.to_thread
        refresh_tasks = []

        def blocked_fetch(_deadline):
            loop.call_soon_threadsafe(entered.set)
            assert finish.wait(timeout=5)
            return service.current

        async def track_refresh_task(function, *args, **kwargs):
            if function == service.invoke:
                refresh_tasks.append(asyncio.current_task())
            return await to_thread(function, *args, **kwargs)

        monkeypatch.setattr(service, "fetch", blocked_fetch)
        monkeypatch.setattr(asyncio, "to_thread", track_refresh_task)
        monkeypatch.setattr(service.limits, "query_timeout_seconds", 0.2)
        request = asyncio.create_task(call("get_project_info"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            timed_out = await asyncio.wait_for(request, timeout=3)
            assert timed_out["isError"] and timed_out["structuredContent"]["error"]["code"] == "SEARCH_TIMEOUT"
        finally:
            finish.set()

        # The coroutine publishes the worker result and clears the shared task
        # after the thread returns. Wait for that boundary before retrying.
        refresh_task, = refresh_tasks
        await asyncio.wait_for(asyncio.shield(refresh_task), timeout=5)
        monkeypatch.setattr(service.limits, "query_timeout_seconds", 25)
        recovered = await asyncio.wait_for(call("get_project_info"), timeout=5)
        assert not recovered.get("isError") and recovered["structuredContent"]["commit"] == old

    run(scenario)


def test_runner_drains_refresh_work_when_the_last_waiter_cancels(settings, monkeypatch):
    from unity_project_mcp.refresh import RefreshingProject

    release, request_cancelled, exited = Event(), Event(), Event()

    class BlockingRefresh(RefreshingProject):
        def __init__(self):
            self.settings = settings
            self.limits = settings.limits

        def invoke(self, name, **arguments):
            assert name == "get_project_info" and not arguments
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=10)
            return {"success": True}

    mcp = registered_mcp(BlockingRefresh(), monkeypatch)
    loop = entered = None

    async def cancel_request():
        nonlocal loop, entered
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        request = asyncio.create_task(mcp.call_tool("get_project_info", {}))
        await asyncio.wait_for(entered.wait(), timeout=5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=5)
        request_cancelled.set()

    def run():
        try:
            # Uvicorn uses asyncio.Runner at the entrypoint under the activity lock.
            asyncio.run(cancel_request())
        finally:
            exited.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        runner = executor.submit(run)
        try:
            assert request_cancelled.wait(timeout=5)
            assert not exited.wait(timeout=0.5), "the runner exited before the refresh worker was released"
        finally:
            release.set()
        runner.result(timeout=5)
