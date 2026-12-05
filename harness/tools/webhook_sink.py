"""Generic tiny webhook sink for manual delivery debugging (stdlib only).

Usage: python3 harness/tools/webhook_sink.py [PORT=9000]
Prints timestamp, headers, body of each POST.
"""
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 9000


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        print("TS:", self.headers.get("X-Gatehouse-Timestamp"))
        print("SIG:", self.headers.get("X-Gatehouse-Signature"))
        print("BODY:", self.rfile.read(n).decode()[:2000])
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


print(f"sink on :{PORT}")
HTTPServer(("0.0.0.0", PORT), H).serve_forever()
