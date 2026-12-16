"""HTTP server: web console, webhooks, approval pages, and native kanban API."""

from __future__ import annotations

import html
import json
import logging
import math
import queue
import re
import sys
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import prompts
from console import render as render_console
from console.assets import resolve_static
from providers import BoardProvider
from settings_schema import RESTART_REQUIRED_KEYS
from tools import describe_access_tools
from ui_backend import (
    delete_all_task_dirs,
    delete_task_dir,
    get_pricing_overview,
    get_settings_meta,
    list_opencode_models,
    list_pricing_models,
    list_recent_logs,
    model_catalog_info,
    read_editable_settings,
    read_log_tail,
    task_dir_conflicts_active,
    update_config_file,
)
from version import VERSION

from belphegor import approvals, intake, jobs, overview, prompt_build, reports, runtime, workspace
from belphegor.web import attachment_preview

log = logging.getLogger("bridge")

# Raster images are the only types the browser can render safely without an
# opaque-origin sandbox; PDFs and plain text are also natively renderable.
_INLINE_RASTER_TYPES = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
}
_NATIVE_INLINE_TYPES = _INLINE_RASTER_TYPES | {"application/pdf", "text/plain"}

# Active content can run script, so it is only served inline inside an opaque
# origin (see _ATTACHMENT_SANDBOX_CSP); a forced download downgrades it to a
# neutral binary type instead.
_ACTIVE_CONTENT_TYPES = {
    "text/html",
    "application/xhtml+xml",
    "image/svg+xml",
}

# Inline HTML/SVG runs sandboxed without `allow-same-origin`: scripts and popups
# keep self-contained demos working, but the opaque origin has no cookies,
# localStorage, or same-origin access to the board's API. `allow-forms` is left
# out too, so the sandboxed document cannot submit credentialed forms.
_ATTACHMENT_SANDBOX_CSP = "sandbox allow-scripts allow-popups"

# SSE keep-alive cadence for the live transcript stream.
SSE_PING_SECONDS = 15.0

# Root-level icon probes browsers make on their own; alias them onto /static/.
ROOT_ICON_ALIASES = (
    "/favicon.ico",
    "/favicon.svg",
    "/apple-touch-icon.png",
    "/site.webmanifest",
)

# C0 controls plus DEL; never valid in an HTTP header value.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _content_disposition(disposition: str, filename: str) -> str:
    """Build a header-safe ``Content-Disposition`` value (RFC 6266 / RFC 5987).

    ``http.server`` encodes header values as latin-1, so stored filenames that
    contain characters outside latin-1 (an em dash, a multiplication sign)
    would make ``send_header`` raise and break the download. Emit an ASCII-only
    ``filename`` fallback for legacy clients plus an RFC 5987 ``filename*``
    parameter carrying the percent-encoded UTF-8 name.
    """
    name = _CONTROL_CHARS.sub("", str(filename or "")).strip()
    ascii_name = (
        unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").strip()
    )
    ascii_name = _CONTROL_CHARS.sub("", ascii_name)
    if not ascii_name or ascii_name in (".", "..") or ascii_name.startswith("."):
        # ASCII folding can erase the stem entirely ("—.png" folds to ".png"),
        # and a dot-file fallback helps nobody; keep the extension under a
        # plain name instead.
        last = name.rsplit("/", 1)[-1]
        ext = ""
        if "." in last:
            raw_ext = _CONTROL_CHARS.sub("", last.rsplit(".", 1)[1])
            folded_ext = (
                unicodedata.normalize("NFKD", raw_ext).encode("ascii", "ignore").decode("ascii")
            )
            if folded_ext:
                ext = f".{folded_ext}"
        ascii_name = f"attachment{ext}"
    escaped = ascii_name.replace("\\", "\\\\").replace('"', '\\"')
    encoded = urllib.parse.quote(name or ascii_name, safe="")
    return f'{disposition}; filename="{escaped}"; filename*=UTF-8\'\'{encoded}'


def _sse_frame(event: str, data: dict) -> bytes:
    """Serialize one Server-Sent Event frame."""
    payload = json.dumps(data, separators=(",", ":"), default=str)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


def transcript_stream_events(store, node_id: str, snapshot: dict, *, ping_interval: float = SSE_PING_SECONDS):
    """Yield SSE frames for one transcript node.

    Always starts with a ``snapshot`` frame. When *store* has no live session
    for *node_id* (or no store is installed) a ``done`` frame follows so the
    client can fall back to polling. Otherwise live ``entry`` frames are
    forwarded until the store announces ``done``. Idle streams emit ``: ping``
    comments every *ping_interval* seconds.

    The generator never holds a lock while waiting; the queue timeout drives
    both pings and (via write errors) disconnect detection.
    """
    yield _sse_frame("snapshot", snapshot)
    subscription = None
    if store is not None:
        try:
            subscription = store.subscribe(node_id)
        except Exception:  # noqa: BLE001 - degrade to polling on store failures
            log.warning("transcript stream: subscribe failed for %s", node_id, exc_info=True)
            subscription = None
    if subscription is None:
        yield _sse_frame("done", {"done": True})
        return
    try:
        while True:
            try:
                event = subscription.get(timeout=ping_interval)
            except queue.Empty:
                yield b": ping\n\n"
                continue
            except Exception:  # noqa: BLE001 - queue closed during shutdown
                log.debug("transcript stream: queue closed for %s", node_id, exc_info=True)
                return
            if not isinstance(event, dict):
                continue
            kind = str(event.get("type") or "")
            if kind == "done":
                yield _sse_frame("done", {"done": True})
                return
            if kind == "entry":
                entry = event.get("entry")
                if isinstance(entry, dict):
                    yield _sse_frame("entry", {"entry": entry})
    finally:
        try:
            store.unsubscribe(node_id, subscription)
        except Exception:  # noqa: BLE001 - cleanup must stay quiet
            log.debug("transcript stream: unsubscribe failed for %s", node_id, exc_info=True)


class DisconnectQuietHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that logs client disconnects instead of tracebacks.

    ``socketserver.BaseServer.handle_error`` prints a full traceback to stderr
    (framed by 40-dash separators) for any exception escaping a request
    handler. A browser that navigates away mid-response makes ``wfile`` writes
    raise ``BrokenPipeError``/``ConnectionResetError``; that is expected and
    must not look like a server fault. Timeouts stay noisy on purpose: no
    socket timeout is set here, so a ``TimeoutError`` can only mean an upstream
    stall, not a client walking away. Everything else is delegated unchanged.
    """

    _DISCONNECT_ERRORS = (
        BrokenPipeError,
        ConnectionResetError,
        ConnectionAbortedError,
    )

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, self._DISCONNECT_ERRORS):
            log.debug("client disconnected during request from %s", client_address)
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    def _send_bytes(self, status: int, data: bytes | str, content_type: str, cache_control: str | None = None):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, status: int, page: str):
        self._send_bytes(status, page, "text/html; charset=utf-8")

    def _access(self, method: str):
        if method == "POST":
            self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        try:
            status, page = approvals.handle_access_click(method, urllib.parse.urlsplit(self.path).query)
        except Exception as e:
            log.exception("access click failed")
            status, page = 500, approvals.access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _proceed(self, method: str):
        try:
            status, page = approvals.handle_proceed_click(method, urllib.parse.urlsplit(self.path).query)
        except Exception as e:
            log.exception("proceed click failed")
            status, page = 500, approvals.access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _setup(self, method: str):
        post_body = b""
        if method == "POST":
            post_body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        try:
            status, page = intake.handle_setup_click(method, urllib.parse.urlsplit(self.path).query, post_body)
        except Exception as e:
            log.exception("setup form failed")
            status, page = 500, approvals.access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _report(self, method: str):
        post_body = b""
        if method == "POST":
            post_body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        try:
            status, page = reports.handle_report_click(method, urllib.parse.urlsplit(self.path).query, post_body)
        except Exception as e:
            log.exception("report page failed")
            status, page = 500, approvals.access_page("Error", f"<p>{html.escape(str(e))}</p>")
        self._send_html(status, page)

    def _send_json(self, status: int, data: dict | list):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _kanban_error(self, exc: Exception):
        """Map native-board exceptions to JSON error responses."""
        if isinstance(exc, (KeyError, FileNotFoundError)):
            return self._send_json(404, {"error": str(exc) or exc.__class__.__name__})
        if isinstance(exc, ValueError):
            return self._send_json(400, {"error": str(exc)})
        log.exception("kanban request failed")
        return self._send_json(500, {"error": str(exc)})

    def _send_sse_headers(self):
        """Start an unbounded (no Content-Length) event-stream response."""
        # HTTP/1.1 keeps the connection semantics explicit; the body ends when
        # this handler returns and the socket closes.
        self.protocol_version = "HTTP/1.1"
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def _stream_transcript(self):
        """GET /api/kanban/transcript/stream - live transcript SSE."""
        parsed = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        card_id = (qs.get("card_id") or [""])[0].strip()
        node_id = (qs.get("node_id") or [""])[0].strip()
        if not card_id or not node_id:
            return self._send_json(400, {"error": "card_id and node_id are required"})
        try:
            after = max(0, int((qs.get("after") or ["0"])[0]))
        except ValueError:
            return self._send_json(400, {"error": "after must be an integer"})
        try:
            limit = max(1, min(500, int((qs.get("limit") or ["200"])[0])))
        except ValueError:
            return self._send_json(400, {"error": "limit must be an integer"})
        try:
            from belphegor import activity, kanban

            card_data = kanban.card(card_id) or {}
            session_id = card_data.get("session_id") or (card_data.get("card") or {}).get("session_id")
            snapshot = activity.read_transcript(
                card_id,
                node_id,
                runtime.AGENT.name,
                after=after,
                limit=limit,
                task_id=card_id,
                session_id=session_id,
            )
        except Exception as e:  # noqa: BLE001 - surface as JSON before streaming
            return self._kanban_error(e)
        events = transcript_stream_events(activity.live_store(), node_id, snapshot)
        try:
            self._send_sse_headers()
            for chunk in events:
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            # Client navigated away, aborted the fetch, or the socket closed.
            log.debug("transcript stream: client disconnected for %s", node_id)
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                close()
            self.close_connection = True

    def _send_attachment(
        self,
        data: bytes,
        content_type: str,
        filename: str,
        *,
        inline: bool = False,
        sandbox: bool = False,
        cache_control: str | None = None,
    ):
        """Send attachment bytes.

        ``inline=True`` serves raster images, PDFs and plain text inline. With
        ``sandbox=True`` the real MIME type is kept (active HTML/SVG) and the
        response carries ``_ATTACHMENT_SANDBOX_CSP`` so it runs in an opaque
        origin. Without ``sandbox`` active content is downgraded to a download,
        which is what the forced ``download=1`` path (and legacy callers) get.
        """
        if isinstance(data, str):
            data = data.encode("utf-8")
        safe_type = (content_type or "application/octet-stream").strip()
        lowered = safe_type.lower().split(";")[0].strip()
        if not sandbox and lowered in _ACTIVE_CONTENT_TYPES:
            safe_type = "application/octet-stream"
        is_renderable = sandbox or lowered in _NATIVE_INLINE_TYPES
        disposition = "inline" if inline and is_renderable else "attachment"
        self.send_response(200)
        self.send_header("Content-Type", safe_type)
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", _content_disposition(disposition, filename))
        self.send_header("X-Content-Type-Options", "nosniff")
        if sandbox:
            self.send_header("Content-Security-Policy", _ATTACHMENT_SANDBOX_CSP)
        self.end_headers()
        self.wfile.write(data)

    def _send_attachment_page(self, page: str, cache_control: str = "no-store"):
        """Send a generated attachment preview page (non-cacheable, nosniff)."""
        payload = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def _cross_origin_write(self) -> bool:
        """True when a write request carries a foreign ``Origin`` header.

        The bridge binds locally and does not require auth, so cross-origin
        browser writes are rejected by comparing the Origin host:port with the
        request Host header. Requests without an Origin header (curl, agents)
        are allowed.
        """
        origin = self.headers.get("Origin")
        if not origin:
            return False
        host_header = self.headers.get("Host", "").strip()
        try:
            origin_parts = urllib.parse.urlsplit(origin)
            target = host_header if "//" in host_header else f"//{host_header}"
            host_parts = urllib.parse.urlsplit(target)
        except ValueError:
            return True
        if not origin_parts.scheme or not origin_parts.hostname:
            return True
        default_port = 443 if origin_parts.scheme == "https" else 80
        origin_port = origin_parts.port if origin_parts.port is not None else default_port
        host_port = host_parts.port if host_parts.port is not None else default_port
        return (origin_parts.hostname.lower(), origin_port) != (
            (host_parts.hostname or "").lower(),
            host_port,
        )

    def _read_json_body(self, limit: int = 1024 * 1024):
        """Read a bounded JSON request body (1 MiB by default)."""
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            raise ValueError("Invalid Content-Length header")
        if length < 0:
            raise ValueError("Invalid Content-Length header")
        if length > limit:
            raise ValueError(f"Request body too large (limit {limit} bytes)")
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as e:
            raise ValueError(f"Invalid JSON body: {e}")
        return data

    def _redirect_to_kanban(self):
        """Send a 302 to the native board UI (the app entry point)."""
        self.send_response(302)
        self.send_header("Location", "/kanban")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _entry_point_redirect(self) -> bool:
        """Send `/` and the legacy `/ui` alias to the board; return True when handled."""
        if urllib.parse.urlsplit(self.path).path in ("/", "/ui"):
            self._redirect_to_kanban()
            return True
        return False

    def _legacy_board_redirect(self) -> bool:
        """Send old `/board` URLs to the native kanban UI; return True when handled."""
        path = urllib.parse.urlsplit(self.path).path
        if path == "/board" or path.startswith("/board/"):
            self._redirect_to_kanban()
            return True
        return False

    def _not_found(self):
        self.send_response(404)
        self.end_headers()

    def do_PUT(self):
        return self._not_found()

    def do_PATCH(self):
        return self._not_found()

    def do_DELETE(self):
        return self._not_found()

    def do_HEAD(self):
        return self._not_found()

    def do_OPTIONS(self):
        return self._not_found()

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if self._entry_point_redirect():
            return
        if self._legacy_board_redirect():
            return
        if path.startswith("/static/"):
            status, content_type, content = resolve_static(path)
            return self._send_bytes(status, content, content_type, cache_control="no-cache")
        if path in ROOT_ICON_ALIASES:
            status, content_type, content = resolve_static("/static" + path)
            return self._send_bytes(status, content, content_type, cache_control="no-cache")
        if path == "/boards":
            return self._send_html(200, render_console("boards"))
        if path == "/tools":
            return self._send_html(200, render_console("tools"))
        if path == "/tasks":
            return self._send_html(200, render_console("tasks"))
        if path == "/settings":
            return self._send_html(200, render_console("settings"))
        if path == "/prompts":
            return self._send_html(200, render_console("prompts"))
        if path == "/logs":
            return self._send_html(200, render_console("logs"))
        if path == "/kanban":
            return self._send_html(200, render_console("kanban"))
        if self.path.startswith("/access?"):
            return self._access("GET")
        if self.path.startswith("/proceed?"):
            return self._proceed("GET")
        if self.path.startswith("/setup?"):
            return self._setup("GET")
        if self.path.startswith("/report?"):
            return self._report("GET")
        if path == "/health":
            return self._send_json(
                200,
                {"ok": True, "board": runtime.BOARD.name, "agent": runtime.AGENT.name, "version": VERSION},
            )
        if path == "/api/status":
            settings = read_editable_settings(runtime.CONFIG_FILE_PATH, runtime.ENV)
            return self._send_json(
                200,
                {
                    "ok": True,
                    "board": runtime.BOARD.name,
                    "agent": runtime.AGENT.name,
                    "version": VERSION,
                    "trigger_label": runtime.TRIGGER_LABEL,
                    "max_concurrent": runtime.MAX_CONCURRENT,
                    "run_timeout": runtime.RUN_TIMEOUT,
                    "shutting_down": runtime.SHUTDOWN.is_set(),
                    "uptime_sec": max(0, int(time.time() - runtime.START_TIME)),
                    "active_jobs": runtime.active_jobs(),
                    "repos": sorted(workspace.discover_repos()),
                    "board_url": "/kanban",
                    "config_path": str(runtime.CONFIG_FILE_PATH),
                    "env_path": str(runtime.ENV_FILE_PATH),
                    "pricing": get_pricing_overview(runtime.ENV, settings),
                },
            )
        if path == "/api/boards":
            qs = urllib.parse.parse_qs(parsed.query)
            force_boards = (qs.get("force") or ["0"])[0] == "1"
            return self._send_json(200, overview.boards_overview(force=force_boards))
        if path == "/api/tasks":
            qs = urllib.parse.parse_qs(parsed.query)
            force_tasks = (qs.get("force") or ["0"])[0] == "1"
            return self._send_json(200, overview.tasks_overview(force=force_tasks))
        if path == "/api/tools":
            return self._send_json(200, describe_access_tools(runtime.ENV))
        if path == "/api/settings":
            return self._send_json(200, read_editable_settings(runtime.CONFIG_FILE_PATH, runtime.ENV))
        if path == "/api/settings/meta":
            return self._send_json(200, get_settings_meta(runtime.CONFIG_FILE_PATH, runtime.ENV))
        if path == "/api/models":
            qs = urllib.parse.parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            try:
                limit = max(1, min(2000, int((qs.get("limit") or ["2000"])[0])))
            except ValueError:
                limit = 2000
            return self._send_json(
                200,
                {
                    "models": list_pricing_models(runtime.ENV, query=q, limit=limit),
                    "opencode_models": list_opencode_models(runtime.ENV),
                    "catalogs": model_catalog_info(runtime.ENV),
                },
            )
        if path == "/api/prompts":
            return self._send_json(
                200,
                {
                    "path": str(prompts.store_path(runtime.ENV)),
                    "units": prompts.list_units(runtime.ENV),
                    "cards": prompts.list_cards(runtime.ENV),
                },
            )
        if path == "/api/prompts/preview":
            qs = urllib.parse.parse_qs(parsed.query)
            card_id = (qs.get("card_id") or [""])[0].strip() or None
            try:
                return self._send_json(200, prompt_build.preview_prompts(card_id))
            except Exception as e:
                log.exception("prompt preview failed")
                return self._send_json(400, {"error": str(e)})
        if path == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            sid = (qs.get("id") or [""])[0]
            if not sid:
                return self._send_json(200, {"recent_logs": list_recent_logs(runtime.LOGS_DIR)})
            try:
                tail = int((qs.get("tail") or ["200"])[0])
            except ValueError:
                tail = 200
            try:
                return self._send_json(200, read_log_tail(runtime.LOGS_DIR, sid, tail=tail))
            except FileNotFoundError as e:
                return self._send_json(404, {"error": str(e)})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/kanban/boards":
            try:
                from belphegor import kanban

                return self._send_json(200, kanban.boards())
            except Exception as e:
                return self._kanban_error(e)
        if path == "/api/kanban/board":
            qs = urllib.parse.parse_qs(parsed.query)
            board_id = (qs.get("board_id") or [""])[0].strip()
            if not board_id:
                return self._send_json(400, {"error": "board_id is required"})
            try:
                from belphegor import build_info, kanban

                payload = dict(kanban.board(board_id))
                # Identity of the served bundle; shallow-copied above so the
                # cached board snapshot never carries (or serves stale) build ids.
                payload["build_id"] = build_info.build_id()
                return self._send_json(200, payload)
            except Exception as e:
                return self._kanban_error(e)
        if path == "/api/kanban/card":
            qs = urllib.parse.parse_qs(parsed.query)
            card_id = (qs.get("card_id") or [""])[0].strip()
            if not card_id:
                return self._send_json(400, {"error": "card_id is required"})
            try:
                from belphegor import kanban

                return self._send_json(200, kanban.card(card_id))
            except Exception as e:
                return self._kanban_error(e)
        if path == "/api/kanban/activity":
            qs = urllib.parse.parse_qs(parsed.query)
            card_id = (qs.get("card_id") or [""])[0].strip()
            if not card_id:
                return self._send_json(400, {"error": "card_id is required"})
            try:
                from belphegor import activity, kanban

                card_data = kanban.card(card_id) or {}
                session_id = (card_data.get("session_id")
                              or (card_data.get("card") or {}).get("session_id"))
                # Even without a session tag, build_activity still returns the
                # card's run journal (session_id may be None), so keep the call.
                return self._send_json(
                    200,
                    activity.build_activity(
                        card_id, session_id, runtime.AGENT.name, task_id=card_id
                    ),
                )
            except Exception as e:
                return self._kanban_error(e)
        if path == "/api/kanban/transcript/stream":
            return self._stream_transcript()
        if path == "/api/kanban/transcript":
            qs = urllib.parse.parse_qs(parsed.query)
            card_id = (qs.get("card_id") or [""])[0].strip()
            node_id = (qs.get("node_id") or [""])[0].strip()
            if not card_id or not node_id:
                return self._send_json(400, {"error": "card_id and node_id are required"})
            try:
                after = max(0, int((qs.get("after") or ["0"])[0]))
            except ValueError:
                return self._send_json(400, {"error": "after must be an integer"})
            try:
                limit = max(1, min(500, int((qs.get("limit") or ["2000"])[0])))
            except ValueError:
                return self._send_json(400, {"error": "limit must be an integer"})
            tail = (qs.get("tail") or ["0"])[0].strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            raw_updated_after = (qs.get("updated_after") or [None])[0]
            if raw_updated_after is None:
                updated_after = None
            else:
                try:
                    updated_after = int(raw_updated_after)
                except (TypeError, ValueError):
                    return self._send_json(
                        400, {"error": "updated_after must be a non-negative integer"}
                    )
                if updated_after < 0:
                    return self._send_json(
                        400, {"error": "updated_after must be a non-negative integer"}
                    )
            try:
                from belphegor import activity, kanban

                card_data = kanban.card(card_id) or {}
                session_id = (card_data.get("session_id")
                              or (card_data.get("card") or {}).get("session_id"))
                return self._send_json(
                    200,
                    activity.read_transcript(
                        card_id,
                        node_id,
                        runtime.AGENT.name,
                        after=after,
                        limit=limit,
                        task_id=card_id,
                        session_id=session_id,
                        tail=tail,
                        updated_after=updated_after,
                    ),
                )
            except Exception as e:
                return self._kanban_error(e)
        if path == "/api/kanban/attachment":
            # One smart endpoint. With no flag it serves the best inline
            # experience: natively renderable types inline, active content
            # inline under a sandbox CSP, text-ish types as a preview page, and
            # everything else as a preview page with a Download button.
            # ``download=1`` forces the classic attachment download. The legacy
            # ``inline=1`` (still appended to thumbnails/markdown images) is
            # accepted but no longer changes the outcome.
            qs = urllib.parse.parse_qs(parsed.query)
            attachment_id = (qs.get("id") or [""])[0].strip()
            download = (qs.get("download") or ["0"])[0].strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            if not attachment_id:
                return self._send_json(400, {"error": "id is required"})
            try:
                board = getattr(runtime, "BOARD", None)
                provider_loader = getattr(board, "attachment_bytes", None)
                if not callable(provider_loader) or (
                    getattr(type(board), "attachment_bytes", None)
                    is BoardProvider.attachment_bytes
                ):
                    return self._send_json(
                        501, {"error": "attachments are not supported by this board"}
                    )
                try:
                    result = provider_loader(
                        attachment_id, max_bytes=runtime.MAX_ATTACHMENT_BYTES
                    )
                except TypeError:
                    result = provider_loader(
                        attachment_id, runtime.MAX_ATTACHMENT_BYTES
                    )
                if not result:
                    return self._send_json(404, {"error": "attachment not found"})
                data, content_type, filename = result
            except Exception as e:
                return self._kanban_error(e)
            if isinstance(data, str):
                data = data.encode("utf-8")
            filename = filename or "attachment"
            base_type = (content_type or "").lower().split(";")[0].strip()
            if download:
                return self._send_attachment(
                    data, content_type, filename, inline=False
                )
            if base_type in _NATIVE_INLINE_TYPES:
                return self._send_attachment(
                    data, content_type, filename, inline=True
                )
            if base_type in _ACTIVE_CONTENT_TYPES:
                return self._send_attachment(
                    data, content_type, filename, inline=True, sandbox=True
                )
            download_url = "/api/kanban/attachment?" + urllib.parse.urlencode(
                {"id": attachment_id, "download": "1"}
            )
            text = None
            truncated = False
            if attachment_preview.is_text_preview_type(base_type):
                text, truncated = attachment_preview.preview_text(data)
            page = attachment_preview.render_preview_page(
                name=filename,
                mime=content_type or "application/octet-stream",
                size_bytes=len(data),
                download_url=download_url,
                text=text,
                truncated=truncated,
            )
            return self._send_attachment_page(page)
        if path == "/api/kanban/report":
            qs = urllib.parse.parse_qs(parsed.query)
            card_id = (qs.get("card_id") or [""])[0].strip()
            comment_id = (qs.get("comment_id") or [""])[0].strip()
            try:
                if comment_id:
                    report = reports.report_detail(card_id, comment_id)
                    return self._send_json(
                        200,
                        {
                            "report": report,
                            "url": reports.report_url(card_id, comment_id),
                        },
                    )
                return self._send_json(
                    200, {"report": reports.report_summary(card_id)}
                )
            except LookupError as e:
                return self._send_json(404, {"error": str(e)})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            except Exception as e:
                log.exception("kanban report failed")
                return self._send_json(500, {"error": str(e)})
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if self._legacy_board_redirect():
            return
        if self.path.startswith("/access?"):
            return self._access("POST")
        if self.path.startswith("/proceed?"):
            return self._proceed("POST")
        if self.path.startswith("/setup?"):
            return self._setup("POST")
        if self.path.startswith("/report?"):
            return self._report("POST")
        if path == "/api/settings":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body.decode("utf-8"))
                raw_settings = data.get("settings") if isinstance(data, dict) else None
                if not isinstance(raw_settings, dict):
                    raise ValueError("Expected JSON object with 'settings'")
                old_settings = read_editable_settings(runtime.CONFIG_FILE_PATH, runtime.ENV)
                updated = update_config_file(runtime.CONFIG_FILE_PATH, raw_settings)
                runtime.ENV.update(updated)
                changed = [
                    key for key, value in updated.items()
                    if old_settings.get(key, "") != value
                ]
                restart_set = set(RESTART_REQUIRED_KEYS)
                restart_keys = sorted(key for key in changed if key in restart_set)
                restarted = False
                if data.get("restart"):
                    runtime.request_service_action("restart")
                    restarted = True
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "updated": updated,
                        "restarting": restarted,
                        "restart_required": bool(restart_keys),
                        "restart_keys": restart_keys,
                    },
                )
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/prompts":
            try:
                data = self._read_json_body()
                if not isinstance(data, dict):
                    raise ValueError("Expected JSON object")
                unit_id = str(data.get("id") or "").strip()
                text = data.get("text")
                if not unit_id:
                    raise ValueError("id is required")
                if not isinstance(text, str):
                    raise ValueError("text must be a string")
                prompts.save_override(unit_id, text, env=runtime.ENV)
                return self._send_json(
                    200, {"ok": True, "unit": prompts.get_unit_payload(unit_id, runtime.ENV)}
                )
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/prompts/reset":
            try:
                data = self._read_json_body()
                if not isinstance(data, dict):
                    raise ValueError("Expected JSON object")
                if data.get("all") is True:
                    prompts.reset_all(runtime.ENV)
                else:
                    unit_id = str(data.get("id") or "").strip()
                    if not unit_id:
                        raise ValueError("id or all=true is required")
                    prompts.reset_override(unit_id, runtime.ENV)
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "path": str(prompts.store_path(runtime.ENV)),
                        "units": prompts.list_units(runtime.ENV),
                        "cards": prompts.list_cards(runtime.ENV),
                    },
                )
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/prompts/card":
            try:
                data = self._read_json_body()
                if not isinstance(data, dict):
                    raise ValueError("Expected JSON object")
                card_id = str(data.get("card_id") or "").strip()
                text = data.get("text")
                if not card_id:
                    raise ValueError("card_id is required")
                if not isinstance(text, str):
                    raise ValueError("text must be a string")
                prompts.set_card_extra(card_id, text, env=runtime.ENV)
                return self._send_json(200, {"ok": True, "cards": prompts.list_cards(runtime.ENV)})
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/boards":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body.decode("utf-8") or "{}")
                result = overview.create_board_workspace(
                    str(data.get("name") or ""),
                    data.get("git_url"),
                    str(data.get("mode") or "worktree"),
                )
                return self._send_json(200, {"ok": True, **result})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            except Exception as e:
                log.exception("create board failed")
                return self._send_json(500, {"error": str(e)})
        if path == "/api/service":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body.decode("utf-8"))
                action = str((data or {}).get("action") or "").strip().lower()
                msg = runtime.request_service_action(action)
                return self._send_json(200, {"ok": True, "message": msg})
            except Exception as e:
                return self._send_json(400, {"error": str(e)})
        if path == "/api/tasks/delete":
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                data = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                return self._send_json(400, {"error": "Invalid JSON body"})
            if not isinstance(data, dict):
                return self._send_json(400, {"error": "Expected JSON object"})
            active = runtime.active_jobs()
            try:
                if data.get("all") is True:
                    if active:
                        ids = ", ".join(sorted(active))
                        return self._send_json(
                            409,
                            {"error": f"Refusing to delete all task dirs while {len(active)} run(s) are active: {ids}"},
                        )
                    result = delete_all_task_dirs(runtime.TASKS_ROOT)
                else:
                    name = str(data.get("name") or "").strip()
                    if task_dir_conflicts_active(name, active):
                        return self._send_json(
                            409,
                            {"error": f"Refusing to delete {name!r}: this task directory is owned by an active run"},
                        )
                    result = delete_task_dir(runtime.TASKS_ROOT, name)
                overview.invalidate_tasks_cache()
                return self._send_json(
                    200, {"ok": True, **result, "tasks_overview": overview.tasks_overview(force=True)}
                )
            except FileNotFoundError as e:
                return self._send_json(404, {"error": str(e)})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            except OSError as e:
                return self._send_json(400, {"error": str(e)})
            except Exception as e:
                log.exception("delete task dir failed")
                return self._send_json(500, {"error": str(e)})
        if path == "/api/kanban/report":
            if self._cross_origin_write():
                return self._send_json(403, {"error": "cross-origin writes are not allowed"})
            try:
                data = self._read_json_body()
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            if not isinstance(data, dict):
                return self._send_json(400, {"error": "Expected JSON object"})
            try:
                card_id = str(data.get("card_id") or "").strip()
                comment_id = str(data.get("comment_id") or "").strip()
                action = str(data.get("action") or "").strip()
                report = reports.report_detail(card_id, comment_id)
                form = reports.build_qa_form(
                    action, data.get("answers"), data.get("reply_text")
                )
                status, message = reports.apply_report_action(
                    report, action, form, still_open=report["still_open"]
                )
                if status == 409:
                    return self._send_json(409, {"error": message})
                return self._send_json(200, {"ok": True, "flash": message})
            except LookupError as e:
                return self._send_json(404, {"error": str(e)})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            except Exception as e:
                log.exception("kanban report action failed")
                return self._send_json(500, {"error": str(e)})
        if path == "/api/kanban/access":
            if self._cross_origin_write():
                return self._send_json(403, {"error": "cross-origin writes are not allowed"})
            try:
                data = self._read_json_body()
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            if not isinstance(data, dict):
                return self._send_json(400, {"error": "Expected JSON object"})
            try:
                card_id = reports.validate_id(data.get("card_id") or "", "card_id")
                comment_id = reports.validate_id(
                    data.get("comment_id") or "", "comment_id"
                )
                action = str(data.get("action") or "").strip()
                items = data.get("items")
                if items is not None and not isinstance(items, list):
                    raise ValueError("items must be a list")
                status, message = approvals.decide_access(
                    card_id, comment_id, action, items
                )
                if status == 200:
                    return self._send_json(200, {"ok": True, "flash": message})
                return self._send_json(status, {"error": message})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            except Exception as e:
                log.exception("kanban access action failed")
                return self._send_json(500, {"error": str(e)})
        if path == "/api/kanban/attachments":
            if self._cross_origin_write():
                return self._send_json(403, {"error": "cross-origin writes are not allowed"})
            qs = urllib.parse.parse_qs(parsed.query)
            card_id = (qs.get("card_id") or [""])[0].strip()
            name = (qs.get("name") or [""])[0].strip()
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._send_json(400, {"error": "Invalid Content-Length header"})
            if length < 0:
                return self._send_json(400, {"error": "Invalid Content-Length header"})
            if length > runtime.MAX_ATTACHMENT_BYTES:
                return self._send_json(
                    413,
                    {
                        "error": (
                            "attachment exceeds the maximum allowed size "
                            f"({runtime.MAX_ATTACHMENT_BYTES} bytes)"
                        )
                    },
                )
            data = self.rfile.read(length) if length else b""
            if not card_id or not name or not data:
                return self._send_json(
                    400, {"error": "card_id, name and file data are required"}
                )
            try:
                from belphegor import kanban

                attachment = kanban.upload_attachment(
                    card_id,
                    name,
                    data,
                    self.headers.get("Content-Type") or "",
                )
            except Exception as e:
                return self._kanban_error(e)
            return self._send_json(200, {"ok": True, "attachment": attachment})
        if path == "/api/kanban/pr-sync":
            if self._cross_origin_write():
                return self._send_json(403, {"error": "cross-origin writes are not allowed"})
            try:
                data = self._read_json_body()
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            if not isinstance(data, dict):
                return self._send_json(400, {"error": "Expected JSON object"})
            try:
                card_id = reports.validate_id(
                    str(data.get("card_id") or data.get("task_id") or ""), "card_id"
                )
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            try:
                from belphegor import pr_links

                try:
                    task = runtime.BOARD.get_task(card_id)
                except Exception:
                    task = None
                if task is None:
                    return self._send_json(404, {"error": "card not found"})
                cwd, repo_ctx, _warning = workspace.preview_workspace(task)
                links = pr_links.sync_pr_links(
                    card_id, repo_ctx=repo_ctx, cwd=cwd, force=True
                )
                state = pr_links.load_pr_link_state(card_id)
                # Only non-secret metadata is returned; tokens never leave the
                # process and gh errors are already redacted by pr_links.
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "card_id": card_id,
                        "links": links,
                        "pr_sync": {
                            "last_checked_at": state.get("last_checked_at"),
                            "last_error": state.get("last_error"),
                        },
                    },
                )
            except Exception:
                log.exception("kanban PR sync failed")
                return self._send_json(500, {"error": "PR sync failed"})
        if path in (
            "/api/kanban/cards",
            "/api/kanban/delete",
            "/api/kanban/edit",
            "/api/kanban/labels",
            "/api/kanban/move",
            "/api/kanban/links",
            "/api/kanban/audit",
            "/api/kanban/comments",
            "/api/kanban/interrupt",
            "/api/kanban/stop",
            "/api/kanban/reset-session",
        ):
            if self._cross_origin_write():
                return self._send_json(403, {"error": "cross-origin writes are not allowed"})
            try:
                data = self._read_json_body()
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            if not isinstance(data, dict):
                return self._send_json(400, {"error": "Expected JSON object"})
            try:
                from belphegor import kanban

                if path == "/api/kanban/cards":
                    board_id = str(data.get("board_id") or "").strip()
                    list_id = str(data.get("list_id") or "").strip()
                    title = str(data.get("title") or "").strip()
                    if not board_id or not list_id or not title:
                        raise ValueError("board_id, list_id and title are required")
                    labels = data.get("labels")
                    if labels is not None and not isinstance(labels, list):
                        raise ValueError("labels must be a list")
                    result = kanban.create_card(
                        board_id=board_id,
                        list_id=list_id,
                        title=title,
                        description=str(data.get("description") or ""),
                        labels=labels,
                    )
                elif path == "/api/kanban/edit":
                    card_id = str(data.get("card_id") or "").strip()
                    if not card_id:
                        raise ValueError("card_id is required")
                    fields: dict[str, str] = {}
                    for name in ("title", "description"):
                        if name not in data:
                            continue
                        value = data[name]
                        # ``bool`` is not a ``str``, so explicit ``isinstance``
                        # rejects booleans (and numbers/null) with a clear error.
                        if not isinstance(value, str):
                            raise ValueError(f"{name} must be a string")
                        fields[name] = value
                    if not fields:
                        raise ValueError("title or description is required")
                    result = kanban.edit_card(card_id, **fields)
                    if not isinstance(result, dict):
                        result = {}
                    return self._send_json(200, {"ok": True, **result})
                elif path == "/api/kanban/delete":
                    card_id = str(data.get("card_id") or "").strip()
                    if not card_id:
                        raise ValueError("card_id is required")
                    try:
                        result = kanban.delete_card(card_id)
                    except kanban.CardBusy as exc:
                        return self._send_json(409, {"error": str(exc)})
                    except KeyError:
                        return self._send_json(
                            404, {"error": f"card {card_id} not found"}
                        )
                elif path == "/api/kanban/reset-session":
                    card_id = str(data.get("card_id") or "").strip()
                    if not card_id:
                        raise ValueError("card_id is required")
                    try:
                        result = kanban.reset_session(card_id)
                    except kanban.CardBusy as exc:
                        return self._send_json(409, {"error": str(exc)})
                    except KeyError:
                        return self._send_json(
                            404, {"error": f"card {card_id} not found"}
                        )
                elif path == "/api/kanban/labels":
                    action = str(data.get("action") or "add").strip().lower()
                    if action in ("edit", "delete"):
                        label_id = str(data.get("label_id") or "").strip()
                        if not label_id:
                            raise ValueError("label_id is required")
                        if action == "delete":
                            kanban.delete_label(label_id)
                            return self._send_json(
                                200, {"ok": True, "deleted": label_id}
                            )
                        fields: dict[str, str] = {}
                        for name in ("title", "color"):
                            if name not in data:
                                continue
                            value = data[name]
                            if not isinstance(value, str):
                                raise ValueError(f"{name} must be a string")
                            fields[name] = value
                        if not fields:
                            raise ValueError("title or color is required")
                        return self._send_json(
                            200,
                            {"ok": True, "label": kanban.edit_label(label_id, **fields)},
                        )
                    card_id = str(data.get("card_id") or "").strip()
                    title = str(data.get("title") or "").strip()
                    if action not in ("add", "remove"):
                        raise ValueError("action must be 'add' or 'remove'")
                    if action == "add":
                        color = data.get("color")
                        if color is not None and not isinstance(color, str):
                            raise ValueError("color must be a string")
                        result = kanban.add_label(card_id, title, color)
                    else:
                        result = kanban.remove_label(card_id, title)
                elif path == "/api/kanban/move":
                    card_id = str(data.get("card_id") or "").strip()
                    list_id = str(data.get("list_id") or "").strip()
                    if not card_id or not list_id:
                        raise ValueError("card_id and list_id are required")
                    position = data.get("position")
                    if position is None:
                        result = kanban.move_card(card_id, list_id)
                    else:
                        if isinstance(position, bool) or not isinstance(
                            position, (int, float)
                        ):
                            raise ValueError(
                                "position must be a finite non-negative number"
                            )
                        try:
                            position = float(position)
                        except (OverflowError, ValueError):
                            raise ValueError(
                                "position must be a finite non-negative number"
                            )
                        if not math.isfinite(position) or position < 0:
                            raise ValueError(
                                "position must be a finite non-negative number"
                            )
                        result = kanban.move_card(card_id, list_id, position)
                elif path == "/api/kanban/audit":
                    card_id = str(data.get("card_id") or "").strip()
                    if not card_id:
                        raise ValueError("card_id is required")
                    result = kanban.request_audit(card_id)
                elif path == "/api/kanban/comments":
                    card_id = str(data.get("card_id") or "").strip()
                    text = str(data.get("text") or "").strip()
                    if not card_id or not text:
                        raise ValueError("card_id and text are required")
                    result = kanban.comment(card_id, text)
                elif path == "/api/kanban/links":
                    card_id = data.get("card_id")
                    blocker_id = data.get("blocker_id")
                    action = data.get("action")
                    if (
                        not isinstance(card_id, str)
                        or not card_id.strip()
                        or not isinstance(blocker_id, str)
                        or not blocker_id.strip()
                        or not isinstance(action, str)
                        or action.strip().lower() not in ("add", "remove")
                    ):
                        return self._send_json(400, {"error": "invalid request"})
                    card_id = card_id.strip()
                    blocker_id = blocker_id.strip()
                    try:
                        if action.strip().lower() == "add":
                            result = kanban.add_link(card_id, blocker_id)
                        else:
                            result = kanban.remove_link(card_id, blocker_id)
                    except ValueError as exc:
                        message = str(exc)
                        if message == "unknown card":
                            return self._send_json(404, {"error": message})
                        if message in ("cycle", "self link", "cross board"):
                            return self._send_json(409, {"error": message})
                        raise
                    return self._send_json(
                        200, {"ok": True, "card": result.get("card") or result}
                    )
                else:
                    # ``/api/kanban/interrupt`` and the legacy stop endpoint
                    # share one service call: text steers a fresh run, no text
                    # stops the run (or the queued item) for good.
                    card_id = str(data.get("card_id") or "").strip()
                    if not card_id:
                        raise ValueError("card_id is required")
                    text = data.get("text")
                    if text is not None and not isinstance(text, str):
                        raise ValueError("text must be a string")
                    if path == "/api/kanban/stop":
                        # A stop route never steers: ignore any supplied text.
                        text = None
                    try:
                        result = kanban.interrupt(card_id, text)
                    except kanban.NoLiveRun as exc:
                        return self._send_json(
                            409,
                            {"error": str(exc) or "no live run for this card"},
                        )
                payload = {"ok": True}
                if path == "/api/kanban/cards" and isinstance(result, dict):
                    payload["card"] = result
                elif isinstance(result, dict):
                    payload.update(result)
                elif result is not None:
                    payload["result"] = result
                return self._send_json(200, payload)
            except Exception as e:
                return self._kanban_error(e)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        headers_lower = {k.lower(): v for k, v in self.headers.items()}
        try:
            event = runtime.BOARD.parse_webhook(headers_lower, body)
        except PermissionError:
            self.send_response(401)
            self.end_headers()
            return
        except Exception:
            log.exception("failed to parse webhook")
            self.send_response(400)
            self.end_headers()
            return

        if runtime.SHUTDOWN.is_set():
            self.send_response(503)
            self.end_headers()
            return

        self.send_response(200)
        self.end_headers()

        if event is None:
            return
        log.info("event %s task %s", event.event_type, event.task_id)
        if event.event_type == "task.comment.created" and event.comment:
            if runtime.BOARD.is_from_bot(event.comment, event.doer_username):
                return
        from belphegor import kanban

        kanban.invalidate()
        jobs.enqueue(event.task_id)

    def log_message(self, *args):
        pass
