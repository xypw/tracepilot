"""Pull a failure from a server-configured, read-only MCP tool. No request-supplied URLs."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import sys

import httpx

from .log_peer import TOOL, VERSION
from .mcp_stream import MessageStream
from .tools import test_process_environment


def failure_text(result):
    if (not isinstance(result, dict) or result.get("isError")
            or not isinstance(result.get("content"), list)):
        raise ValueError("missing tool content")
    text = "\n".join(item["text"] for item in result["content"]
                     if isinstance(item, dict) and item.get("type") == "text"
                     and isinstance(item.get("text"), str))
    if not text.strip():
        raise ValueError("empty failure")
    if len(text) > 20_000:
        return text[:9950] + "\n[日志中段已省略]\n" + text[-9950:]
    return text


async def receive(parts, transport, expected):
    decoder = MessageStream("stdio" if transport == "json" else transport)
    count = 0
    try:
        async for chunk in parts:
            count += len(chunk)
            if count > decoder.limit:
                raise ValueError("response too large")
            if transport == "json":
                decoder.append(chunk)
                continue
            result = None
            for msg in decoder.feed(chunk):
                if "method" in msg:
                    continue
                if result is not None or msg.get("id") != expected or not isinstance(msg.get("result"), dict):
                    raise ValueError("invalid response")
                result = msg["result"]
            if result is not None:
                return result
        if transport == "json":
            msg = decoder.line()
            if msg and msg.get("id") == expected and isinstance(msg.get("result"), dict):
                return msg["result"]
        raise ValueError("missing response")
    finally:
        decoder.close()


async def handshake(send):
    init = await send({"jsonrpc":"2.0", "id":1, "method":"initialize",
                       "params":{"protocolVersion":VERSION, "capabilities":{},
                                 "clientInfo":{"name":"java-triage", "version":"1"}}})
    capabilities = init.get("capabilities")
    if (init.get("protocolVersion") != VERSION or not isinstance(capabilities, dict)
            or not isinstance(capabilities.get("tools"), dict)):
        raise ValueError("MCP tool negotiation failed")
    await send({"jsonrpc":"2.0", "method":"notifications/initialized"})
    result = await send({"jsonrpc":"2.0", "method":"tools/call", "id":2,
                         "params":{"name":TOOL, "arguments":{}}})
    return failure_text(result)


async def stdio_log(path):
    if not path or not Path(path).is_file():
        raise ValueError("missing configured log")
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-S", str(Path(__file__).with_name("log_peer.py")), str(Path(path).resolve()),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=test_process_environment())

    async def parts():
        while chunk := await child.stdout.read(65536):
            yield chunk

    async def send(message):
        child.stdin.write(json.dumps(message).encode() + b"\n")
        await child.stdin.drain()
        if "id" in message:
            return await receive(parts(), "stdio", message["id"])

    try:
        return await handshake(send)
    finally:
        child.stdin.close()
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
        # A cancelled large tool reply may still occupy the pipe buffer.
        await child.communicate()


async def http_log(url, transport=None):
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/mcp", url)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("configured loopback MCP endpoint required")
    headers = {"Accept":"application/json, text/event-stream"}
    async with httpx.AsyncClient(transport=transport, timeout=5, trust_env=False,
                                 follow_redirects=False) as client:
        async def send(message):
            async with client.stream("POST", url, json=message, headers=headers) as response:
                response.raise_for_status()
                if "id" not in message:
                    if response.status_code != 202:
                        raise ValueError("notification not accepted")
                    return
                if message["id"] == 1:
                    headers["MCP-Protocol-Version"] = VERSION
                    sid = response.headers.get("mcp-session-id")
                    if sid:
                        headers["MCP-Session-Id"] = sid
                kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                wire = {"application/json":"json", "text/event-stream":"sse"}.get(kind)
                if not wire:
                    raise ValueError("invalid MCP media type")
                return await receive(response.aiter_bytes(), wire, message["id"])
        try:
            return await handshake(send)
        finally:
            if "MCP-Session-Id" in headers:
                with suppress(httpx.HTTPError):
                    async with client.stream("DELETE", url, headers=headers, timeout=2):
                        pass


async def fetch_log(transport):
    if transport == "stdio":
        return await stdio_log(os.getenv("PATCH_ASSISTANT_MCP_LOG", ""))
    return await http_log(os.getenv("PATCH_ASSISTANT_MCP_URL", ""))
