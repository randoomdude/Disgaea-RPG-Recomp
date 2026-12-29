"""Start or reuse the offline server and open the client in an Edge app window."""
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import sqlite3
import subprocess
from threading import Thread
import webbrowser

from . import __version__
from .__main__ import running_server, server_parser
from .config import load_config

_PROFILE = Path(__file__).resolve().parent.parent / ".local" / "edge_app_profile"


def _healthy(port):
    conn = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(65536))
        return (isinstance(data, dict)
                and data.get("ok") is True
                and data.get("app") == "disgaea-offline-server"
                and data.get("version") == __version__
                and type(data.get("gachas")) is int
                and type(data.get("characters")) is int)
    except (OSError, HTTPException, ValueError):
        return False
    finally:
        conn.close()


def _open(port):
    url = f"http://127.0.0.1:{port}/client"
    for root in ("C:/Program Files (x86)", "C:/Program Files"):
        edge = Path(root) / "Microsoft/Edge/Application/msedge.exe"
        if edge.is_file():
            try:
                subprocess.Popen([str(edge), f"--app={url}", "--window-size=1360,860",
                                  f"--user-data-dir={_PROFILE}"])
                return
            except OSError:
                continue
    webbrowser.open(url)


def main():
    parser = server_parser()
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        cfg = load_config(args.config)
        port = cfg.server.port if args.port is None else args.port
        if port and _healthy(port):
            print(f"Reusing http://127.0.0.1:{port}/client")
            if not args.no_browser:
                _open(port)
            return
        with running_server(args, cfg) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                if not args.no_browser:
                    _open(server.server_port)
                print("Press Ctrl+C to stop the offline server.", flush=True)
                while thread.is_alive():
                    thread.join(0.5)
            finally:
                server.shutdown()
                thread.join()
    except KeyboardInterrupt:
        print("Server stopped.")
    except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
