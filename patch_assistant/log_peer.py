"""Read one operator-selected Java test log through MCP stdio, with no write tools."""
import json
from pathlib import Path
import sys

VERSION = "2025-11-25"
TOOL = "read_test_failure"


def serve(path):
    phase = "new"
    for line in sys.stdin.buffer:
        message = json.loads(line)
        method = message.get("method")
        if method == "initialize" and phase == "new":
            result = {"protocolVersion": VERSION, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "java-test-log", "version": "1"}}
            phase = "starting"
        elif method == "notifications/initialized" and phase == "starting":
            phase = "ready"
            continue
        elif method == "tools/list" and phase == "ready":
            result = {"tools": [{"name": TOOL, "description": "Read the configured Java test failure",
                                 "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}]}
        elif (method == "tools/call" and phase == "ready"
              and message.get("params") == {"name": TOOL, "arguments": {}}):
            with path.open("rb") as stream:
                text = stream.read(16 * 1024 * 1024 + 1)
            if len(text) > 16 * 1024 * 1024:
                raise ValueError("log exceeds input limit")
            result = {"content": [{"type": "text", "text": text.decode("utf-8-sig")}]}
        elif "id" not in message:
            continue
        else:
            print(json.dumps({"jsonrpc":"2.0", "id":message["id"],
                              "error":{"code":-32601, "message":"Unavailable operation"}}), flush=True)
            continue
        raw = json.dumps({"jsonrpc":"2.0", "id":message["id"], "result":result},
                         ensure_ascii=False).encode("utf8")
        sys.stdout.buffer.write(raw + b"\n")
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
