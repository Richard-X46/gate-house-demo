"""Fail-then-succeed webhook receiver for integration tests (stdlib only).

Usage: python3 tests/wh_receiver.py PORT OUTFILE [FAILS=2] [MODE=ok|redirect|sleepN]
Responds 500 to the first FAILS POSTs, then 200. MODE=redirect answers 302 to
TARGET (2nd line of OUTFILE if present, else /hook on same port) to prove the
sender never follows redirects. MODE=sleepN sleeps N seconds then answers 200
to prove the sender's timeout. Appends one JSON line per request:
{"headers": {...}, "body": "<raw>"}.
"""
import json
import sys
import time as _time
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = int(sys.argv[1])
OUT = sys.argv[2]
FAILS = int(sys.argv[3]) if len(sys.argv) > 3 else 2
MODE = sys.argv[4] if len(sys.argv) > 4 else "ok"
count = {"n": 0}


def _target():
    try:
        with open(OUT) as f:
            first = f.readline().strip()
            if first.startswith("TARGET="):
                return first[len("TARGET="):]
    except Exception:
        pass
    return f"http://127.0.0.1:{PORT}/hook"


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        if MODE == "redirect":
            self.send_response(302)
            self.send_header("Location", _target())
            self.end_headers()
            return
        if MODE.startswith("sleep"):
            _time.sleep(int(MODE[len("sleep"):]))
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


print(f"receiver on :{PORT}, failing first {FAILS}, mode={MODE}", flush=True)
HTTPServer(("0.0.0.0", PORT), H).serve_forever()
