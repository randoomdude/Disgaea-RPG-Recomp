"""Read-only bundle access with a separate, disposable PNG cache."""
from functools import cached_property
from hashlib import sha256
from html import escape
from io import BytesIO
import logging
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from threading import Lock

from .master import MasterData

_ROOT = Path.home() / "AppData/LocalLow/disgaearpg/DisgaeaRPG/assetbundle"
_CACHE = Path(__file__).resolve().parent.parent / ".local" / "asset_cache"
_ID = re.compile(r"[0-9]{1,12}")
_SLUG = re.compile(r"[A-Za-z0-9_-]{1,64}")
_PATHS = {
    "chara/illust": ("chara/illust/{}",),
    "chara/face": ("chara/face/{}",),
    "chara/command": ("chara/command/{}",),
    "gacha": ("gacha/top_banner/{}", "gacha/keyvisual/{}", "gacha/gacha_img/{}/bg"),
    "bg": ("story_bg/{}", "bg/{}"),
    "equipment": ("equipment_icon/{}",),
    "item": ("item_icon/normal/{}", "item_icon/small/{}"),
}
_PNG = b"\x89PNG\r\n\x1a\n"


class _UnsafePath(ValueError):
    pass


def _inside(root, relative):
    base = root.resolve()
    current = resolved = base
    for part in Path(relative).parts:
        current = current / part
        resolved = current.resolve()
        if not resolved.is_relative_to(base):
            raise _UnsafePath
    return resolved


def _is_link(entry):
    if os.name == "nt":
        attrs = entry.stat(follow_symlinks=False).st_file_attributes
        return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return entry.is_symlink()


def _banner_entry(entry, nested):
    """Return True for ordinary art, None for links needing full path validation."""
    if _is_link(entry):
        return None
    if not nested:
        return entry.is_file(follow_symlinks=False)
    if entry.is_dir(follow_symlinks=False):
        with os.scandir(entry.path) as children:
            for child in children:
                if child.name == "bg":
                    return None if _is_link(child) else child.is_file(follow_symlinks=False)
    return False


def _placeholder(label):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300">
    <radialGradient id="a"><stop stop-color="#532751"/><stop offset="1" stop-color="#151022"/></radialGradient>
    <path fill="url(#a)" d="M0 0h400v300H0z"/>
    <g stroke="#d6aa6b" fill="none" stroke-width="2">
    <path d="M30 10H370L390 30V270L370 290H30L10 270V30Z"/>
    <path d="M200 45L265 130L200 215L135 130Z" fill="#25172f"/>
    <path d="M200 72L212 118L252 130L212 142L200 188L188 142L148 130L188 118Z" fill="#ac426a"/>
    <path d="M135 130L60 90L90 132L76 135L146 157M265 130L340 90L310 132L324 135L254 157"/>
    </g><text x="200" y="255" text-anchor="middle" font-family="serif" font-size="19"
    fill="#ffe0aa">{escape(label)}</text></svg>""".encode()


class AssetBridge:
    def __init__(self, asset_root: Path | None = None, cache_dir: Path | None = None,
                 master: MasterData | None = None):
        self.asset_root = asset_root or _ROOT
        self.cache_dir = cache_dir or _CACHE
        self.master = master
        self._lock = Lock()

    @property
    def available(self) -> bool:
        return self.asset_root.is_dir()

    def _names(self, category, number):
        names = [number]
        if category == "gacha" and self.master is not None:
            slug = self.master.gachas.get(int(number), {}).get("resource_name")
            if isinstance(slug, str) and _SLUG.fullmatch(slug) and slug != number:
                names.insert(0, slug)
        return names

    def _bundles(self, category, number):
        for name in self._names(category, number):
            for pattern in _PATHS[category]:
                yield _inside(self.asset_root, "images/" + pattern.format(name))

    @cached_property
    def banner_ids(self):
        """Index ordinary directory entries once for bulk listing on Windows."""
        if not self.master or not self.available:
            return set()
        files, links = set(), set()
        for folder in ("top_banner", "keyvisual", "gacha_img"):
            try:
                directory = _inside(self.asset_root, "images/gacha/" + folder)
                with os.scandir(directory) as entries:
                    for entry in entries:
                        try:
                            exists = _banner_entry(entry, folder == "gacha_img")
                        except OSError:
                            continue
                        if exists is None:
                            links.add(entry.name)
                        elif exists:
                            files.add(entry.name)
            except (OSError, RuntimeError, _UnsafePath):
                continue
        result = set()
        for gid in self.master.gachas:
            names = self._names("gacha", str(gid))
            if files.intersection(names) or (links.intersection(names) and self.has_banner_art(gid)):
                result.add(gid)
        return result

    def has_banner_art(self, gacha_id: int) -> bool:
        number = str(gacha_id)
        try:
            return bool(_ID.fullmatch(number) and self.available and
                        any(p.is_file() for p in self._bundles("gacha", number)))
        except (OSError, RuntimeError, _UnsafePath):
            return False

    @staticmethod
    def _decode(bundle_path):
        import UnityPy

        objects = UnityPy.load(str(bundle_path)).objects
        for kind in ("Sprite", "Texture2D"):
            best = None
            for obj in objects:
                if obj.type.name != kind:
                    continue
                try:
                    image = obj.read().image
                    if min(image.size) and (best is None or image.width * image.height >
                                            best.width * best.height):
                        best = image
                except Exception:
                    logging.debug("Unreadable %s in %s", kind, bundle_path, exc_info=True)
            if best is not None:
                buf = BytesIO()
                best.convert("RGBA").save(buf, format="PNG")
                return buf.getvalue()
        return None

    @staticmethod
    def _store(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = NamedTemporaryFile(dir=path.parent, delete=False)
        name = Path(tmp.name)
        try:
            with tmp:
                tmp.write(data)
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)

    def _png(self, category, number):
        cache = _inside(self.cache_dir, f"{category}/{number}.png")
        if cache.is_relative_to(self.asset_root.resolve()):
            raise _UnsafePath
        if cache.is_file():
            data = cache.read_bytes()
            if data.startswith(_PNG):
                return data
        if self.available:
            for bundle in self._bundles(category, number):
                if not bundle.is_file():
                    continue
                try:
                    data = self._decode(bundle)
                except ImportError:
                    return None
                except Exception:
                    logging.debug("Could not decode %s", bundle, exc_info=True)
                    continue
                if data:
                    try:
                        self._store(cache, data)
                    except OSError:
                        logging.debug("Cannot cache %s", cache, exc_info=True)
                    return data
        return None

    def handle_asset(self, path: str, if_none_match: str | None = None
                     ) -> tuple[int, str, bytes, dict[str, str]]:
        error = ("text/plain; charset=utf-8", b"", {"Cache-Control": "no-store"})
        if any(token in path for token in ("..", "\\", "%", "\x00")):
            return 400, *error
        category, _, filename = path.removeprefix("/assets/").rpartition("/")
        if not path.startswith("/assets/") or category not in _PATHS or not filename.endswith(".png"):
            return 404, *error
        number = filename[:-4]
        if not _ID.fullmatch(number):
            return 400, *error
        try:
            with self._lock:
                data = self._png(category, number)
        except (_UnsafePath, RuntimeError):
            return 400, *error
        except OSError:
            data = None
        if data:
            mime, age = "image/png", 86400
        else:
            data = _placeholder(f"{category.split('/')[-1].title()} · {number}")
            mime, age = "image/svg+xml; charset=utf-8", 300
        tag = '"' + sha256(data).hexdigest() + '"'
        headers = {"ETag": tag, "Cache-Control": f"public, max-age={age}"}
        if any(t.strip().removeprefix("W/") in ("*", tag) for t in (if_none_match or "").split(",")):
            return 304, mime, b"", headers
        return 200, mime, data, headers
