#!/usr/bin/env python3
"""
Robot web control - runs on the Raspberry Pi next to the robot controller.

Serves the control page and forwards movement commands to the robot controller
(robot/robot_server.py, default 127.0.0.1:5000).
Anyone on the same network can open  http://<pi-ip>:8080

Usage:
    python3 app.py
    python3 app.py --robot 192.168.1.50 --robot-port 5000 --port 8080
"""

import argparse
import json
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROBOT_TIMEOUT_S = 1.0


def load_page():
    with open(os.path.join(HERE, "static", "index.html"), "rb") as f:
        return f.read()


def make_handler(robot_url):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj).encode())

        def _forward(self, method, path, payload=None):
            req = urllib.request.Request(
                robot_url + path,
                data=payload,
                method=method,
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=ROBOT_TIMEOUT_S) as resp:
                    self._send(resp.status, resp.read())
            except urllib.error.HTTPError as e:
                self._send(e.code, e.read())
            except (urllib.error.URLError, OSError):
                self._json(502, {"error": "robot unreachable"})

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, load_page(), "text/html; charset=utf-8")
            elif self.path == "/api/status":
                self._forward("GET", "/status")
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/api/move":
                return self._json(404, {"error": "not found"})
            length = int(self.headers.get("Content-Length", 0))
            self._forward("POST", "/move", self.rfile.read(length))

        def log_message(self, fmt, *args):
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser(description="Robot web control")
    ap.add_argument("--robot", default="127.0.0.1", help="host of the robot controller")
    ap.add_argument("--robot-port", type=int, default=5000)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()

    robot_url = f"http://{args.robot}:{args.robot_port}"
    server = ThreadingHTTPServer((args.host, args.port), make_handler(robot_url))
    print(f"Web control on http://{args.host}:{args.port}  ->  robot at {robot_url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
