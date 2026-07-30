#!/usr/bin/env python3
"""Serve the telemetry dashboard over HTTP from vs1.

Stdlib only -- no framework to install on the Pi, and nothing to break when the
OS updates.  The page is rendered fresh from the database per request (cached
briefly so a reload storm cannot hammer sqlite) and reloads itself on a timer,
so leaving a browser tab open on a phone gives you a live view.

  ./dashboard_server.py                    # 0.0.0.0:8080
  ./dashboard_server.py --port 8000 --refresh 20

Routes:
  /         dashboard
  /health   plain-text liveness, for checking without loading the whole page
"""

import argparse
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from plot_telemetry import render_html  # noqa: E402

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Cache:
    """Render at most every `ttl` seconds; concurrent requests share one build.

    Rendering walks the whole frame table, which is cheap now but grows.  A
    phone that reloads every 20 s plus a laptop doing the same should not mean
    two full renders every 20 s.
    """

    def __init__(self, ttl, build):
        self.ttl = ttl
        self.build = build
        self.lock = threading.Lock()
        self.at = 0.0
        self.val = None
        self.err = None

    def get(self):
        with self.lock:
            if self.val is None or time.time() - self.at > self.ttl:
                try:
                    self.val = self.build()
                    self.err = None
                except Exception as e:  # keep serving the last good page
                    self.err = e
                self.at = time.time()
            return self.val, self.err


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(HERE, "data", "rx.db"))
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--refresh", type=int, default=30,
                    help="seconds between browser self-reloads")
    ap.add_argument("--ttl", type=float, default=10.0,
                    help="minimum seconds between re-renders")
    ap.add_argument("--since", type=float, default=0,
                    help="minutes of history to plot (0 = everything)")
    ap.add_argument("--max-points", type=int, default=1200)
    ap.add_argument("--call", default="KD9PRC")
    args = ap.parse_args()

    cache = Cache(args.ttl, lambda: render_html(
        args.db, args.since, args.call, args.max_points,
        standalone=True, refresh=args.refresh))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            # The page is a live view; never let a proxy or the browser serve
            # a stale copy of it.
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/health":
                ok = os.path.exists(args.db)
                self._send(200 if ok else 503,
                           f"{'ok' if ok else 'no database'} "
                           f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n",
                           "text/plain; charset=utf-8")
                return
            if path != "/":
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return

            html, err = cache.get()
            if html is None:
                self._send(503, f"<pre>render failed: {err}</pre>")
                return
            if err:
                # Serve the last good render rather than an error page -- a
                # transient sqlite lock should not blank the dashboard.
                html = html.replace(
                    "</body>",
                    f"<div style='position:fixed;bottom:0;left:0;right:0;"
                    f"background:#d03b3b;color:#fff;font:12px system-ui;"
                    f"padding:6px 10px'>stale: last render failed "
                    f"({type(err).__name__})</div></body>")
            self._send(200, html)

        def log_message(self, fmt, *a):  # one tidy line, not two
            sys.stderr.write(f"{self.address_string()} {fmt % a}\n")

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"dashboard on http://{args.host}:{args.port}/ "
          f"(db {args.db}, refresh {args.refresh}s)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
