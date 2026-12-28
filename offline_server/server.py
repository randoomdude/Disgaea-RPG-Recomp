"""Threaded HTTP transport for a single offline player."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import logging
import math
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from . import __version__
from .admin import handle_admin
from .assets import AssetBridge
from .client_api import handle_client_api
from .rpc import (AppContext, ApiError, Codec, PlainJsonCodec, make_success_envelope,
                  make_error_envelope)

_MAX_BODY = 10 * 1024 * 1024
_CLIENT = Path(__file__).resolve().parent.parent / "client"
_STATIC = {"index.html": "text/html; charset=utf-8", "styles.css": "text/css; charset=utf-8",
           "app.js": "text/javascript; charset=utf-8"}


def create_server(ctx: AppContext, host: str | None = None, port: int | None = None,
                  codec: Codec | None = None, assets: AssetBridge | None = None) -> ThreadingHTTPServer:
    wire = codec or PlainJsonCodec()
    bridge = AssetBridge(master=ctx.master) if assets is None else assets

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, format, *args):
            logging.debug(format, *args)

        def _send(self, status, content_type, payload, headers: dict[str, str] | None = None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if status != 304:
                self.send_header("Content-Length", str(len(payload)))
            for key, value in {"Cache-Control": "no-store", **(headers or {})}.items():
                self.send_header(key, value)
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _client(self, url):
            if not self._check_loopback_origin():
                return self._json(403, {"error": "Loopback origin only"})
            if url.path.startswith("/client/api/"):
                return self._send(*handle_client_api(ctx, bridge, self.command, url.path,
                                                     parse_qs(url.query)))
            if url.path.startswith("/assets/"):
                if self.command != "GET":
                    return self._json(405, {"error": "GET required"})
                status, mime, data, headers = bridge.handle_asset(
                    url.path, self.headers.get("If-None-Match"))
                return self._send(status, mime, data, {**headers, "X-Content-Type-Options": "nosniff"})
            name = "index.html" if url.path in ("/client", "/client/") else url.path[8:]
            if name in _STATIC:
                if self.command != "GET":
                    return self._json(405, {"error": "GET required"})
                try:
                    file = (_CLIENT / name).resolve()
                    if file.is_relative_to(_CLIENT.resolve()) and file.is_file():
                        return self._send(200, _STATIC[name], file.read_bytes())
                except (OSError, RuntimeError):
                    pass
            return self._json(404, {"error": "Unknown file"})

        def _json(self, status, data):
            payload, mime = PlainJsonCodec().encode(data)
            self._send(status, mime, payload)

        def _check_loopback_origin(self):
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            return (ip_address(self.client_address[0]).is_loopback
                    and host.split(":")[0].lower() in ("127.0.0.1", "localhost")
                    and (not origin or origin == "http://" + host))

        def _valid_req_id(self, req_id):
            if req_id is None or type(req_id) in (str, int):
                if type(req_id) is str:
                    try:
                        req_id.encode("utf-8")
                    except UnicodeEncodeError:
                        return False
                return True
            return type(req_id) is float and math.isfinite(req_id)

        def _rpc(self, body):
            req_id, method, params = None, "", {}
            status, error = 400, None
            with ctx.lock:
                try:
                    request = wire.decode(body)
                    status = 200
                    candidate_id = request.get("id")
                    if not self._valid_req_id(candidate_id):
                        raise ApiError(-32600, 400, "Invalid request id")
                    req_id = candidate_id
                    if not isinstance(request.get("method"), str):
                        raise ApiError(-32600, 400, "Expected method name")
                    method, params = request["method"], request.get("params", {})
                    from .handlers import dispatch
                    result = dispatch(ctx, method, params)
                    response = make_success_envelope(req_id, result)
                except ApiError as exc:
                    error = exc
                except (OverflowError, RecursionError, ValueError):
                    error = ApiError(400, 400, "Invalid request")
                except Exception:
                    logging.exception("RPC failed")
                    error = ApiError(500, 500, "Internal server error")
                try:
                    ctx.save.log_request(method, req_id, params, error is None,
                                         error.code if error else None)
                except Exception:
                    logging.exception("Request log failed")
                if error:
                    response = make_error_envelope(req_id, error)
                payload, mime = wire.encode(response)
            self._send(status, mime, payload)

        def _route(self):
            url = urlsplit(self.path)
            rpc = self.command == "POST" and url.path == "/api/v1"
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = -1
            if length < 0 or length > _MAX_BODY or "Transfer-Encoding" in self.headers:
                status = 413 if length > _MAX_BODY else 400
                if rpc:
                    try:
                        ctx.save.log_request("", None, {}, False, status)
                    except Exception:
                        logging.exception("Request log failed")
                return self._json(status, {"error": "Invalid body size or transfer encoding"})
            body = self.rfile.read(length)
            if url.path == "/client" or url.path.startswith(("/client/", "/assets/")):
                return self._client(url)
            if rpc:
                if not self._check_loopback_origin():
                    return self._json(403, {"error": "Loopback origin only"})
                return self._rpc(body)
            if url.path == "/health" and self.command == "GET":
                return self._json(200, dict(ok=True, app="disgaea-offline-server", version=__version__,
                                  gachas=len(ctx.master.gachas), characters=len(ctx.master.characters)))
            if url.path == "/admin" or url.path.startswith("/admin/"):
                if not self._check_loopback_origin():
                    return self._json(403, {"error": "Local dashboard only"})
                with ctx.lock:
                    reply = handle_admin(ctx, self.command, url.path, parse_qs(url.query), body)
                return self._send(*reply)
            self._json(404, {"error": "Unknown route"})

        def do_GET(self):
            try:
                self._route()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass
            except Exception:
                logging.exception("HTTP request failed")
                self._json(500, {"error": "Internal server error"})

        do_POST = do_GET
        do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_GET

    address = (ctx.config.server.host if host is None else host,
               ctx.config.server.port if port is None else port)
    server = ThreadingHTTPServer(address, Handler)
    server.daemon_threads = False  # Drain requests before closing the SQLite handles.
    return server

