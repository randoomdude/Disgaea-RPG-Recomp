"""Plain JSON transport and shared request context."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import json
from pathlib import Path
import random
import threading

from .config import ServerConfig
from .master import MasterData
from .save import SaveStore


class ApiError(Exception):
    def __init__(self, code: int, status: int, message: str, behavior: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.behavior = behavior


class Codec(ABC):
    @abstractmethod
    def decode(self, body: bytes) -> dict:
        ...

    @abstractmethod
    def encode(self, payload: dict) -> tuple[bytes, str]:
        ...


def _reject_nonfinite(token: str):
    raise ValueError(f"Non-finite JSON constant: {token}")


class PlainJsonCodec(Codec):
    def decode(self, body: bytes) -> dict:
        try:
            request = json.loads(body.decode("utf-8"), parse_constant=_reject_nonfinite)
        except ValueError as exc:
            raise ApiError(-32700, 400, "Invalid JSON") from exc
        if not isinstance(request, dict):
            raise ApiError(-32600, 400, "Expected JSON object")
        return request

    def encode(self, payload: dict) -> tuple[bytes, str]:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return body.encode("utf-8"), "application/json; charset=utf-8"


def make_success_envelope(req_id, result, update_t_data=None) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result, "update_t_data": update_t_data}


def make_error_envelope(req_id, err: ApiError) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": err.message,
            "api_error": {"code": err.code, "status": err.status,
                          "message": err.message, "behavior": err.behavior}}


@dataclass
class AppContext:
    config: ServerConfig
    master: MasterData
    save: SaveStore
    rng: random.Random
    config_path: Path | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)
