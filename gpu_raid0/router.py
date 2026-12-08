#!/usr/bin/env python3
"""GPU-RAID0 router: one OpenAI-compatible front for N side-by-side Radiance replicas.

Standard library only (asyncio). Generation requests (POST to a completions/responses/messages
path) hold one of a worker's `slots` (its max-num-seqs) while they run:

* The slot is reserved in the same step that picks the worker (no await in between), so a
  burst of new requests spreads evenly instead of piling onto whichever worker looked idle.
* New conversations go to the worker with the lowest in-flight share of its slots (then the
  least estimated outstanding tokens), so every card stays filled.
* Continuing conversations (same model + system prompt + messages through the first user turn,
  or the same X-Session-Id / X-Affinity-Key header) go back to the worker that served them, so
  its prefix cache keeps hitting, unless that worker is full or over `load_slack` x the
  average share.
* With `queue_when_full`, a request that finds every slot busy waits in a FIFO queue in the
  router; each freed slot is handed straight to the oldest waiter, on whichever worker freed
  it. After `queue_timeout_s` it is sent to the least-loaded worker anyway (that worker queues).
* A worker that refuses the connection is marked down and the request moves on. With
  `retry_busy`, a 429/503 from one worker is retried on the next (the body is buffered).
* Health: GET /health every `health_interval` s; `fall` failures in a row mark a worker down,
  except while it is visibly serving traffic (a slow /health under full load is not a death).

Other requests (GET /v1/models, metrics, ...) go to any up worker and never wait for a slot.
Streaming (SSE, chunked) passes through as it arrives, one read and one write per network read,
with TCP_NODELAY on both sides. A client that disconnects (also while queued or during prefill)
closes the worker connection at once, so Radiance stops generating.
"""

import argparse
import asyncio
from collections import OrderedDict, deque
import hashlib
import json
import math
import os
import signal
import sys
import time

HOP = {b"connection", b"keep-alive", b"proxy-connection", b"te", b"trailer",
       b"transfer-encoding", b"upgrade", b"content-length", b"host"}
GEN_PATHS = {"/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/messages",
             "/chat/completions", "/completions", "/responses", "/messages"}
LOCAL_HEALTH = {"/health", "/v1/health", "/ping"}
READ = 1 << 16
HIGH_WATER = 1 << 20      # client write buffer above this: wait for the client before reading more
KEY_TEXT = 1 << 15        # affinity key hashes at most this many characters of one message
FULL = object()           # pick(): every eligible worker's slots are busy


class ClientGone(ConnectionError):
    pass


def log(message):
    print(time.strftime("%H:%M:%S ") + message, flush=True)


class Worker:
    def __init__(self, index, spec):
        self.index = index
        self.name = spec["name"]
        self.host = spec.get("host", "127.0.0.1")
        self.port = int(spec["port"])
        self.slots = int(spec.get("slots", 0)) or 1 << 30  # the replica's max-num-seqs
        self.inflight = 0     # requests holding a slot (or, for non-generation calls, running)
        self.work = 0         # estimated tokens outstanding (prompt + max_tokens), the tie-break
        self.last_pick = 0.0
        self.last_ok = 0.0    # monotonic time of the last response bytes seen from it
        self.up = False
        self.fails = 0
        self.total = 0
        self.affine = 0
        self.errors = 0
        self.busy_retries = 0
        self.since = time.time()

    def mark(self, ok, fall):
        """Returns True when the worker changed state."""
        if ok:
            self.fails = 0
            if not self.up:
                self.up, self.since = True, time.time()
                log(f"worker {self.name} up")
                return True
        else:
            self.fails += 1
            if self.up and self.fails >= fall:
                self.up, self.since = False, time.time()
                log(f"worker {self.name} DOWN")
                return True
        return False


class ClientProtocol(asyncio.StreamReaderProtocol):
    """asyncio.start_server's protocol plus a hook that fires the moment the client sends EOF
    or the connection drops, so a waiting or streaming request is cancelled without polling."""

    def __init__(self, router):
        self.router = router
        self.gone = False
        self.on_gone = None
        super().__init__(asyncio.StreamReader(limit=READ), self._connected)

    def _connected(self, reader, writer):
        return self.router.client(reader, writer, self)

    def _signal(self):
        self.gone = True
        cb, self.on_gone = self.on_gone, None
        if cb is not None:
            cb()

    def eof_received(self):
        self._signal()
        return super().eof_received()

    def connection_lost(self, exc):
        self._signal()
        super().connection_lost(exc)


class Chunks:
    """Follows HTTP/1.1 chunked framing over raw reads to find where the response ends."""
    __slots__ = ("left", "line", "trailer")

    def __init__(self):
        self.left, self.line, self.trailer = 0, b"", False

    def feed(self, data):
        """Index just past the end of the response in data, or -1 if it continues."""
        i, n = 0, len(data)
        while i < n:
            if self.left:
                step = min(self.left, n - i)
                self.left -= step
                i += step
                continue
            j = data.find(b"\n", i)
            if j < 0:
                self.line += data[i:]
                if len(self.line) > 8192:
                    raise ValueError("chunk size line too long")
                return -1
            line, self.line, i = self.line + data[i:j], b"", j + 1
            if self.trailer:
                if not line.strip():
                    return i
                continue
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size:
                self.left = size + 2  # data + CRLF
            else:
                self.trailer = True
        return -1


class Router:
    def __init__(self, cfg):
        self.cfg = cfg
        self.workers = [Worker(i, w) for i, w in enumerate(cfg["workers"])]
        self.slack = float(cfg.get("load_slack", 1.25))
        self.affinity = bool(cfg.get("affinity", True))
        self.retry_busy = bool(cfg.get("retry_busy", True))
        self.max_body = int(cfg.get("max_body_mib", 512)) << 20
        self.fall = int(cfg.get("fall", 2))
        self.interval = float(cfg.get("health_interval", 2.0))
        env = cfg.get("api_key_env")
        self.api_key = os.environ.get(env) if env else None
        if env and not self.api_key:
            raise SystemExit(f"api_key_env {env} is set in the config but empty in the environment")
        self.sessions = OrderedDict()  # affinity key -> worker index, most recent last
        self.max_sessions = int(cfg.get("max_sessions", 200000))
        self.queue_when_full = bool(cfg.get("queue_when_full", True))
        self.queue_timeout = float(cfg.get("queue_timeout_s", 600))
        self.waiters = deque()  # [future, key, exclude, work], oldest first
        self.started = time.time()
        self.requests = 0
        self.queued_total = 0
        self.queued_peak = 0
        self.queue_wait_s = 0.0
        self.queue_wait_max = 0.0
        self.queue_timeouts = 0

    # ---------- health ----------
    async def probe(self, w):
        try:
            r, wr = await asyncio.wait_for(asyncio.open_connection(w.host, w.port), 2)
            try:
                wr.write(f"GET /health HTTP/1.1\r\nHost: {w.host}:{w.port}\r\nConnection: close\r\n\r\n".encode())
                line = await asyncio.wait_for(r.readline(), 2)
                return line.split()[1:2] == [b"200"]
            finally:
                wr.close()
        except (OSError, asyncio.TimeoutError, IndexError):
            return False

    async def health_round(self):
        results = await asyncio.gather(*(self.probe(w) for w in self.workers))
        now = time.monotonic()
        for w, ok in zip(self.workers, results):
            # A replica busy streaming to clients is alive even if /health was slow to answer.
            if not ok and w.inflight and now - w.last_ok < 2 * self.interval + 2:
                ok = True
            w.mark(ok, self.fall)
        self.after_health_change()

    async def health_loop(self):
        while True:
            await asyncio.sleep(self.interval)
            await self.health_round()

    def after_health_change(self):
        if any(w.up for w in self.workers):
            self.dispatch()
        else:  # nothing can serve the queue: answer every waiter now
            while self.waiters:
                fut = self.waiters.popleft()[0]
                if not fut.done():
                    fut.set_result((None, False))

    # ---------- choice and slots ----------
    def pick(self, key, exclude, work, slotted, free_only):
        """Choose a worker and reserve its slot in the same step (no await in between).
        (worker, affine); (None, False) when no worker is up; FULL when free_only and every
        eligible worker's slots are busy."""
        ups = [w for w in self.workers if w.up and w not in exclude]
        if not ups:
            return None, False
        if slotted and free_only:
            pool = [w for w in ups if w.inflight < w.slots]
            if not pool:
                return FULL
        else:
            pool = ups
        choice, affine = None, False
        if key is not None:
            home = self.sessions.get(key)
            if home is not None:
                self.sessions.move_to_end(key)
                w = self.workers[home]
                if w in pool and w.inflight < w.slots:
                    # Bounded load: at most load_slack x its fair share of everything in flight.
                    busy = sum(x.inflight for x in ups) + 1
                    room = sum(x.slots for x in ups)
                    if w.inflight < max(1, math.ceil(self.slack * busy * w.slots / room)):
                        choice, affine = w, True
        if choice is None:
            choice = min(pool, key=lambda x: (x.inflight / x.slots, x.work, x.last_pick))
            if key is not None:
                self.sessions[key] = choice.index
                self.sessions.move_to_end(key)
                if len(self.sessions) > self.max_sessions:
                    self.sessions.popitem(last=False)
        choice.inflight += 1
        choice.work += work
        choice.last_pick = time.monotonic()
        return choice, affine

    def release(self, w, work):
        w.inflight -= 1
        w.work -= work
        if self.waiters:
            self.dispatch()

    def dispatch(self):
        """Hand free slots to queued requests, oldest first."""
        q, skipped = self.waiters, []
        while q and any(w.up and w.inflight < w.slots for w in self.workers):
            entry = q.popleft()
            fut = entry[0]
            if fut.done():
                continue
            got = self.pick(entry[1], entry[2], entry[3], True, True)
            if got is FULL:  # the only free slots are on workers this request already tried
                skipped.append(entry)
                continue
            fut.set_result(got)
        q.extendleft(reversed(skipped))

    async def acquire(self, key, exclude, work, slotted, proto):
        got = self.pick(key, exclude, work, slotted, slotted and self.queue_when_full)
        if got is not FULL:
            return got
        loop = asyncio.get_running_loop()
        fut, gone = loop.create_future(), loop.create_future()
        self.waiters.append([fut, key, exclude, work])
        self.queued_total += 1
        self.queued_peak = max(self.queued_peak, len(self.waiters))
        proto.on_gone = lambda: gone.done() or gone.set_result(None)
        t0 = time.monotonic()
        try:
            if not proto.gone:
                await asyncio.wait((fut, gone), timeout=self.queue_timeout,
                                   return_when=asyncio.FIRST_COMPLETED)
        finally:
            proto.on_gone = None
            waited = time.monotonic() - t0
            self.queue_wait_s += waited
            self.queue_wait_max = max(self.queue_wait_max, waited)
            if not fut.done():
                fut.cancel()  # dispatch() skips it from now on
            elif proto.gone and fut.result()[0] is not None:
                self.release(fut.result()[0], work)
        if proto.gone:
            raise ClientGone()
        if fut.cancelled():  # timed out: overbook the least-loaded worker, which queues it
            self.queue_timeouts += 1
            return self.pick(key, exclude, work, slotted, False)
        return fut.result()

    @staticmethod
    def affinity_key(path, headers, body):
        for name in (b"x-session-id", b"x-affinity-key"):
            if name in headers:
                return b"h:" + headers[name]
        if path not in GEN_PATHS or not body:
            return None
        try:
            doc = json.loads(body)
        except ValueError:
            return None
        if not isinstance(doc, dict):
            return None
        h = hashlib.blake2b(digest_size=16)

        def add(value):
            if isinstance(value, str):
                # Long texts: the head plus the length is unique enough and bounds the cost.
                h.update(value[:KEY_TEXT].encode("utf-8", "surrogatepass"))
                h.update(b"\0%d\0" % len(value))
            else:
                h.update(json.dumps(value, sort_keys=True).encode())
                h.update(b"\0")

        add(str(doc.get("model", "")))
        for field in ("system", "instructions"):
            if field in doc:
                add(doc[field])
        msgs = doc.get("messages", doc.get("input"))
        if isinstance(msgs, list):
            # Everything up to and including the first user turn: stable across the turns
            # of one conversation, different between conversations.
            for m in msgs:
                if isinstance(m, dict):
                    add(str(m.get("role", "")))
                    add(m.get("content"))
                    if m.get("role") == "user":
                        break
                else:
                    add(m)
        elif isinstance(msgs, str):
            add(msgs)
        elif isinstance(doc.get("prompt"), str):
            add(doc["prompt"])
        else:
            return None
        return h.digest()

    # ---------- local endpoints ----------
    def status_doc(self):
        return {
            "uptime_s": round(time.time() - self.started),
            "requests": self.requests,
            "queued": sum(1 for e in self.waiters if not e[0].done()),
            "queued_total": self.queued_total,
            "queued_peak": self.queued_peak,
            "queue_wait_s_total": round(self.queue_wait_s, 3),
            "queue_wait_ms_max": round(self.queue_wait_max * 1000, 1),
            "queue_timeouts": self.queue_timeouts,
            "sessions": len(self.sessions),
            "workers_up": sum(w.up for w in self.workers),
            "workers": [{"name": w.name, "port": w.port, "up": w.up, "slots": w.slots if w.slots < 1 << 30 else 0,
                         "inflight": w.inflight, "total": w.total, "affine": w.affine,
                         "errors": w.errors, "busy_retries": w.busy_retries} for w in self.workers],
        }

    @staticmethod
    async def respond(writer, status, doc, keep):
        body = json.dumps(doc).encode()
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 413: "Payload Too Large",
                  502: "Bad Gateway", 503: "Service Unavailable"}.get(status, "")
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: {'keep-alive' if keep else 'close'}\r\n\r\n"
                     .encode() + body)
        await writer.drain()

    # ---------- client connection ----------
    async def client(self, reader, writer, proto):
        peer = (writer.get_extra_info("peername") or ("?",))[0]
        try:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except asyncio.IncompleteReadError:
                    return
                except asyncio.LimitOverrunError:
                    await self.respond(writer, 400, {"error": "request head too large"}, False)
                    return
                lines = head[:-4].split(b"\r\n")
                try:
                    method, target, version = lines[0].split(b" ", 2)
                except ValueError:
                    await self.respond(writer, 400, {"error": "bad request line"}, False)
                    return
                raw, headers = [], {}
                for line in lines[1:]:
                    k, _, v = line.partition(b":")
                    k, v = k.strip(), v.strip()
                    raw.append((k, v))
                    headers[k.lower()] = v
                conn = headers.get(b"connection", b"").lower()
                keep = (version == b"HTTP/1.1" and conn != b"close") or conn == b"keep-alive"
                if b"chunked" in headers.get(b"transfer-encoding", b"").lower():
                    body = await self.read_chunked(reader)
                else:
                    n = int(headers.get(b"content-length", b"0") or 0)
                    if n > self.max_body:
                        await self.respond(writer, 413, {"error": "body too large"}, False)
                        return
                    body = await reader.readexactly(n) if n else b""
                path = target.split(b"?", 1)[0].decode("latin-1")
                if path in LOCAL_HEALTH:
                    up = sum(w.up for w in self.workers)
                    await self.respond(writer, 200 if up else 503,
                                       {"status": "ok" if up else "no worker", "workers_up": up}, keep)
                elif path == "/router/status":
                    await self.respond(writer, 200, self.status_doc(), keep)
                elif self.api_key and not self.authorized(headers):
                    await self.respond(writer, 401, {"error": {"message": "invalid API key"}}, keep)
                else:
                    self.requests += 1
                    keep = await self.forward(method, target, raw, headers, body, path, writer, proto, peer, keep)
                if not keep:
                    return
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception as error:  # keep the router alive whatever one connection does
            log(f"client {peer}: {type(error).__name__}: {error}")
        finally:
            writer.close()

    def authorized(self, headers):
        key = self.api_key.encode()
        return headers.get(b"authorization") == b"Bearer " + key or headers.get(b"x-api-key") == key

    async def read_chunked(self, reader):
        parts, size = [], 0
        while True:
            n = int((await reader.readline()).split(b";")[0].strip() or b"0", 16)
            if n == 0:
                while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                    pass
                return b"".join(parts)
            size += n
            if size > self.max_body:
                raise ConnectionError("chunked body too large")
            parts.append(await reader.readexactly(n))
            await reader.readline()

    # ---------- proxying ----------
    @staticmethod
    def estimate_work(body):
        work = len(body) // 4
        m = body.find(b'"max_tokens"')
        if m < 0:
            m = body.find(b'"max_completion_tokens"')
        if m >= 0:
            c = body.find(b":", m)
            digits = body[c + 1:c + 24].lstrip().split(b",", 1)[0].split(b"}", 1)[0].strip()
            if digits.isdigit():
                work += int(digits)
        return work

    async def forward(self, method, target, raw, headers, body, path, writer, proto, peer, keep):
        slotted = method == b"POST" and path in GEN_PATHS
        key = self.affinity_key(path, headers, body) if self.affinity and slotted else None
        work = self.estimate_work(body) if slotted and body else 0
        fwd = headers.get(b"x-forwarded-for")
        head = [k + b": " + v for k, v in raw if k.lower() not in HOP and k.lower() != b"x-forwarded-for"]
        head += [b"X-Forwarded-For: " + (fwd + b", " if fwd else b"") + peer.encode(),
                 b"Content-Length: %d" % len(body), b"Connection: close"]
        tail = b"\r\n".join(head) + b"\r\n\r\n"
        tried = set()
        while True:
            w, affine = await self.acquire(key, tried, work, slotted, proto)
            if w is None:
                await self.respond(writer, 503, {"error": {"message": "no Radiance worker available",
                                                           "type": "unavailable"}}, keep)
                return keep
            tried.add(w)
            uw, sent = None, [False]
            try:
                try:
                    ur, uw = await asyncio.wait_for(asyncio.open_connection(w.host, w.port, limit=READ), 3)
                except (OSError, asyncio.TimeoutError):
                    w.errors += 1
                    if w.mark(False, 1):
                        self.after_health_change()
                    continue
                w.total += 1
                w.affine += affine
                uw.writelines((b"%s %s HTTP/1.1\r\nHost: %s:%d\r\n" % (method, target, w.host.encode(), w.port),
                               tail, body))
                result = await self.relay(w, ur, writer, proto, method, keep, sent,
                                          busy_retry=self.retry_busy and len(tried) < len(self.workers))
                if result == "retry":
                    w.busy_retries += 1
                    continue
                return result
            except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError) as error:
                if isinstance(error, ClientGone) or proto.gone or writer.is_closing():
                    return False
                w.errors += 1
                log(f"worker {w.name}: {type(error).__name__} during relay")
                if sent[0]:  # part of the response is out: all we can do is cut it off
                    return False
                await self.respond(writer, 502, {"error": {"message": f"worker {w.name} failed: "
                                                           f"{type(error).__name__}", "type": "bad_gateway"}}, keep)
                return keep
            finally:
                if uw is not None:
                    uw.close()
                self.release(w, work)

    async def relay(self, w, ur, writer, proto, method, keep, sent, busy_retry):
        """Relay the worker's response; a client that goes away cancels it at once."""
        if proto.gone:
            raise ClientGone()
        task = asyncio.ensure_future(self._relay(w, ur, writer, method, keep, sent, busy_retry))
        proto.on_gone = task.cancel
        try:
            return await task
        except asyncio.CancelledError:
            if proto.gone and not asyncio.current_task().cancelling():
                raise ClientGone() from None
            raise
        finally:
            proto.on_gone = None
            if not task.done():
                task.cancel()

    async def _relay(self, w, ur, writer, method, keep, sent, busy_retry):
        head = await ur.readuntil(b"\r\n\r\n")
        w.last_ok = time.monotonic()
        lines = head[:-4].split(b"\r\n")
        status = int(lines[0].split()[1])
        if busy_retry and status in (429, 503):
            return "retry"
        hdrs, out = {}, [lines[0]]
        for line in lines[1:]:
            k, _, v = line.partition(b":")
            lk = k.strip().lower()
            hdrs[lk] = v.strip()
            if lk not in (b"connection", b"keep-alive"):
                out.append(line)
        chunked = b"chunked" in hdrs.get(b"transfer-encoding", b"").lower()
        length = hdrs.get(b"content-length")
        bodyless = method == b"HEAD" or status in (204, 304) or 100 <= status < 200
        if not (chunked or length is not None or bodyless):
            keep = False
        out.append(b"X-Gpu-Raid0-Worker: " + w.name.encode())
        out.append(b"Connection: keep-alive" if keep else b"Connection: close")
        out.append(b"\r\n")
        write = writer.write
        transport = writer.transport
        sent[0] = True
        write(b"\r\n".join(out))
        if bodyless:
            pass
        elif chunked:
            # Forward the bytes as they arrive (framing intact); parse only to find the end.
            frames = Chunks()
            while True:
                data = await ur.read(READ)
                if not data:
                    raise asyncio.IncompleteReadError(b"", None)
                end = frames.feed(data)
                if end >= 0:
                    write(data[:end])
                    break
                write(data)
                if transport.get_write_buffer_size() > HIGH_WATER:
                    await writer.drain()
                elif transport.is_closing():
                    raise ClientGone()
        elif length is not None:
            left = int(length)
            while left:
                data = await ur.read(min(left, READ))
                if not data:
                    raise asyncio.IncompleteReadError(b"", left)
                left -= len(data)
                write(data)
                if transport.get_write_buffer_size() > HIGH_WATER:
                    await writer.drain()
        else:
            while data := await ur.read(READ):
                write(data)
                if transport.get_write_buffer_size() > HIGH_WATER:
                    await writer.drain()
        w.last_ok = time.monotonic()
        await writer.drain()
        return keep


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", required=True, help="router JSON written by gpu-raid0")
    args = parser.parse_args()
    with open(args.config) as f:
        cfg = json.load(f)
    router = Router(cfg)
    await router.health_round()  # know who is up before the first request arrives
    loop = asyncio.get_running_loop()
    host, port = cfg.get("listen_host", "0.0.0.0"), int(cfg["listen_port"])
    server = await loop.create_server(lambda: ClientProtocol(router), host, port, backlog=1024)
    health = asyncio.ensure_future(router.health_loop())
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log(f"GPU-RAID0 router on {host}:{port} -> "
        + ", ".join(f"{w.name}@{w.port}/{w.slots if w.slots < 1 << 30 else '-'}" for w in router.workers))
    await stop.wait()
    health.cancel()
    server.close()
    log("router stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(130)
