"""Inventory LDPlayer and record field-level evidence as master bundles arrive."""
import argparse
import csv
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import time

from compare_fields import compare
from inventory import Player
from unity_report import table_layout

OUT = Path(".local")
WATCH = OUT / "tracking"
GAMETEXT = {"gametext/gametext-extend-jp", "gametext/gametext-update-jp"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save(path, obj):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, indent=2, ensure_ascii=True), encoding="utf-8")
    temp.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def load_catalog(player):
    original = OUT / "catalog.gz"
    digest = player.read("sha256sum assetBundleList.txt").split()[0].decode()
    data = original.read_bytes() if original.exists() else b""
    if hashlib.sha256(data).hexdigest() != digest:
        data = player.read_file("assetBundleList.txt")
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError("Catalog changed during read")
    bundles = json.loads(gzip.decompress(data))["bundles"]
    catalog = {b["name"]: b for b in bundles}
    if not catalog or len(catalog) != len(bundles) or "masters/character" not in catalog:
        raise ValueError("Unexpected game catalog")
    return digest, catalog


def progress(catalog, cache):
    groups = {}
    for name, meta in catalog.items():
        category = name.partition("/")[0]
        stats = groups.setdefault(category, dict(total=0, ready=0, bytes=0, matched=0))
        stats["total"] += 1
        stats["bytes"] += meta["size"]
        if cache.get(name) == meta["size"]:
            stats["ready"] += 1
            stats["matched"] += meta["size"]
    return groups


def inspect_one(player, name, meta, historical, reference):
    data = player.read_file("assetbundle/" + name, expected_size=meta["size"])
    layouts = table_layout(data, reference)
    result = {"catalog_hash": meta["hash"], "sha256": hashlib.sha256(data).hexdigest(),
              "examined_utc": now(), "layouts": layouts}
    if historical:
        for layout in layouts:
            if layout["field"] == "DataList" and layout["rows"] and layout["all_keys"]:
                result["vs_historical"] = compare(historical["historical_fields"], layout["all_keys"])
    return result


def publish(root, state, catalog, cache, refs):
    path = root / "tables.csv"
    with path.with_suffix(".tmp").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["bundle", "state", "arrays", "rows", "keys", "old_keys_missing",
                        "new_keys", "translator_filename", "matched_ids", "local_only", "reference_only", "error"])
        for name in sorted(n for n in catalog if n.startswith("masters/") or n in GAMETEXT):
            record = state["records"].get(name, {})
            layouts = record.get("layouts", [])
            diff = record.get("vs_historical", {})
            counts = next((row["reference_overlap"] for row in layouts if "reference_overlap" in row), {})
            status = "pending"
            if name in state["errors"]:
                status = "retry"
            elif layouts:
                status = "parsed"
            elif record:
                status = "no list found"
            elif cache.get(name) == catalog[name]["size"]:
                status = "queued"
            writer.writerow([name, status, ";".join(x["field"] for x in layouts),
                             ";".join(str(x["rows"]) for x in layouts),
                             ";".join(sorted({k for x in layouts for k in x["all_keys"]})),
                             ";".join(diff.get("removed", [])), ";".join(diff.get("added", [])),
                             name.partition("/")[2] + ".json" in refs,
                             *(counts.get(k, "") for k in ("matched_ids", "local_only", "reference_only")),
                             state["errors"].get(name, "")])
    path.with_suffix(".tmp").replace(path)
    save(root / "state.json", state)
    write_summary(root, state)


def write_summary(root, state):
    records = state["records"]
    parsed = {n[8:]: r for n, r in records.items() if n.startswith("masters/") and r["layouts"]}
    groups = state["groups"]
    lines = ["# Disgaea RPG JP local inspection", "", f"Snapshot taken at {state['captured_utc']}.",
             "", f"{state['matched']:,} of {state['total']:,} files matched the catalog by size. "
             f"{state['matched_bytes']/2**30:.2f} of {state['total_bytes']/2**30:.2f} GiB.",
             "", f"Inspected {sum(k.startswith('masters/') for k in records)} of "
             f"{groups['masters']['total']} master bundles. {len(parsed)} contain lists. "
             f"{len(state['errors'])} reads need a retry.", "",
             "| Category | Files matching size | Listed |", "|---|---:|---:|"]
    for name, g in sorted(groups.items()):
        lines.append(f"| {name} | {g['ready']:,} | {g['total']:,} |")
    no_lists = sorted(k[8:] for k, v in records.items() if k.startswith("masters/") and not v["layouts"])
    if no_lists:
        lines.extend(["", "No serialized list found in " + ", ".join(no_lists) + "."])
    lines.extend(["", "## Public translator snapshot", "",
                  "Matching IDs measure overlap. The script check flags kana or CJK characters in the "
                  "reference field. It cannot determine whether the translation is correct.", "",
                  "| Table | Local IDs | Matched | Local only | Reference only | Script flags | Blank |",
                  "|---|---:|---:|---:|---:|---:|---:|"])
    for key, record in sorted(parsed.items()):
        for layout in record["layouts"]:
            m = layout.get("reference_overlap")
            if m:
                lines.append(f"| {key} | {m['local_ids']} | {m['matched_ids']} | {m['local_only']} | "
                             f"{m['reference_only']} | {m.get('jp_script_reference', '-')} | "
                             f"{m.get('blank_reference', '-')} |")
    lines.extend(["", "## Historical field comparison", "",
                  "Field names alone cannot confirm compatible values or types. A dash means no comparison.",
                  "", "| Table | Rows | Added fields | Missing fields |", "|---|---:|---|---|"])
    for key, record in sorted(parsed.items()):
        diff = record.get("vs_historical")
        if not diff and "gacha" not in key:
            continue
        counts = ", ".join(str(x["rows"]) for x in record["layouts"])
        added = (", ".join(diff["added"]) or "0") if diff else "-"
        removed = (", ".join(diff["removed"]) or "0") if diff else "-"
        lines.append(f"| {key} | {counts} | {added} | {removed} |")
    lines.extend(["", "See [all table layouts](tables.csv) and [inspection details](state.json).", ""])
    temp = root / "report.tmp"
    temp.write_text("\n".join(lines), encoding="utf-8")
    temp.replace(root / "report.md")


def device_hashes(player):
    raw = player.read("cd assetbundle && find masters gametext -type f "
                      "-exec sha256sum {} + 2>/dev/null; echo END")
    if not raw.endswith(b"END\n"):
        raise RuntimeError("Truncated table digest listing")
    hashes = {}
    for line in raw[:-4].decode().splitlines():
        digest, name = line.split(maxsplit=1)
        if len(digest) != 64:
            raise ValueError("Malformed table digest")
        hashes[name] = digest
    return hashes


def check(player, root, limit=300):
    root.mkdir(parents=True, exist_ok=True)
    digest, catalog = load_catalog(player)
    cache = player.cached()
    if not cache.keys() & catalog.keys():
        raise RuntimeError("No catalog entries visible")
    groups = progress(catalog, cache)
    old = read_json(root / "state.json")
    checkpoint = read_json(root / "checkpoint.json")
    if (checkpoint.get("catalog_sha256") == digest
            and checkpoint["captured_utc"] > old.get("captured_utc", "")):
        old = checkpoint
    hashes = device_hashes(player)
    reference_digest = hashlib.sha256()
    for source in ("schemas.json", "coverage_refs.json"):
        path = OUT / source
        if path.exists():
            reference_digest.update(path.read_bytes())
    records = {k: v for k, v in old.get("records", {}).items()
               if k in catalog and v["catalog_hash"] == catalog[k]["hash"]
               and hashes.get(k) == v["sha256"]
               and reference_digest.hexdigest() == old.get("reference_sha256")
               and cache.get(k) == catalog[k]["size"] and old.get("catalog_sha256") == digest}
    history = read_json(OUT / "schemas.json")
    extra = read_json(OUT / "coverage_refs.json")
    history.update(extra.get("mine", {}))
    refs = set(read_json(OUT / "translator.json"))
    available = [n for n, b in catalog.items() if (n.startswith("masters/") or n in GAMETEXT)
                 and cache.get(n) == b["size"] and n not in records]
    available.sort(key=lambda n: (n in old.get("errors", {}), "gacha" not in n,
                                  n.partition("/")[2] not in history, n))
    state = dict(captured_utc=now(), catalog_sha256=digest, groups=groups, records=records,
                 reference_sha256=reference_digest.hexdigest(),
                 errors={}, matched=sum(g["ready"] for g in groups.values()), total=len(catalog),
                 matched_bytes=sum(g["matched"] for g in groups.values()),
                 total_bytes=sum(g["bytes"] for g in groups.values()))
    save(root / "progress.json", {k: v for k, v in state.items() if k not in ("records", "errors")})
    for index, name in enumerate(available[:limit], 1):
        try:
            table = name.partition("/")[2]
            records[name] = inspect_one(player, name, catalog[name], history.get(table),
                                        extra.get("translator", {}).get(table))
        except Exception as exc:
            state["errors"][name] = f"{type(exc).__name__}: {str(exc)[:160]}"
        if index % 15 == 0:
            save(root / "checkpoint.json", state)
        if len(state["errors"]) >= 10 and all(n in state["errors"] for n in available[index-10:index]):
            break
    if player.read("sha256sum assetBundleList.txt").split()[0].decode() != digest:
        raise RuntimeError("Game updated while reading, refresh required")
    publish(root, state, catalog, cache, refs)
    (root / "checkpoint.json").unlink(missing_ok=True)
    return dict(time=state["captured_utc"], matched=state["matched"], total=len(catalog),
                bytes=state["matched_bytes"], masters_present=groups["masters"]["ready"],
                masters_inspected=sum(n.startswith("masters/") for n in records),
                masters_parsed=sum(bool(v["layouts"]) for n, v in records.items()
                                   if n.startswith("masters/")), masters_total=groups["masters"]["total"],
                failures=len(state["errors"]))


def run(args):
    player = Player(args.ld, args.index)
    WATCH.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + args.hours * 3600
    while True:
        try:
            status = check(player, WATCH)
        except Exception as exc:
            status = dict(time=now(), error=f"{type(exc).__name__}: {str(exc)[:200]}")
            if not args.hours:
                raise
        status["pid"] = os.getpid()
        status["until_utc"] = datetime.fromtimestamp(deadline, timezone.utc).isoformat() if args.hours else None
        complete = (status.get("matched") == status.get("total") and "error" not in status
                    and not status["failures"] and status["masters_inspected"] == status["masters_total"])
        status["complete"] = complete
        save(WATCH / "latest.json", status)
        with (WATCH / "history.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(status) + "\n")
        print(status, flush=True)
        if complete or time.time() >= deadline or not args.hours:
            return
        time.sleep(min(args.seconds, max(0, deadline - time.time())))
        if time.time() >= deadline or (WATCH / "stop").exists():
            return


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ld", type=Path, default=Path(r"C:\LDPlayer\LDPlayer11\ld.exe"))
    p.add_argument("--index", type=int, default=0)
    p.add_argument("--hours", type=float, default=0, help="Repeat for this many hours, default one pass")
    p.add_argument("--seconds", type=int, default=300)
    options = p.parse_args()
    if options.seconds < 60 or not 0 <= options.hours <= 48:
        p.error("Use at least 60 seconds and at most 48 hours")
    run(options)
