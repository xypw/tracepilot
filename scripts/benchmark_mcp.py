"""Compare the same JSON-RPC frames, including decoding, under identical chunking."""
import argparse
import json
import math
from statistics import median
from time import perf_counter
import tracemalloc
from patch_assistant.mcp_stream import MessageStream


def parse(frame, chunk, transport, incremental):
    if incremental:
        reader = MessageStream(transport)
        messages = []
        for i in range(0, len(frame), chunk):
            messages.extend(reader.feed(frame[i:i+chunk]))
        reader.finish()
        return messages[0]
    end = b"\n" if transport == "stdio" else b"\n\n"
    buffer = b""
    for i in range(0, len(frame), chunk):
        buffer = buffer + frame[i:i+chunk]
        if end in buffer:
            data = buffer[len(b"data: "):] if transport == "sse" else buffer
            return MessageStream.decode(data.strip())
    raise ValueError("truncated")


def benchmark(size, chunk, transport, rounds):
    payload = {"jsonrpc": "2.0", "id": 7, "result": {"content": [
        {"type": "text", "text": "a" * size}]}}
    raw = json.dumps(payload).encode()
    frame = raw+b"\n" if transport == "stdio" else b"data: "+raw+b"\n\n"
    row = dict(payload_bytes=size, chunk_bytes=chunk, transport=transport, rounds=rounds)
    for incremental, key in [(False, "concat_rescan"), (True, "incremental")]:
        times = []
        for _ in range(rounds):
            start = perf_counter()
            result = parse(frame, chunk, transport, incremental)
            times.append((perf_counter()-start)*1000)
            assert result == payload
            del result
        tracemalloc.start()
        result = parse(frame, chunk, transport, incremental)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert result == payload
        row[key] = dict(median_ms=round(median(times), 3),
                        p95_ms=round(sorted(times)[math.ceil(.95*rounds)-1], 3),
                        peak_python_bytes=peak)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--chunk", type=int, default=262144)
    args = parser.parse_args()
    if args.chunk < 4096 or args.rounds < 1:
        parser.error("chunk >=4096 and rounds >=1 required")
    print(json.dumps([benchmark(size, args.chunk, transport, args.rounds)
                      for size in (1024*1024,16*1024*1024)
                      for transport in ("stdio", "sse")], indent=2))
