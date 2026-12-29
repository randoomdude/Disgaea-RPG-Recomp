"""Handler registry and dispatch."""
from __future__ import annotations

from typing import Callable

from ..rpc import ApiError, AppContext
from . import battle, boot, deck, endgame, equipment, gacha, home, present, roster, story, stubs, town

Handler = Callable[[AppContext, dict], dict]


def build_registry() -> dict[str, Handler]:
    registry: dict[str, Handler] = dict(stubs.build_stubs())
    for module in (boot, home, gacha, roster, present, deck, equipment, story, battle, town, endgame):
        registry.update(module.HANDLERS)
    # Generic pulls: never override a specialized handler.
    for method, handler in home.PULL_HANDLERS.items():
        registry.setdefault(method, handler)
    return registry


_REGISTRY: dict[str, Handler] | None = None


def dispatch(ctx: AppContext, method: str, params: dict) -> dict:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = build_registry()
    handler = _REGISTRY.get(method)
    if handler is None:
        raise ApiError(404, 404, f"method not implemented: {method}", 0)
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ApiError(400, 400, "params must be an object")
    try:
        return handler(ctx, params)
    except ValueError as exc:
        raise ApiError(400, 400, str(exc)) from exc
