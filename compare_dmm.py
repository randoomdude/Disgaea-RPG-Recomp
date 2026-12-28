"""Read-only comparison of DMM Unity content and an archived Android build."""
import argparse
import csv
import gc
import json
from pathlib import Path
import tempfile
import zipfile

from database import bundle_rows
from snapshot import CATALOG, MANIFEST, catalog_from, dependencies, selected, sha, verify

DEFAULT_CACHE = Path.home() / "AppData/LocalLow/disgaearpg/DisgaeaRPG"
OUT = Path(".local/dmm")


def write_csv(path, rows, columns=None):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns or list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def compare_arrays(left, right):
    """Count exact value differences independently of list order or field order."""
    k1, rows1 = left
    k2, rows2 = right
    result = dict(array_android=k1, array_dmm=k2, android_rows=len(rows1), dmm_rows=len(rows2),
                  matched_rows=0, changed_rows=0, android_only=0, dmm_only=0, reordered=False,
                  changed_fields="")
    if k1 == k2 and rows1 == rows2:
        result["matched_rows"] = len(rows1)
        return result
    key = "id" if k1 == "DataList" else "guid"
    a, b = ({r[key]: r for r in rows} for rows in (rows1, rows2))
    if len(a) != len(rows1) or len(b) != len(rows2):
        raise ValueError("Non-unique keys in a differing table")
    shared = a.keys() & b.keys()
    changed = [i for i in shared if a[i] != b[i]]
    missing = object()
    fields = {field for i in changed for field in a[i].keys() | b[i].keys()
              if a[i].get(field, missing) != b[i].get(field, missing)}
    result.update(matched_rows=len(shared) - len(changed), changed_rows=len(changed),
                  android_only=len(a.keys() - b.keys()), dmm_only=len(b.keys() - a.keys()),
                  reordered=[i for i in a if i in shared] != [i for i in b if i in shared],
                  changed_fields=";".join(sorted(fields)))
    return result


def measure(cache, archive, dest):
    old, info = verify(archive)
    raw = (cache / CATALOG).read_bytes()
    manifest = (cache / MANIFEST).read_bytes()
    new = catalog_from(raw)
    for name in new:
        if any(part in ("", ".", "..") for part in name.split("/")) or any(
                char in name for char in ("\\", ":", "\0")):
            raise ValueError("Non-relative bundle name")
    old_edges = set(dependencies(archive.read(MANIFEST), old))
    new_edges = set(dependencies(manifest, new))
    counts = {}
    for name in sorted(old.keys() | new.keys()):
        group = name.partition("/")[0]
        row = counts.setdefault(group, dict(category=group, android=0, dmm=0, common=0,
                                           same_unity_hash=0, dmm_size_matches=0,
                                           android_bytes=0, dmm_bytes=0))
        if name in old:
            row["android"] += 1
            row["android_bytes"] += old[name]["size"]
        if name in new:
            row["dmm"] += 1
            row["dmm_bytes"] += new[name]["size"]
            path = cache / "assetbundle" / name
            if path.is_file() and path.stat().st_size == new[name]["size"]:
                row["dmm_size_matches"] += 1
        if name in old and name in new:
            row["common"] += 1
            row["same_unity_hash"] += old[name]["hash"] == new[name]["hash"]
    write_csv(dest / "categories.csv", list(counts.values()))
    print("Compared resource catalogs and dependencies", flush=True)
    if selected(old) != selected(new):
        raise ValueError("Table sets differ. A version-specific mapping is needed.")
    results = []
    for i, name in enumerate(sorted(selected(new)), 1):
        left = archive.read(name)
        right = (cache / "assetbundle" / name).read_bytes()
        if len(right) != new[name]["size"]:
            raise ValueError(f"Missing or incomplete bundle {name}")
        diff = compare_arrays(bundle_rows(left), bundle_rows(right))
        results.append(dict(bundle=name, same_bytes=left == right, dmm_sha256=sha(right), **diff))
        if i % 25 == 0:
            gc.collect()
            print(f"Compared {i} tables", flush=True)
    if raw != (cache / CATALOG).read_bytes() or manifest != (cache / MANIFEST).read_bytes():
        raise RuntimeError("Game updated during scan")
    for record in results:
        if record["dmm_sha256"] != sha((cache / "assetbundle" / record["bundle"]).read_bytes()):
            raise RuntimeError("Game data changed during scan")
    write_csv(dest / "tables.csv", results)
    summary = dict(android_version=info["version"], android_catalog=info["checksums"][CATALOG],
                   dmm_catalog=sha(raw), android_edges=len(old_edges), dmm_edges=len(new_edges),
                   common_edges=len(old_edges & new_edges), compared=len(results),
                   identical_bytes=sum(r["same_bytes"] for r in results),
                   different_tables=[r["bundle"] for r in results if r["array_android"] != r["array_dmm"]
                                     or r["changed_rows"] or r["android_only"] or r["dmm_only"] or r["reordered"]])
    for key in ("android_rows", "dmm_rows", "matched_rows", "changed_rows", "android_only", "dmm_only"):
        summary[key] = sum(r[key] for r in results)
    (dest / "content.json").write_text(json.dumps(summary, indent=2))
    print(summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=args.out) as tmp, zipfile.ZipFile(args.snapshot) as archive:
        measure(args.cache, archive, Path(tmp))
        for path in Path(tmp).iterdir():
            path.replace(args.out / path.name)
