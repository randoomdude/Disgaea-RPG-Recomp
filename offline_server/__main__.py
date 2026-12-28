"""Run with python -m offline_server."""
import argparse
from contextlib import closing, contextmanager
from pathlib import Path
import random
import sqlite3

from .assets import AssetBridge
from .audio import AudioBridge
from .config import load_config
from .master import MasterData
from .rpc import AppContext
from .save import SaveStore
from .server import create_server


def server_parser():
    parser = argparse.ArgumentParser(description="Local offline summon server")
    parser.add_argument("--host", help="Bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="HTTP port (default 8765)")
    parser.add_argument("--master", type=Path, default=Path(".local/database/disgaea.sqlite3"))
    parser.add_argument("--save", type=Path, default=Path(".local/offline_server/save.sqlite3"))
    parser.add_argument("--config", type=Path, default=Path(".local/offline_server/server_config.json"))
    parser.add_argument("--assets", type=Path, help="Read-only assetbundle directory")
    parser.add_argument("--asset-cache", type=Path, help="Decoded PNG cache directory")
    return parser


@contextmanager
def running_server(args, cfg):
    with closing(MasterData(args.master)) as master, closing(SaveStore(args.save, cfg)) as save:
        ctx = AppContext(cfg, master, save, random.Random(cfg.gacha.seed), args.config)
        with save.tx() as (conn, delta):
            save.ensure_seeded(conn, delta, master)
        bridge = AssetBridge(args.assets, args.asset_cache, master)
        audio_bridge = AudioBridge(asset_root=bridge.asset_root, cache_dir=bridge.cache_dir / "audio",
                                   config=cfg.audio)
        with create_server(ctx, args.host, args.port, assets=bridge, audio=audio_bridge) as server:
            host, port = server.server_address
            base = f"http://{host}:{port}"
            print(f"Client     http://127.0.0.1:{port}/client\n"
                  f"Dashboard  http://127.0.0.1:{port}/admin\nPOST {base}/api/v1\nGET {base}/health",
                  flush=True)
            yield server


def main():
    parser = server_parser()
    args = parser.parse_args()
    try:
        cfg = load_config(args.config)
        with running_server(args, cfg) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        print("Server stopped.")
    except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()

