"""Offline server configuration and validated partial updates."""
from dataclasses import asdict, dataclass, field
import json
import sys
from pathlib import Path


@dataclass
class PlayerConfig:
    start_free_stones: int = 999999
    start_paid_stones: int = 0
    start_hl: int = 999999999
    act_max: int = 99999
    caps: int = 9999
    deck_count: int = 10


@dataclass
class TutorialConfig:
    skip: bool = True
    initial_gacha_id: int = 2


@dataclass
class GachaConfig:
    mode: str = "unlimited"
    price_multiplier: float = 0.0
    ignore_open_close: bool = True
    ignore_limits: bool = True
    ignore_series_limits: bool = True
    all_gachas_available: bool = True
    rates: dict = field(default_factory=lambda: {
        "source": "master", "override_lot_weights": {}, "pickup_boost": 1.0,
    })
    pity: dict = field(default_factory=lambda: {
        "mode": "authentic", "hard_r4_every": 0, "soft_start": 0, "soft_step_permille": 0,
    })
    seed: int | None = None


@dataclass
class BattleConfig:
    mode: str = "trust_client"
    ap_cost: str = "free"
    exp_multiplier: float = 1.0
    hl_per_exp: int = 10
    drop_multiplier: float = 1.0
    interactive: bool = True


@dataclass
class AudioConfig:
    enabled: bool = True
    ffmpeg_path: str = ""
    decoder: str = "ffmpeg"
    format: str = "ogg"
    bgm_bitrate_kbps: int = 160
    sfx_bitrate_kbps: int = 96
    cache_max_mb: int = 2048
    streaming_assets: str = ""


@dataclass
class HttpConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    codec: str = "plain-json"


@dataclass
class VersionConfig:
    app_version: str = "4.6.4"
    database_version: str = "4.6.4"
    resource_version: str = "4.6.4"


def _merge(target, patch, prefix=""):
    if not isinstance(patch, dict):
        raise ValueError(f"Expected object for {prefix or 'config'}")
    for key, value in patch.items():
        if prefix == "gacha.rates.override_lot_weights.":
            key = str(key)
            if not key.isdecimal():
                raise ValueError("Expected numeric rarity")
            default = 0.0
        elif key in target:
            default = target[key]
        else:
            raise ValueError(f"Unknown config key {prefix}{key}")
        name = prefix + key
        if isinstance(default, dict):
            _merge(default, value, name + ".")
            continue
        if name == "gacha.seed" and value is None:
            target[key] = None
            continue
        if isinstance(default, float):
            if type(value) not in (int, float) or not 0 <= value <= sys.float_info.max:
                raise ValueError(name)
            value = float(value)
        elif type(default) is int or name == "gacha.seed":
            if type(value) is not int or value < 0:
                raise ValueError(name)
        elif type(value) is not type(default):
            raise ValueError(name)
        target[key] = value


@dataclass
class ServerConfig:
    player: PlayerConfig = field(default_factory=PlayerConfig)
    tutorial: TutorialConfig = field(default_factory=TutorialConfig)
    gacha: GachaConfig = field(default_factory=GachaConfig)
    server: HttpConfig = field(default_factory=HttpConfig)
    versions: VersionConfig = field(default_factory=VersionConfig)
    story: dict = field(default_factory=lambda: {"unlock_all": False})
    ads: dict = field(default_factory=lambda: {"grant_rewards_directly": False})
    battle: BattleConfig = field(default_factory=BattleConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ServerConfig":
        return cls().apply_patch(data)

    def apply_patch(self, patch: dict) -> "ServerConfig":
        data = self.to_dict()
        _merge(data, patch)
        audio = data["audio"]
        if audio["format"] not in ("ogg", "wav"):
            raise ValueError("audio.format")
        if audio["decoder"] != "ffmpeg":
            raise ValueError("audio.decoder")
        streaming = audio["streaming_assets"]
        if "\x00" in streaming or (streaming and not Path(streaming).is_absolute()):
            raise ValueError("audio.streaming_assets")
        for key in ("bgm_bitrate_kbps", "sfx_bitrate_kbps"):
            if not 16 <= audio[key] <= 512:
                raise ValueError("audio." + key)
        battle = data["battle"]
        if battle["mode"] not in ("trust_client", "authentic"):
            raise ValueError("battle.mode")
        if battle["ap_cost"] not in ("free", "authentic"):
            raise ValueError("battle.ap_cost")
        g = data["gacha"]
        if g["mode"] not in ("unlimited", "authentic"):
            raise ValueError("gacha.mode")
        if g["rates"]["source"] not in ("master", "override"):
            raise ValueError("gacha.rates.source")
        if g["pity"]["mode"] not in ("authentic", "hard", "soft"):
            raise ValueError("gacha.pity.mode")
        if data["server"]["port"] > 65535:
            raise ValueError("server.port")
        return ServerConfig(PlayerConfig(**data["player"]), TutorialConfig(**data["tutorial"]),
                            GachaConfig(**g), HttpConfig(**data["server"]),
                            VersionConfig(**data["versions"]), data["story"], data["ads"],
                            BattleConfig(**battle), AudioConfig(**audio))


def load_config(path: Path | None = None) -> ServerConfig:
    if path is None or not path.exists():
        return ServerConfig()
    return ServerConfig.from_dict(json.loads(path.read_text(encoding="utf-8-sig")))


def save_config(cfg: ServerConfig, path: Path) -> None:
    data = ServerConfig.from_dict(cfg.to_dict()).to_dict()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
