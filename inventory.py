"""Read the local Disgaea RPG catalog on LDPlayer. No changes to Android."""
import argparse
import base64
import binascii
import collections
import csv
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import re
import zlib
from datetime import datetime, timezone

PACKAGE = "com.disgaearpg.forwardworks"
FILES = f"/sdcard/Android/data/{PACKAGE}/files"
REFS = {
    "mine": ("K0lb3/Disgaea-RPG-Mine", "465747be86d4667f3e6910b3a3144286f8ba8026", "master_data/"),
    "translator": ("Ritxarin/DisgaeaRPG-Translator", "5777a6381135375ecd8f75c5cdf0f0b33474a344", "Source_Translated/"),
}


class Player:
    def __init__(self, exe, index):
        self.args = [str(exe), "-s", str(index)]

    def read(self, command):
        return subprocess.check_output(self.args + [f"cd {FILES} && {command}"], timeout=45).replace(b"\r", b"")

    def read_file(self, name, expected_size=None):
        allowed = (r"assetBundleList\.txt|assetbundleManifest|"
                   r"assetbundle/gametext/gametext-(?:extend|update)-jp|"
                   r"assetbundle/masters/[a-z0-9_]+(?: [0-9]+)?")
        if not re.fullmatch(allowed, name):
            raise ValueError(name)
        name = "'" + name + "'"
        if expected_size is not None and expected_size <= 256 * 1024:
            block_data = self.read(f"sha256sum {name} && base64 {name} && echo END")
            digest_line, _, body = block_data.partition(b"\n")
            if body.endswith(b"END\n") and digest_line:
                try:
                    data = base64.b64decode(b"".join(body[:-4].split()), validate=True)
                except binascii.Error:
                    data = b""
                if (len(data) == expected_size and digest_line.split()[0] ==
                        hashlib.sha256(data).hexdigest().encode()):
                    return data
        # ld.exe sometimes drops the end of large outputs. Check each block
        # and the complete file before trusting a single manifest entry.
        size = int(self.read(f"stat -c %s {name}"))
        if expected_size is not None and size != expected_size:
            raise RuntimeError("File size changed during inspection")
        digest = self.read(f"sha256sum {name}").split()[0].decode()
        block = 256 * 1024
        result = bytearray()
        for offset in range(0, size, block):
            for _ in range(5):
                raw = self.read(f"dd if={name} bs={block} skip={offset // block} count=1 2>/dev/null | base64; echo END")
                encoded = b"".join(raw.split())
                if encoded.endswith(b"END"):
                    try:
                        part = base64.b64decode(encoded[:-3], validate=True)
                    except binascii.Error:
                        continue
                    if len(part) == min(block, size - offset):
                        result.extend(part)
                        break
            else:
                raise RuntimeError(f"Incomplete catalog block at {offset}. Retry when downloads settle.")
        if hashlib.sha256(result).hexdigest() != digest or digest != self.read(
                f"sha256sum {name}").split()[0].decode():
            raise RuntimeError("Catalog changed or was truncated. Run again.")
        return bytes(result)

    def cached(self):
        command = "cd assetbundle && find . -type f -exec stat -c '%s %n' {} + | gzip | base64; echo END"
        for _ in range(5):
            raw = b"".join(self.read(command).split())
            if raw.endswith(b"END"):
                try:
                    listing = gzip.decompress(base64.b64decode(raw[:-3], validate=True))
                except (binascii.Error, gzip.BadGzipFile, EOFError, zlib.error):
                    continue
                entries = {}
                for line in listing.decode().splitlines():
                    size, name = line.split(" ", 1)
                    entries[name.removeprefix("./")] = int(size)
                return entries
        raise RuntimeError("Truncated cache listing")


def references(out):
    for key, (repo, sha, prefix) in REFS.items():
        url = f"https://api.github.com/repos/{repo}/git/trees/{sha}?recursive=1"
        tree = json.loads(subprocess.check_output(["curl.exe", "-fsS", "--max-time", "45", url]))
        if tree["truncated"] or tree["sha"] != sha:
            raise ValueError("Unexpected GitHub tree")
        names = sorted(item["path"][len(prefix):] for item in tree["tree"]
                       if item["path"].startswith(prefix) and item["path"].endswith(".json"))
        (out / f"{key}.json").write_text(json.dumps(names, indent=2))


def reference_index(out, key):
    path = out / f"{key}.json"
    if not path.exists():
        return None
    index = collections.defaultdict(list)
    for filename in json.loads(path.read_text()):
        name = Path(filename).stem
        if key == "mine":
            name = re.sub(r"_\d+$", "", name.removeprefix("M"))
        index[name.lower()].append(filename)
    return index


def snapshot_hashes(out):
    return {name: hashlib.sha256((out / name).read_bytes()).hexdigest()
            for name in ("catalog.gz", "cached.json", "timestamp.txt")}


def validate_snapshot(out):
    receipt = out / "snapshot.json"
    if receipt.exists() and json.loads(receipt.read_text()) != snapshot_hashes(out):
        raise RuntimeError("Mixed or interrupted inventory. Refresh with python inventory.py.")


def capture(player, out):
    data = player.read_file("assetBundleList.txt")
    cached = player.cached()
    if not cached:
        raise RuntimeError("Cache is empty. Preserving the previous snapshot.")
    digest = hashlib.sha256(data).hexdigest()
    if player.read("sha256sum assetBundleList.txt").split()[0].decode() != digest:
        raise RuntimeError("Catalog changed during inventory. Retry the capture.")
    payload = {"catalog.gz": data, "cached.json": json.dumps(cached).encode(),
               "timestamp.txt": datetime.now(timezone.utc).isoformat().encode()}
    receipt = {name: hashlib.sha256(blob).hexdigest() for name, blob in payload.items()}
    # Install the receipt first so a crash during any replacement fails closed.
    for name, content in {"snapshot.json": json.dumps(receipt).encode(), **payload}.items():
        path = out / name
        temp = out / (name + ".tmp")
        temp.write_bytes(content)
        temp.replace(path)


def report(out):
    validate_snapshot(out)
    bundles = json.loads(gzip.decompress((out / "catalog.gz").read_bytes()))["bundles"]
    cached = json.loads((out / "cached.json").read_text())
    names = {b["name"] for b in bundles}
    if len(names) != len(bundles) or not names:
        raise ValueError("Empty catalog or duplicate names")
    refs = {k: reference_index(out, k) for k in REFS}
    masters = {n[8:] for n in names if n.startswith("masters/")}
    totals = collections.defaultdict(collections.Counter)
    with (out / "bundles.csv").open("w", newline="", encoding="utf-8") as all_file, (
            out / "masters.csv").open("w", newline="", encoding="utf-8") as master_file:
        rows, tables = csv.writer(all_file), csv.writer(master_file)
        rows.writerow(["path", "bytes", "present_bytes", "status", "phase", "hash", "crc"])
        tables.writerow(["table", "bytes", "status", *refs])
        for b in sorted(bundles, key=lambda entry: entry["name"]):
            n, size = b["name"], b["size"]
            actual = cached.get(n)
            status = "missing" if actual is None else "same_size" if actual == size else "other_size"
            rows.writerow([n, size, actual, status, b["downloadTiming"], b["hash"], b["crc"]])
            for category in ("all", n.partition("/")[0]):
                totals[category].update({"count": 1, "bytes": size, status: 1,
                                         "matched_bytes": size if status == "same_size" else 0})
            if n.startswith("masters/"):
                matches = [";".join(idx.get(n[8:], [])) if idx is not None else "unchecked"
                           for idx in refs.values()]
                tables.writerow([n[8:], size, status, *matches])
    summary = {"captured_utc": (out / "timestamp.txt").read_text(), "categories": totals,
               "unlisted_files": len(cached.keys() - names),
               "reference_matches": {k: len(masters.intersection(idx)) if idx is not None else None
                                     for k, idx in refs.items()}}
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(summary["captured_utc"], dict(totals["all"]))
    print("Master bundles:", dict(totals["masters"]), "Name matches:", summary["reference_matches"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ld", type=Path, default=Path(r"C:\LDPlayer\LDPlayer11\ld.exe"))
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--references", action="store_true", help="Get filename lists from the two pinned GitHub trees")
    parser.add_argument("--offline", action="store_true", help="Reuse the last local capture")
    out = Path(".local")
    args = parser.parse_args()
    out.mkdir(exist_ok=True)
    if args.references:
        references(out)
    if not args.offline:
        player = Player(args.ld, args.index)
        capture(player, out)
    report(out)


if __name__ == "__main__":
    main()

