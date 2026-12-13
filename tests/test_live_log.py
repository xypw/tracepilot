import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from patch_assistant.api import create_app
from patch_assistant.factory import build_offline_workflow
from patch_assistant.investigation import investigate
from patch_assistant.log_peer import VERSION
from patch_assistant.mcp_client import stdio_log, http_log
from patch_assistant.security import WorkspacePolicy

STACK = "at demo.CustomerService.displayName(CustomerService.java:5)"


def test_read_real_stdio_and_trial(java_fixture, tmp_path, monkeypatch):
    path = tmp_path/"failure.log"
    path.write_text(STACK, encoding="utf8")
    monkeypatch.setenv("PATCH_ASSISTANT_MCP_LOG",str(path))
    workflow = build_offline_workflow(java_fixture, state_dir=tmp_path/"state", trusted_local_runner=True)
    source = java_fixture / "src/main/java/demo/CustomerService.java"
    original = source.read_bytes()
    try:
        with TestClient(create_app(workflow)) as client:
            result = client.post("/runs/live-mcp?transport=stdio&test_target=demo.CustomerServiceTest")
            assert result.status_code == 200, result.text
            assert result.json()["status"] == "WAITING_APPROVAL"
            assert "regression_gate" in {e["tool"] for e in result.json()["trace"]}
            assert source.read_bytes() == original
            run = result.json()
            approval = {"approved":True, "proposal_digest":run["proposal"]["proposal_digest"]}
            tests = java_fixture/"src/test/java/demo/CustomerServiceTest.java"
            initial = tests.read_bytes()
            tests.write_bytes(initial + b" ")
            url = "/runs/" + run["run_id"] + "/approval"
            assert client.post(url, json=approval).status_code == 409
            assert source.read_bytes() == original
            tests.write_bytes(initial)
            assert client.post(url, json=approval).json()["status"] == "COMPLETED"
    finally:
        workflow.close()


def test_stdio_large_chinese_result(tmp_path):
    path = tmp_path/"failure.log"
    path.write_text("开始"+"中"*81920+"结束", encoding="utf8")
    result = asyncio.run(stdio_log(path))
    assert len(result) <= 20000 and result.startswith("开始") and result.endswith("结束")


@pytest.mark.parametrize("bad", [False,True])
def test_live_sse_cleanup(bad):
    methods = []
    async def handle(request):
        if request.method == "DELETE":
            methods.append("close")
            return httpx.Response(204)
        msg = json.loads(request.content)
        methods.append(msg["method"])
        if msg["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc":"2.0","id":1,"result":{
                "capabilities":{"tools":{}}, "protocolVersion":VERSION}},
                headers={"MCP-Session-Id":"test-session"})
        assert request.headers["MCP-Session-Id"] == "test-session"
        if msg["method"] == "notifications/initialized":
            return httpx.Response(202)
        assert msg["params"] == {"name":"read_test_failure", "arguments":{}}
        raw = json.dumps({"jsonrpc":"2.0", "id":2 if not bad else 4,
                          "result":{"content":[{"type":"text","text":STACK}]}})
        return httpx.Response(200, headers={"content-type":"text/event-stream"},
                              content=(": ping\ndata: "+raw+"\n\n").encode())

    call = http_log("http://127.0.0.1:9200/mcp",httpx.MockTransport(handle))
    if bad:
        with pytest.raises(ValueError):
            asyncio.run(call)
    else:
        assert asyncio.run(call) == STACK
    assert methods == ["initialize","notifications/initialized","tools/call","close"]


def test_multihop_stops_at_cycles(tmp_path):
    path = tmp_path / "src/main/java/demo/CustomerService.java"
    path.parent.mkdir(parents=True)
    path.write_text("class CustomerService {\n void displayName(){a();}\n void a(){b();}\n"
                    " void b(){c();}\n void c(){displayName();}\n}", encoding="utf8")
    evidence = investigate(WorkspacePolicy(tmp_path), STACK)[0]
    assert evidence["downstream"][0][0].endswith("#b")
    assert evidence["downstream"][1][0].endswith("#c")
    assert evidence["upstream"][1][0].endswith("#a")


def test_http_sse_real_loopback():
    async def scenario():
        calls = []
        done = asyncio.Event()

        async def serve(reader, writer):
            try:
                headers = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
                length = next((int(s.split(":")[1]) for s in headers.lower().splitlines()
                               if s.startswith("content-length:")), 0)
                if headers.startswith("DELETE"):
                    done.set()
                    writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                else:
                    req = json.loads(await reader.readexactly(length))
                    calls.append(req["method"])
                    if "id" not in req:
                        writer.write(b"HTTP/1.1 202 Accepted\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                    else:
                        result = ({"protocolVersion":VERSION, "capabilities":{"tools":{}}} if req["id"]==1
                                  else {"content":[{"type":"text","text":STACK}]})
                        frame = "data: "+json.dumps({"jsonrpc":"2.0","id":req["id"],"result":result})+"\n\n"
                        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: text/event-stream\r\n"
                                     b"MCP-Session-Id: fixture\r\n\r\n")
                        for part in (frame[:11], frame[11:]):
                            writer.write(part.encode())
                            await writer.drain()
                            await asyncio.sleep(0)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            assert await http_log(f"http://127.0.0.1:{port}/mcp") == STACK
            assert done.is_set()
            assert calls == ["initialize","notifications/initialized","tools/call"]

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_cancel_sse_releases_stream_before_close(stop):
    async def scenario():
        started = asyncio.Event()
        done = []

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                yield b"data: {"
                if stop == "timeout":
                    raise httpx.ReadTimeout("fixture")
                await asyncio.Event().wait()

            async def aclose(self):
                done.append("stream")

        async def peer(request):
            if request.method == "DELETE":
                done.append("delete")
                return httpx.Response(204)
            method = json.loads(request.content)["method"]
            if method == "initialize":
                return httpx.Response(200,json={"jsonrpc":"2.0","id":1,
                    "result":{"protocolVersion":VERSION,"capabilities":{"tools":{}}}},
                    headers={"MCP-Session-Id":"fixture"})
            if method == "notifications/initialized":
                return httpx.Response(202)
            return httpx.Response(200,headers={"content-type":"text/event-stream"},stream=Stream())

        task = asyncio.create_task(http_log("http://127.0.0.1:9200/mcp",httpx.MockTransport(peer)))
        await asyncio.wait_for(started.wait(), timeout=2)
        if stop == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if stop == "cancel" else httpx.ReadTimeout):
            await task
        assert done == ["stream","delete"]
    asyncio.run(scenario())
