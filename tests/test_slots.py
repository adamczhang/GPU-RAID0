# New router checks. Needs: mock_old.py on 9101-9104 + router 9190 (router-test.json), and
# mock2.py 9121/9122 with 4 slots at 30 tok/s + router 9191 (router-test2.json, slots 4, queue on).
import http.client, json, socket, threading, time
H = "127.0.0.1"
OK = []


def check(name, cond, info=""):
    OK.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, info)


def req(port, body, conn=None, method="POST", path="/v1/chat/completions", hdr=None):
    c = conn or http.client.HTTPConnection(H, port, timeout=20)
    c.request(method, path, json.dumps(body) if body is not None else None, {"Content-Type": "application/json", **(hdr or {})})
    r = c.getresponse(); return r, r.read(), c


def stats(port):
    return json.loads(req(port, None, method="GET", path="/mock/stats")[1])


def rstat(port):
    return json.loads(req(port, None, method="GET", path="/router/status")[1])


# ---- edge cases on 9190 (old mock, unlimited slots)
r, d, c = req(9190, {"mode": "trailer", "messages": [{"role": "user", "content": "t"}]})
check("chunked + extensions + trailer relayed", d.count(b"data: t") == 3 and r.getheader("Connection") == "keep-alive", d[:40])
r2, d2, _ = req(9190, {"mode": "echo", "messages": [{"role": "user", "content": "e"}]}, conn=c)
check("keep-alive after trailer response", r2.status == 200 and b"len" in d2)
r, d, c = req(9190, {"mode": "close", "messages": [{"role": "user", "content": "c"}]})
check("close-delimited body", len(d) == 1600 and r.getheader("Connection") == "close", len(d))
r, d, c = req(9190, {"mode": "die", "messages": [{"role": "user", "content": "d"}]})
check("worker dies before head -> 502", r.status == 502, d[:80])
r2, d2, _ = req(9190, {"mode": "echo", "messages": [{"role": "user", "content": "e"}]}, conn=c)
check("client keep-alive survives the 502", r2.status == 200)
big = "w" * 500000
r, d, c = req(9190, {"mode": "echo", "messages": [{"role": "user", "content": big}]}, hdr={"X-Forwarded-For": "10.0.0.9"})
doc = json.loads(d)
check("500 KB request body forwarded", doc["len"] > 500000 and doc["xff"] == ["10.0.0.9, 127.0.0.1"], doc)
w1 = r.getheader("X-Gpu-Raid0-Worker")
ws = {req(9190, {"mode": "echo", "messages": [{"role": "user", "content": big}, {"role": "assistant", "content": "a"},
                                                 {"role": "user", "content": f"q{i}"}]})[0].getheader("X-Gpu-Raid0-Worker") for i in range(4)}
check("affinity on a 500 KB conversation", ws == {w1}, (w1, ws))
r, d, c = req(9190, {"mode": "big", "messages": [{"role": "user", "content": "b"}]})
r2, d2, _ = req(9190, {"mode": "echo", "messages": [{"role": "user", "content": "e"}]}, conn=c)
check("300 KB Content-Length response + keep-alive", len(d) == 300000 and r2.status == 200)
t = time.time(); r, d, _ = req(9190, None, method="GET", path="/health")
check("/health", r.status == 200 and json.loads(d)["workers_up"] >= 2)

# ---- slots + queue on 9191 (2 x 4 slots)
P = 9191


def stream(i, n, out, delay=0.0):
    """One streamed request; records (status, worker, data events, sent, finished, first event)."""
    time.sleep(delay)
    t0 = time.time()
    c = http.client.HTTPConnection(H, P, timeout=30)
    c.request("POST", "/v1/chat/completions", json.dumps({"stream": True, "mock_n": n, "max_tokens": n,
              "messages": [{"role": "user", "content": f"s{i} {t0}"}]}), {"Content-Type": "application/json"})
    r = c.getresponse(); first, count = None, 0
    for line in r:
        if line.startswith(b"data:"):
            count += 1
            first = first or time.time()
    out[i] = (r.status, r.getheader("X-Gpu-Raid0-Worker"), count, t0, time.time(), first)
    c.close()


m0 = [stats(9121)["requests"], stats(9122)["requests"]]
out = {}
ts = [threading.Thread(target=stream, args=(i, 30, out)) for i in range(8)]
[t.start() for t in ts]; time.sleep(0.3)
s1, s2, rs = stats(9121), stats(9122), rstat(P)
[t.join() for t in ts]
check("burst of 8 on 2x4 slots: 4 + 4, nothing queued in a mock",
      (s1["active"], s2["active"], s1["waiting"] + s2["waiting"]) == (4, 4, 0), (s1, s2))
check("burst all OK", len(out) == 8 and all(v[0] == 200 and v[2] >= 10 for v in out.values()))

out = {}
ts = [threading.Thread(target=stream, args=(i, 40, out, i * 0.03)) for i in range(16)]
[t.start() for t in ts]; time.sleep(0.6)
s1, s2, rs = stats(9121), stats(9122), rstat(P)
[t.join() for t in ts]
check("16 on 8 slots: router queues 8, mocks queue none", rs["queued"] >= 6 and s1["waiting"] + s2["waiting"] == 0,
      (rs["queued"], s1["waiting"], s2["waiting"]))
# FIFO = the queued half starts streaming in send order (first-event time, not finish time:
# finish times jitter by more than the 30 ms send gap).
order = [i for i, _ in sorted(out.items(), key=lambda kv: kv[1][5])]
check("queue is FIFO (later senders start later)", order[8:] == sorted(order[8:]) or sum(a > b for a, b in zip(order[8:], order[9:])) <= 1, order)
check("16 all OK", len(out) == 16 and all(v[0] == 200 for v in out.values()))

# client gone while queued: never reaches a worker
out = {}
ts = [threading.Thread(target=stream, args=(i, 60, out)) for i in range(8)]
[t.start() for t in ts]; time.sleep(0.3)
before = stats(9121)["requests"] + stats(9122)["requests"]
s = socket.create_connection((H, P)); b = json.dumps({"stream": True, "mock_n": 5, "messages": [{"role": "user", "content": "gone"}]}).encode()
s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(b) + b)
time.sleep(0.2); q1 = rstat(P)["queued"]; s.close(); time.sleep(0.1); q2 = rstat(P)["queued"]
t0 = time.time(); r, d, _ = req(P, None, method="GET", path="/v1/models"); tm = time.time() - t0
check("GET /v1/models while every slot is busy does not wait", r.status == 200 and tm < 0.2, round(tm, 3))
[t.join() for t in ts]; time.sleep(0.2)
after = stats(9121)["requests"] + stats(9122)["requests"]
check("client gone while queued: dequeued, never sent", (q1, q2) == (1, 0) and after == before, (q1, q2, before, after))

# client gone mid-stream: worker cancels
c0 = stats(9121)["cancelled"] + stats(9122)["cancelled"]
s = socket.create_connection((H, P)); b = json.dumps({"stream": True, "mock_n": 200, "messages": [{"role": "user", "content": "cut"}]}).encode()
s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(b) + b)
s.recv(4096); time.sleep(0.3); s.close(); time.sleep(0.5)
c1 = stats(9121)["cancelled"] + stats(9122)["cancelled"]
rs = rstat(P)
check("client gone mid-stream: worker request cancelled, slots back to 0", c1 == c0 + 1 and all(w["inflight"] == 0 for w in rs["workers"]),
      (c0, c1, [w["inflight"] for w in rs["workers"]]))
print(f"{sum(OK)}/{len(OK)} passed")
raise SystemExit(0 if all(OK) else 1)
