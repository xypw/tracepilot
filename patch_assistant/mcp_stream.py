"""Bounded, one-pass MCP JSON-RPC framing for stdio and SSE tool results."""
from __future__ import annotations

import json
import re


class MessageStream:
    def __init__(self, transport, limit=32 * 1024 * 1024):
        if transport not in ("stdio", "sse") or limit < 1:
            raise ValueError("invalid stream settings")
        self.transport = transport
        self.limit = limit
        self.fragments = []
        self.pending = bytearray()
        self.data = []
        self.lines = 0
        self.size = 0
        self.after_cr = False
        self.closed = False

    @staticmethod
    def decode(payload):
        value = json.loads(payload)
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            raise ValueError("expected JSON-RPC 2.0")
        if "method" in value:
            if not isinstance(value["method"], str) or "result" in value or "error" in value:
                raise ValueError("invalid JSON-RPC method")
        elif type(value.get("id")) not in (str, int) or ("result" in value) == ("error" in value):
            raise ValueError("invalid JSON-RPC response")
        return value

    def line(self):
        if self.pending:
            self.fragments.append(bytes(self.pending))
            self.pending.clear()
        row = b"".join(self.fragments)
        self.fragments.clear()
        if self.transport == "stdio":
            self.size = 0
            # Release the joined bytes before JSON allocates the result strings.
            row = row.decode("utf8")
            return self.decode(row) if row and not row.isspace() else None
        if row:
            self.lines += 1
            if self.lines > 65536:
                raise ValueError("too many SSE fields")
            if row.startswith(b"data:") or row == b"data":
                self.data.append(row[6:] if row.startswith(b"data: ") else row[5:])
            return None
        self.lines = 0
        self.size = 0
        if not self.data:
            return None
        payload = b"\n".join(self.data)
        self.data.clear()
        payload = payload.decode("utf8")
        return self.decode(payload) if payload else None

    def feed(self, chunk: bytes):
        if self.closed:
            raise ValueError("stream closed")
        messages = []
        if not chunk:
            return messages
        offset = int(self.after_cr and chunk.startswith(b"\n"))
        self.after_cr = chunk.endswith(b"\r")
        try:
            if b"\n" not in chunk and b"\r" not in chunk:
                self.append(chunk)
                return messages
            for match in self._eol.finditer(chunk, offset):
                self.append(chunk[offset:match.start()])
                message = self.line()
                if message is not None:
                    messages.append(message)
                offset = match.end()
            self.append(chunk[offset:])
            return messages
        except Exception:
            self.close()
            raise

    _eol = re.compile(rb"\r\n?|\n")

    def append(self, data):
        self.size += len(data)
        if self.size > self.limit:
            raise ValueError("MCP message too large")
        if data:
            if len(data) >= 8192 and not self.pending:
                self.fragments.append(data)
            else:
                self.pending.extend(data)
                if len(self.pending) >= 8192:
                    self.fragments.append(bytes(self.pending))
                    self.pending.clear()

    def finish(self):
        incomplete = bool(self.fragments or self.pending or self.data)
        self.close()
        if incomplete:
            raise ValueError("incomplete MCP message")

    def close(self):
        self.closed = True
        self.pending.clear()
        self.fragments.clear()
        self.data.clear()


def tool_result(chunks, transport, request_id):
    """Read one tools/call result; notifications are never used as model actions."""
    stream = MessageStream(transport)
    try:
        for part in chunks:
            for message in stream.feed(part):
                if "method" in message or message.get("id") != request_id:
                    continue
                if "error" in message or not isinstance(message.get("result"), dict):
                    raise ValueError("MCP tool failed")
                result = message["result"]
                if result.get("isError") or not isinstance(result.get("content"), list):
                    raise ValueError("invalid MCP tool result")
                return result
        stream.finish()
        raise ValueError("missing MCP tool result")
    finally:
        stream.close()
        close = getattr(chunks, "close", None)
        if close:
            close()
