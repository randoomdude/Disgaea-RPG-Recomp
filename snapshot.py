"""Capture a versioned, independently readable JP master archive from LDPlayer."""
import argparse
import gzip
import hashlib
import io
import json
import re
import tempfile
import zipfile
from pathlib import Path

from inventory import PACKAGE, Player
from track import device_hashes, now
from unity_report import build_info, manifest_entries

ROOT = Path(".local/snapshots")
CATALOG = "assetBundleList.txt"
MANIFEST = "assetbundleManifest"
RECEIPT = "snapshot.json"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def catalog_from(data):
    bundles = json.loads(gzip.decompress(data))["bundles"]
    catalog = {b["name"]: b for b in bundles}
    if len(catalog) != len(bundles) or "masters/character" not in catalog:
        raise ValueError("Incomplete or duplicate catalog")
    return catalog


def selected(catalog):
    result = {n for n in catalog if n.startswith(("masters/", "gametext/"))}
    for name in result:
        if not re.fullmatch(r"(?:masters/[a-z0-9_]+(?: [0-9]+)?|gametext/gametext-(?:extend|update)-jp)", name):
            raise ValueError(f"Unexpected table path {name!r}")
    return result


def dependencies(data, catalog):
    seen = set()
    for name, digest, deps in manifest_entries(data):
        if name in seen or name not in catalog or catalog[name]["hash"] != digest:
            raise ValueError(f"Manifest disagrees with catalog at {name}")
        seen.add(name)
        for dependency in deps:
            if dependency not in catalog:
                raise ValueError(f"Unknown dependency of {name}")
            yield name, dependency
    if seen != catalog.keys():
        raise ValueError("Manifest is missing catalog entries")


def app_info(player, xapk):
    version = player.read(f"dumpsys package {PACKAGE} | grep versionName").decode()
    match = re.search(r"versionName=(\d+(?:\.\d+)+)\s", version)
    if not match:
        raise ValueError("Could not determine installed version")
    paths = player.read(f"pm path {PACKAGE}").decode().splitlines()
    base_path = next(s[8:] for s in paths if s.startswith("package:") and s.endswith("/base.apk"))
    if not re.fullmatch(r"/data/app/[a-zA-Z0-9_./+=-]+/base\.apk", base_path):
        raise ValueError("Unexpected base APK location")
    with zipfile.ZipFile(xapk) as outer:
        base = outer.read(PACKAGE + ".apk")
    digest = sha(base)
    if digest != player.read(f"sha256sum '{base_path}'").split()[0].decode():
        raise ValueError("Local XAPK does not match the installed base APK")
    info = build_info(xapk)
    info.update(package=PACKAGE, version=match[1], base_sha256=digest)
    # The BuildSettings list gives the build index. Group split level files by index.
    with zipfile.ZipFile(io.BytesIO(base)) as apk:
        sizes = {f.filename: f.file_size for f in apk.infolist() if not f.is_dir()}
    info["base_files"] = sizes
    return info


def verify(z):
    names = z.namelist()
    if RECEIPT not in names or len(names) != len(set(names)):
        raise ValueError("Missing receipt or duplicate archive members")
    info = json.loads(z.read(RECEIPT))
    if info["format"] != 1 or info["package"] != PACKAGE:
        raise ValueError("Unsupported snapshot")
    catalog = catalog_from(z.read(CATALOG))
    expected = selected(catalog) | {CATALOG, MANIFEST, "build.json", "sizes.json"}
    if set(info["checksums"]) != expected or set(names) != expected | {RECEIPT}:
        raise ValueError("Archive contents do not match the catalog and receipt")
    for name in expected:
        data = z.read(name)
        if sha(data) != info["checksums"][name]:
            raise ValueError(f"Checksum mismatch for {name}")
        if name in catalog and len(data) != catalog[name]["size"]:
            raise ValueError(f"Wrong bundle size for {name}")
    build = json.loads(z.read("build.json"))
    if build["version"] != info["version"] or build["package"] != PACKAGE:
        raise ValueError("Build metadata mismatch")
    if json.loads(z.read("sizes.json")) != {n: b["size"] for n, b in catalog.items()}:
        raise ValueError("Incomplete resource inventory")
    return catalog, info


def audit(path):
    with zipfile.ZipFile(path) as z:
        catalog, info = verify(z)
        edges = sum(1 for _ in dependencies(z.read(MANIFEST), catalog))
        print(f"Verified {len(selected(catalog))} data bundles, {len(catalog)} resources, "
              f"{edges} dependencies, version {info['version']}", flush=True)


def capture(player, xapk, root=ROOT):
    build = app_info(player, xapk)
    raw = player.read_file(CATALOG)
    catalog = catalog_from(raw)
    names = sorted(selected(catalog))
    digest = sha(raw)
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{build['version']}-{digest[:12]}.zip"
    if target.exists():
        audit(target)
        with zipfile.ZipFile(target) as z:
            if sha(z.read(CATALOG)) != digest or json.loads(z.read("build.json")) != build:
                raise ValueError("Snapshot identity collision")
            sums = json.loads(z.read(RECEIPT))["checksums"]
            current = device_hashes(player)
            if any(current.get(n) != sums[n] for n in names):
                raise ValueError("Existing snapshot differs from device. Use a separate output folder.")
        return target
    cached = player.cached()
    if any(cached.get(n) != b["size"] for n, b in catalog.items()):
        raise ValueError("Incomplete device inventory. Wait for the download to finish.")
    manifest = player.read_file(MANIFEST)
    before = device_hashes(player)
    checksums = {}
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        pending = Path(tmp) / target.name
        with zipfile.ZipFile(pending, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            def put(name, data):
                checksums[name] = sha(data)
                z.writestr(name, data)

            put(CATALOG, raw)
            put(MANIFEST, manifest)
            put("build.json", json.dumps(build, sort_keys=True).encode())
            put("sizes.json", json.dumps({n: cached[n] for n in catalog}, sort_keys=True).encode())
            for i, name in enumerate(names, 1):
                data = player.read_file("assetbundle/" + name, expected_size=catalog[name]["size"])
                if sha(data) != before.get(name):
                    raise ValueError(f"Bundle changed during capture: {name}")
                put(name, data)
                if i % 50 == 0:
                    print(f"Archived {i}/{len(names)} bundles", flush=True)
            receipt = dict(format=1, captured_utc=now(), version=build["version"],
                           package=PACKAGE, checksums=checksums)
            z.writestr(RECEIPT, json.dumps(receipt, indent=2, sort_keys=True))
        after = device_hashes(player)
        if any(after.get(n) != checksums[n] for n in names):
            raise ValueError("Bundle changed before snapshot completion")
        for name in (MANIFEST, CATALOG):
            if player.read(f"sha256sum {name}").split()[0].decode() != checksums[name]:
                raise ValueError(f"{name} changed during capture")
        audit(pending)
        if target.exists():
            raise FileExistsError(target)
        pending.rename(target)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--xapk", type=Path, help="Compare local APK and collect installed bundles")
    source.add_argument("--verify", type=Path, help="Verify an existing ZIP offline")
    parser.add_argument("--ld", default=r"C:\LDPlayer\LDPlayer11\ld.exe")
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--out", type=Path, default=ROOT)
    args = parser.parse_args()
    if args.verify:
        audit(args.verify)
    else:
        print(capture(Player(args.ld, args.index), args.xapk, args.out))
