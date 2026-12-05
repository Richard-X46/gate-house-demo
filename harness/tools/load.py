"""Generic concurrent HTTP smoker (stdlib only).

Usage: python3 harness/tools/load.py [N=50]  (hits localhost:8080/api/health)
"""
import concurrent.futures
import sys
import urllib.request

N = int(sys.argv[1]) if len(sys.argv) > 1 else 50


def hit(_):
    try:
        with urllib.request.urlopen("http://localhost:8080/api/health", timeout=5) as r:
            return r.status
    except Exception as e:
        return f"ERR {e}"


with concurrent.futures.ThreadPoolExecutor(max_workers=N) as ex:
    codes = list(ex.map(hit, range(N)))
ok = sum(1 for c in codes if c == 200)
print(f"{ok}/{N} x 200")
