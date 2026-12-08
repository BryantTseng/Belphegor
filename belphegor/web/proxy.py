"""Bearer-token auth proxy for containerized providers (extracted from bridge.py)."""

from __future__ import annotations

import http.client
import logging
import ssl
from http.server import BaseHTTPRequestHandler

from providers import is_valid_proxy_token

from belphegor import runtime


log = logging.getLogger("bridge.web.proxy")

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    _ctx = ssl.create_default_context(cafile=runtime.ENV.get("SSL_CERT_FILE") or None)

    def _proxy(self):
        auth = self.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ").strip() or self.headers.get("x-api-key", "")
        if not is_valid_proxy_token(token) or not runtime.CLAUDE_OAUTH_TOKEN:
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower()
            not in ("host", "authorization", "x-api-key", "content-length", "connection", "proxy-connection")
        }
        headers["Authorization"] = f"Bearer {runtime.CLAUDE_OAUTH_TOKEN}"
        conn = http.client.HTTPSConnection(runtime.UPSTREAM, context=self._ctx, timeout=600)
        try:
            conn.request(self.command, self.path, body=body or None, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while chunk := resp.read1(65536):
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # Client (Claude in the container) went away mid-stream: the socket is
                # already gone, so there is nothing left to send and `finally` closes
                # the upstream connection. Returning quietly keeps the traceback out
                # of the journal. Other OSErrors (upstream read faults, TLS errors)
                # keep propagating so they still surface as real failures.
                # The response is truncated (no terminal 0\r\n\r\n), so the
                # keep-alive connection must not be reused.
                self.close_connection = True
                log.debug("auth proxy: client disconnected mid-stream")
                return
        finally:
            conn.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _proxy

    def log_message(self, *args):
        pass
