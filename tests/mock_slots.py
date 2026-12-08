# Realistic mock Radiance replica: N slots (max-num-seqs), FIFO internal queue beyond that,
# SSE chunked streaming at TPS tokens/s per stream, 2-3 tokens a chunk, keep-alive.
# Each chunk carries "ts" = time.monotonic() at write; the first carries "arr" = request arrival.
# GET /mock/stats -> {"active","waiting","done","cancelled"}.   usage: mock2.py PORT [SLOTS] [TPS]
import asyncio, json, random, sys, time

PORT = int(sys.argv[1]); SLOTS = int(sys.argv[2]) if len(sys.argv) > 2 else 64
TPS = float(sys.argv[3]) if len(sys.argv) > 3 else 30.0
PREFILL_S = 0.05
st = {"active": 0, "waiting": 0, "done": 0, "cancelled": 0, "requests": 0}
sem = None
rng = random.Random(PORT)
PAD = "x" * 120  # Radiance chunks carry id/model/created; pad to a realistic ~250 B event


def chunk(obj):
    d = b"data: " + json.dumps(obj, separators=(",", ":")).encode() + b"\n\n"
    return b"%x\r\n%s\r\n" % (len(d), d)


async def reply(w, status, body, keep):
    w.write(b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: %s\r\n\r\n"
            % (status, len(body), b"keep-alive" if keep else b"close") + body)
    await w.drain()


async def generate(req, w, keep, arr):
    n_out = req.get("mock_n") or max(8, int(req.get("max_tokens", 256) * rng.uniform(0.3, 1.0)))
    st["waiting"] += 1
    try:
        await sem.acquire()
    finally:
        st["waiting"] -= 1
    st["active"] += 1
    try:
        await asyncio.sleep(PREFILL_S)
        w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n"
                b"Connection: %s\r\n\r\n" % (b"keep-alive" if keep else b"close"))
        sent, first = 0, True
        while sent < n_out:
            k = min(n_out - sent, rng.choice((2, 3)))
            if not first:
                await asyncio.sleep(k / TPS)
            sent += k
            obj = {"id": "chatcmpl-mock", "object": "chat.completion.chunk", "model": "qwen4-35b", "p": PAD,
                   "choices": [{"index": 0, "delta": {"content": "tok " * k}}], "ts": time.monotonic()}
            if first:
                obj["arr"] = arr
                first = False
            w.write(chunk(obj))
            await w.drain()
        w.write(chunk({"id": "chatcmpl-mock", "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}))
        w.write(chunk({"id": "chatcmpl-mock", "choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": n_out}}))
        w.write(b"e\r\ndata: [DONE]\n\n\r\n0\r\n\r\n")
        await w.drain()
        st["done"] += 1
    except (ConnectionError, OSError):
        st["cancelled"] += 1
        raise
    finally:
        st["active"] -= 1
        sem.release()


async def handle(r, w):
    try:
        while True:
            try:
                head = await r.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            arr = time.monotonic()
            lines = head[:-4].split(b"\r\n")
            method, target, _ = lines[0].split(b" ", 2)
            hdr = {}
            for l in lines[1:]:
                k, _, v = l.partition(b":")
                hdr[k.strip().lower()] = v.strip()
            n = int(hdr.get(b"content-length", b"0"))
            body = await r.readexactly(n) if n else b""
            keep = hdr.get(b"connection", b"").lower() != b"close"
            if method == b"GET":
                doc = st if target == b"/mock/stats" else {"ok": PORT}
                await reply(w, 200, json.dumps(doc).encode(), keep)
            else:
                st["requests"] += 1
                req = json.loads(body)
                if req.get("stream"):
                    await generate(req, w, keep, arr)
                else:
                    await reply(w, 200, json.dumps({"port": PORT}).encode(), keep)
            if not keep:
                return
    except (ConnectionError, OSError):
        pass
    finally:
        w.close()


async def main():
    global sem
    sem = asyncio.Semaphore(SLOTS)
    srv = await asyncio.start_server(handle, "127.0.0.1", PORT, backlog=1024, limit=1 << 20)
    print(f"mock {PORT} slots={SLOTS} tps={TPS}", flush=True)
    await srv.serve_forever()

asyncio.run(main())
