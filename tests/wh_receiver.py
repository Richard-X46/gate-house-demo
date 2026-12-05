"""Fail-then-succeed webhook receiver for integration tests (stdlib only).

Usage: python3 tests/wh_receiver.py PORT OUTFILE [FAILS=2]
Responds 500 to the first FAILS POSTs, then 200. Appends one JSON line per
request: {"headers": {...}, "body": "<raw>"}.
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = int(sys.argv[1])
OUT = sys.argv[2]
FAILS = int(sys.argv[3]) if len(sys.argv) > 3 else 2
count = {"n": 0}


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n)
        count["n"] += 1
        with open(OUT, "a") as f:
            f.write(json.dumps({"headers": dict(self.headers), "body": raw.decode()}) + "\n")
        self.send_response(500 if count["n"] <= FAILS else 200)
        self.end_headers()
        self.wfile.write(b"ok" if count["n"] > FAILS else b"boom")

    def log_message(self, *a):
        pass


print(f"receiver on :{PORT}, failing first {FAILS}", flush=True)
HTTPServer(("0.0.0.0", PORT), H).serve_forever()
