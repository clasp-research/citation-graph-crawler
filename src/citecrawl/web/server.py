"""Minimal local web server for citecrawl's browser pages (graph explorer for now).

Uses Python's built-in HTTP server, bound to 127.0.0.1 so it's only reachable
from this machine. Every request opens its own read-only database connection,
so the page always shows the current state of the project.
"""
from __future__ import annotations

import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from .. import db
from ..graph import build_graph

DATA_MARKER = "const EMBEDDED_DATA = null; /*__CITECRAWL_DATA__*/"


def page(name: str) -> str:
    return resources.files("citecrawl.web").joinpath(name).read_text(encoding="utf-8")


def standalone_graph_html(conn, hub_min: int = 3) -> str:
    """The graph page with its data embedded, viewable without a server."""
    data = json.dumps(build_graph(conn, hub_min), ensure_ascii=False)
    data = data.replace("</", "<\\/")  # never close the <script> tag early
    html = page("graph.html")
    assert DATA_MARKER in html
    return html.replace(DATA_MARKER, f"const EMBEDDED_DATA = {data};")


def make_handler(db_path: Path, hub_min: int):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: str, content_type: str) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802 (http.server naming)
            path = self.path.split("?", 1)[0]
            if path in ("/", "/graph"):
                self._send(200, page("graph.html"), "text/html; charset=utf-8")
            elif path == "/api/graph":
                conn = db.connect(db_path)
                try:
                    self._send(200, json.dumps(build_graph(conn, hub_min)), "application/json")
                finally:
                    conn.close()
            else:
                self._send(404, "Not found", "text/plain; charset=utf-8")

        def log_message(self, format, *args):  # keep the terminal quiet
            pass

    return Handler


def serve(db_path: Path, hub_min: int = 3, port: int = 0, open_browser: bool = True,
          on_ready=None) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(db_path, hub_min))
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    if on_ready:
        on_ready(url)
    if open_browser:
        threading.Timer(0.3, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
