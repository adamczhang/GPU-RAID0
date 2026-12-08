# BetterBench-faithful concurrency driver (copy of runner.concurrency_sweep + client.stream_chat_sync:
# ThreadPoolExecutor(level) + asyncio.Semaphore(level) + to_thread(http.client, new connection per
# request, iterate dechunked lines, json.loads each), plus mock timestamps for latency.
#   drive.py router  PORT       R C [--rpid PID] [--mocks 9101,...] [--tag name]
#   drive.py direct  P1,P2,...  R C [--mocks ...]   (C/len(P) streams on each port, R/len(P) requests each)
import argparse, asyncio, http.client, json, os, random, statistics as stt, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.environ.get("GPU_RAID0_BETTERBENCH",
                                  os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../BetterBench")))
from betterbench.corpus import load_corpus, nonce, with_nonce  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("mode"); ap.add_argument("ports"); ap.add_argument("R", type=int); ap.add_argument("C", type=int)
ap.add_argument("--rpid", type=int); ap.add_argument("--mocks", default="9111,9112,9113,9114")
ap.add_argument("--rport", type=int); ap.add_argument("--tag", default=""); ap.add_argument("--slots", type=int, default=64)
a = ap.parse_args()
ports = [int(p) for p in a.ports.split(",")]
mocks = [int(p) for p in a.mocks.split(",")]
flat = [p for ps in load_corpus().values() for p in ps]


def stream(port, p, rng, i=0):
    msgs = with_nonce(p.messages, nonce(rng))
    payload = {"model": "qwen4-35b", "messages": msgs, "max_tokens": p.max_tokens, "temperature": 0.7,
               "top_p": 0.95, "stream": True, "stream_options": {"include_usage": True}, "top_k": 20,
               "mock_n": max(8, int(p.max_tokens * random.Random(i).uniform(0.3, 1.0)))}  # same tokens every run
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=600)
    rec = {"ok": False, "start": time.monotonic(), "lat": [], "worker": None}
    t0 = time.perf_counter(); m0 = time.monotonic()
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps(payload),
                     {"Content-Type": "application/json", "Accept": "text/event-stream"})
        resp = conn.getresponse()
        rec["worker"] = resp.getheader("X-Gpu-Raid0-Worker")
        if resp.status != 200:
            rec["error"] = f"HTTP {resp.status}"; return rec
        first = None
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            obj = json.loads(data)
            now = time.monotonic()
            if obj.get("usage"):
                rec["comp"] = obj["usage"]["completion_tokens"]
            ch = obj.get("choices") or []
            if ch and ((ch[0].get("delta") or {}).get("content") or (ch[0].get("delta") or {}).get("reasoning_content")):
                rec["chunks"] = rec.get("chunks", 0) + 1
                if "ts" in obj:
                    rec["lat"].append(now - obj["ts"])
                if first is None:
                    first = time.perf_counter(); rec["ttft"] = first - t0
                    if "arr" in obj:
                        rec["reqpath"] = obj["arr"] - m0
        rec["ok"] = True; rec["end"] = time.monotonic()
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{type(e).__name__}: {e}"
    finally:
        conn.close()
    return rec


samples, stop = [], threading.Event()


def sampler():
    conns = {p: http.client.HTTPConnection("127.0.0.1", p, timeout=5) for p in mocks}
    rc = http.client.HTTPConnection("127.0.0.1", a.rport, timeout=5) if a.rport else None
    while not stop.is_set():
        t = time.monotonic(); row = {"t": t, "m": []}
        for p, c in conns.items():
            c.request("GET", "/mock/stats"); row["m"].append(json.loads(c.getresponse().read()))
        if rc:
            rc.request("GET", "/router/status"); row["r"] = json.loads(rc.getresponse().read())
        samples.append(row)
        time.sleep(0.2)


async def run():
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=a.C))
    rng = random.Random(1)
    recs = []
    n = len(ports)
    groups = [(ports[0], a.C, range(a.R))] if a.mode == "router" else [(p, a.C // n, range(k, a.R, n)) for k, p in enumerate(ports)]

    async def group(port, c, idx):
        sem = asyncio.Semaphore(c)

        async def worker(i):
            async with sem:
                recs.append(await asyncio.to_thread(stream, port, flat[i % len(flat)], rng, i))
        await asyncio.gather(*(worker(i) for i in idx))
    t0 = time.perf_counter()
    await asyncio.gather(*(group(*g) for g in groups))
    return recs, time.perf_counter() - t0


def cpu(pid):
    f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
    return (int(f[11]) + int(f[12])) / os.sysconf("SC_CLK_TCK")


def pct(xs, q):
    xs = sorted(xs); return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


th = threading.Thread(target=sampler, daemon=True); th.start()
c0 = cpu(a.rpid) if a.rpid else None
recs, wall = asyncio.run(run())
c1 = cpu(a.rpid) if a.rpid else None
stop.set(); th.join()
ok = [r for r in recs if r["ok"]]
comp = sum(r.get("comp", 0) for r in ok)
lat = [x for r in ok for x in r["lat"]]
last_start = max(r["start"] for r in recs)
t_begin = min(r["start"] for r in recs)
# steady window: from when 95% of C slots are busy until the last request starts
steady = [s for s in samples if s["t"] <= last_start]
busy = (lambda s: sum(w["inflight"] for w in s["r"]["workers"])) if a.rport else (lambda s: sum(m["active"] for m in s["m"]))
first_full = next((s["t"] for s in steady if busy(s) >= 0.95 * min(a.C, a.slots * 4)), None)
steady = [s for s in steady if first_full and s["t"] >= first_full]
act = [[s["m"][i]["active"] for s in steady] for i in range(len(mocks))]
idle_ws, imb = 0.0, 0
for s in steady:
    waiting = sum(m["waiting"] for m in s["m"]) + (s.get("r", {}).get("queued", 0))
    idle = sum(max(0, a.slots - m["active"]) for m in s["m"])
    if waiting and idle:
        idle_ws += min(idle, waiting) * 0.2
    if any(m["waiting"] for m in s["m"]) and any(m["active"] < a.slots for m in s["m"]):
        imb += 1
out = {
    "tag": a.tag, "mode": a.mode, "R": a.R, "C": a.C, "ok": len(ok), "errors": sorted({r.get("error") for r in recs if not r["ok"]})[:3],
    "wall_s": round(wall, 2), "aggregate_tps": round(comp / wall, 1), "chunks_per_s": round(sum(r.get("chunks", 0) for r in ok) / wall),
    "ttft_ms_med": round(stt.median(r["ttft"] for r in ok) * 1e3, 2), "ttft_ms_p90": round(pct([r["ttft"] for r in ok], .9) * 1e3, 2),
    "reqpath_ms_med": round(stt.median([r["reqpath"] for r in ok if "reqpath" in r] or [0]) * 1e3, 3), "reqpath_ms_p99": round(pct([r["reqpath"] for r in ok if "reqpath" in r], .99) * 1e3, 3),
    "chunk_lat_ms_med": round(stt.median(lat or [0]) * 1e3, 3), "chunk_lat_ms_p99": round(pct(lat, .99) * 1e3, 3),
    "steady_s": round(len(steady) * 0.2, 1),
    "worker_active_mean": [round(stt.mean(x), 1) if x else None for x in act],
    "worker_active_min": [min(x) if x else None for x in act],
    "mock_waiting_max": [max((s["m"][i]["waiting"] for s in steady), default=0) for i in range(len(mocks))],
    "router_queued_max": max((s.get("r", {}).get("queued", 0) for s in steady), default=0),
    "idle_slot_s_while_waiting": round(idle_ws, 1), "imbalanced_samples": imb, "samples": len(steady),
}
if a.rport and steady:
    names = [w["name"] for w in steady[0]["r"]["workers"]]
    out["router_inflight_mean"] = {n: round(stt.mean(s["r"]["workers"][i]["inflight"] for s in steady), 1) for i, n in enumerate(names)}
    out["router_inflight_min"] = {n: min(s["r"]["workers"][i]["inflight"] for s in steady) for i, n in enumerate(names)}
    from collections import Counter
    out["per_worker_requests"] = dict(Counter(r["worker"] for r in recs))
if c0 is not None:
    out["router_cpu_pct"] = round((c1 - c0) / wall * 100, 1)
    out["router_cpu_us_per_chunk"] = round((c1 - c0) / max(1, len(lat)) * 1e6, 1)
print(json.dumps(out))
