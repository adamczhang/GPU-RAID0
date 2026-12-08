# mock Radiance worker: /health, /v1/models, /v1/chat/completions (stream or not); port 9103 answers 429
import asyncio, json, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port = int(sys.argv[1]); cancelled = []
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self):
        b = json.dumps({"ok": port}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        n = int(self.headers["Content-Length"]); req = json.loads(self.rfile.read(n))
        if port == 9103:
            b = b'{"error":"busy"}'; self.send_response(429); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        mode = req.get("mode")
        if mode == "die":
            self.close_connection = True; self.connection.shutdown(2); return
        if mode == "close":
            self.send_response(200); self.send_header("Connection", "close"); self.end_headers()
            self.wfile.write(b"until-close-body" * 100); self.wfile.flush(); self.close_connection = True; return
        if mode == "trailer":
            self.send_response(200); self.send_header("Transfer-Encoding", "chunked"); self.send_header("Trailer", "X-T"); self.end_headers()
            for i in range(3):
                d = b"data: t%d\n\n" % i; self.wfile.write(b"%x;ext=1\r\n%s\r\n" % (len(d), d)); self.wfile.flush(); time.sleep(0.02)
            self.wfile.write(b"0\r\nX-T: done\r\n\r\n"); self.wfile.flush(); return
        if mode == "big":
            b = b"y" * 300000; self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        if mode == "echo":
            b = json.dumps({"port": port, "len": n, "xff": self.headers.get_all("X-Forwarded-For")}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        if req.get("stream"):
            pass
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
            try:
                for i in range(req.get("n", 5)):
                    d = f"data: {json.dumps({'port': port, 'i': i})}\n\n".encode()
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(d), d)); self.wfile.flush(); time.sleep(req.get("delay", 0.01))
                self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                print(f"{port} client cancelled at token {i}", flush=True)
        else:
            b = json.dumps({"port": port}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
