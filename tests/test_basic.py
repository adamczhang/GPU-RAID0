import json, http.client, time, threading, socket, collections
H, P = "127.0.0.1", 9190
def post(body, conn=None, hdr=None):
    c = conn or http.client.HTTPConnection(H, P, timeout=10)
    c.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json", **(hdr or {})})
    r = c.getresponse(); data = r.read(); return r.status, r.getheader("X-Gpu-Raid0-Worker"), data
# 1 affinity: same conversation, growing turns -> same worker
conv = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello conv 7"}]
ws = set()
for t in range(5):
    s, w, _ = post({"model": "m", "messages": conv}); ws.add(w); conv += [{"role": "assistant", "content": f"a{t}"}, {"role": "user", "content": f"q{t}"}]
print("1 affinity same worker across 5 turns:", ws)
# 2 different conversations spread
cnt = collections.Counter(post({"model": "m", "messages": [{"role": "user", "content": f"conv {i}"}]})[1] for i in range(40))
print("2 spread over 40 convs:", dict(cnt))
# 3 keep-alive: 20 requests on one connection
c = http.client.HTTPConnection(H, P, timeout=10); ok = sum(post({"messages": [{"role": "user", "content": str(i)}]}, c)[0] == 200 for i in range(20)); print("3 keep-alive 20/20:", ok)
# 4 streaming chunk timing
c = http.client.HTTPConnection(H, P, timeout=10); t0 = time.time()
c.request("POST", "/v1/chat/completions", json.dumps({"stream": True, "n": 10, "delay": 0.05, "messages": [{"role": "user", "content": "s"}]}), {"Content-Type": "application/json"})
r = c.getresponse(); arr = []
while True:
    line = r.fp.readline()
    if not line: break
    if line.startswith(b"data:"): arr.append(round(time.time() - t0, 2))
    if len(arr) == 10: break
print("4 stream arrival times (expect ~0.05 apart):", arr); c.close()
# 5 sustained concurrency: 64 parallel streams, counts per worker
res = collections.Counter(); lock = threading.Lock()
def one(i):
    s, w, d = post({"stream": True, "n": 20, "delay": 0.01, "messages": [{"role": "user", "content": f"x{i}"}]})
    with lock: res[(s, w, d.count(b"data:"))] += 1
ts = [threading.Thread(target=one, args=(i,)) for i in range(64)]; t0 = time.time(); [t.start() for t in ts]; [t.join() for t in ts]
print(f"5 64 parallel streams in {time.time()-t0:.2f}s:", dict(res))
# 6 client disconnect mid stream -> upstream cancelled
s = socket.create_connection((H, P)); b = json.dumps({"stream": True, "n": 200, "delay": 0.02, "messages": [{"role": "user", "content": "cancel me"}]}).encode()
s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(b) + b); s.recv(4096); time.sleep(0.2); s.close(); time.sleep(1.0)
# 7 X-Session-Id header affinity
print("7 header affinity:", {post({"messages": [{"role": "user", "content": f"r{i}"}]}, hdr={"X-Session-Id": "abc"})[1] for i in range(6)})
c = http.client.HTTPConnection(H, P); c.request("GET", "/v1/models"); r = c.getresponse(); print("8 GET /v1/models:", r.status, r.read())
c.request("GET", "/router/status"); print("9", json.loads(c.getresponse().read())["workers"])
