"""Threaded HTTP transport for a single offline player."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import logging
import math
import re
import socket
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from . import __version__
from .admin import handle_admin
from .assets import AssetBridge
from .audio import AudioBridge
from .client_api import handle_client_api
from .rpc import (AppContext, ApiError, Codec, PlainJsonCodec, make_success_envelope,
                  make_error_envelope)

_MAX_BODY = 10 * 1024 * 1024
_CLIENT = Path(__file__).resolve().parent.parent / "client"
_STATIC = {"index.html": "text/html; charset=utf-8", "styles.css": "text/css; charset=utf-8",
           "app.js": "text/javascript; charset=utf-8",
           "audio.js": "text/javascript; charset=utf-8",
           "battle_sim.js": "text/javascript; charset=utf-8",
           "battle_effects.js": "text/javascript; charset=utf-8",
           "battle_ai.js": "text/javascript; charset=utf-8",
           "progression_ui.js": "text/javascript; charset=utf-8",
           "town_ui.js": "text/javascript; charset=utf-8",
           "endgame_ui.js": "text/javascript; charset=utf-8",
           "battle_ui.js": "text/javascript; charset=utf-8"}


def create_server(ctx: AppContext, host: str | None = None, port: int | None = None,
                  codec: Codec | None = None, assets: AssetBridge | None = None,
                  audio: AudioBridge | None = None) -> ThreadingHTTPServer:
    wire = codec or PlainJsonCodec()
    bridge = AssetBridge(master=ctx.master) if assets is None else assets
    audio_bridge = audio if audio is not None else AudioBridge(
        asset_root=bridge.asset_root, cache_dir=bridge.cache_dir / "audio", config=ctx.config.audio)

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, format, *args):
            logging.debug(format, *args)

        def _send(self, status, content_type, payload, headers: dict[str, str] | None = None):
            fields = {"Content-Type": content_type, **(headers or {})}
            if any(re.search(r"[\r\n\x00]", part) for pair in fields.items() for part in pair):
                raise ValueError("Unsafe response header")
            self.send_response(status)
            supplied = {key.lower() for key in headers or {}}
            if "content-type" not in supplied:
                self.send_header("Content-Type", content_type)
            if status != 304 and "content-length" not in supplied:
                self.send_header("Content-Length", str(len(payload)))
            for key, value in {"Cache-Control": "no-store", **(headers or {})}.items():
                self.send_header(key, value)
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _client(self, url):
            if url.path.startswith("/client/api/"):
                query = parse_qs(url.query, keep_blank_values=url.path == "/client/api/battle/payload")
                return self._send(*handle_client_api(ctx, bridge, self.command, url.path, query,
                                                     audio=audio_bridge))
            if url.path.startswith("/assets/audio/"):
                path = url.path + ("?" + url.query if url.query else "")
                return self._send(*audio_bridge.handle(self.command, path, dict(self.headers)))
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

        def _reject_headers(self, status, message):
            self.close_connection = True
            self._json(status, {"error": message})
            # Windows can reset a socket closed with unread POST data. Send
            # the rejection first, then discard a bounded amount of input.
            try:
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(0.1)
                self.rfile.read1(65536)
            except OSError:
                pass

        def _check_loopback_origin(self):
            hosts = self.headers.get_all("Host", [])
            origins = self.headers.get_all("Origin", [])
            if len(hosts) != 1 or not ip_address(self.client_address[0]).is_loopback:
                return False
            host = hosts[0]
            match = re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::([0-9]{1,5}))?", host)
            if not match or (origins and origins != ["http://" + host]):
                return False
            port = match.group(1)
            if port is None:
                return True
            number = int(port)
            return 1 <= number <= 65535 and number == self.server.server_port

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
            if not self._check_loopback_origin():
                return self._reject_headers(403, "Loopback origin only")
            lengths = self.headers.get_all("Content-Length", ["0"])
            try:
                length = int(lengths[0]) if len(lengths) == 1 else -1
            except ValueError:
                length = -1
            if length < 0 or length > _MAX_BODY or "Transfer-Encoding" in self.headers:
                status = 413 if length > _MAX_BODY else 400
                if rpc:
                    try:
                        ctx.save.log_request("", None, {}, False, status)
                    except Exception:
                        logging.exception("Request log failed")
                return self._reject_headers(status, "Invalid body size or transfer encoding")
            body = self.rfile.read(length)
            if url.path == "/client" or url.path.startswith(("/client/", "/assets/")):
                return self._client(url)
            if rpc:
                return self._rpc(body)
            if url.path == "/health" and self.command == "GET":
                return self._json(200, dict(ok=True, app="disgaea-offline-server", version=__version__,
                                  gachas=len(ctx.master.gachas), characters=len(ctx.master.characters)))
            if url.path == "/admin" or url.path.startswith("/admin/"):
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

