"""Single-player stubs (blueprint section 5). debug/* is deliberately unregistered."""
from __future__ import annotations

from ..rpc import ApiError, AppContext

# endpoint -> empty result payload
EMPTY: dict[str, object] = {
    "ad/view": {}, "ad/reward_bp": {}, "ad/reward_gate_limit": {}, "ad/reward_liqueur": {},
    "ad/reward_present": {}, "adjust/add": {}, "stone_return/current": {}, "log/stones": {},
    "information/index": {"informations": []}, "information/popup": {"informations": []},
    "information/show": {}, "webcast/index": {"webcasts": []}, "webcast/show": {},
    "questionnaire/index": {"questionnaires": []}, "questionnaire/update": {},
    "battle/help_list": {"helps": []}, "friend/index": {"friends": []}, "friend/search": {"users": []},
    "arena/ranking": {"ranking": []}, "arena/home": {}, "arena/current": {},
    "event/ranking": {"ranking": []}, "character_fame/ranking": {"ranking": []},
    "other_home/index": {}, "shop/index": {}, "player/update_device_token": {},
}

CLOSED = (
    "inherit/get_code", "inherit/check", "inherit/exec_inherit", "inherit/cancel",
    "inherit/cancel_others", "inherit/conf_inherit", "friend/send_request", "friend/accept",
    "friend/deny", "friend/cancel", "friend/send_act", "friend/receive_act", "arena/start",
    "raid/start_special_stage", "serial_code/use",
)


def _empty(payload):
    def handler(ctx: AppContext, params: dict) -> dict:
        return dict(payload) if isinstance(payload, dict) else payload
    return handler


def _closed(ctx: AppContext, params: dict) -> dict:
    raise ApiError(403, 403, "feature unavailable offline", 0)


def build_stubs() -> dict:
    stubs = {method: _empty(payload) for method, payload in EMPTY.items()}
    stubs.update({method: _closed for method in CLOSED})
    return stubs
