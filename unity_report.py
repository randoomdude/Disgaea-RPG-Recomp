"""Cross-check Unity metadata and summarize table layouts without exporting game content."""
import argparse
import csv
import gzip
import io
import json
from pathlib import Path
import zipfile

import UnityPy
from inventory import Player, PACKAGE, validate_snapshot
from coverage_refs import overlap

OUT = Path(".local")


def build_info(xapk):
    with zipfile.ZipFile(xapk) as z:
        base = io.BytesIO(z.read(PACKAGE + ".apk"))
    with zipfile.ZipFile(base) as apk:
        env = UnityPy.load(apk.read("assets/bin/Data/globalgamemanagers"))
        build = next(o for o in env.objects if o.type.name == "BuildSettings").read()
    return {"unity": build.m_Version, "scenes": build.scenes}


def manifest_entries(data):
    env = UnityPy.load(data)
    tree = next(o for o in env.objects if o.type.name == "AssetBundleManifest").read_typetree()
    names = dict(tree["AssetBundleNames"])
    infos = dict(tree["AssetBundleInfos"])
    if names.keys() != infos.keys() or len(set(names.values())) != len(names):
        raise ValueError("Inconsistent Unity manifest")
    for key, info in infos.items():
        value = info["AssetBundleHash"]
        digest = bytes(value[f"bytes[{i}]"] for i in range(16)).hex()
        yield names[key], digest, [names[dep] for dep in info["AssetBundleDependencies"]]


def manifest_info(data, catalog):
    hashes = {}
    with (OUT / "dependencies.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["bundle", "dependency"])
        edges = 0
        for name, digest, deps in manifest_entries(data):
            hashes[name] = digest
            for dep in deps:
                writer.writerow([name, dep])
                edges += 1
    return {"manifest_entries": len(hashes), "dependencies": edges,
            "catalog_only": sorted(catalog.keys() - hashes.keys()),
            "manifest_only": sorted(hashes.keys() - catalog.keys()),
            "different_hash": sorted(n for n in hashes.keys() & catalog.keys()
                                     if hashes[n] != catalog[n]["hash"])}


def describe_rows(field, rows):
    variants = {}
    keys = set()
    for row in rows:
        if isinstance(row, dict):
            shape = tuple(sorted(row))
            keys.update(shape)
            variants[shape] = variants.get(shape, 0) + 1
    return {"field": field, "rows": len(rows),
            "first_row_keys": sorted(rows[0]) if rows and isinstance(rows[0], dict) else [],
            "all_keys": sorted(keys), "key_sets": len(variants),
            "non_object_rows": len(rows) - sum(variants.values())}


def table_layout(data, reference=None):
    env = UnityPy.load(data)
    result = []
    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        tree = obj.read_typetree()
        for field, rows in tree.items():
            if isinstance(rows, list):
                summary = describe_rows(field, rows)
                if reference and field == "DataList":
                    summary["reference_overlap"] = overlap(rows, reference)
                result.append(summary)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("xapk", type=Path)
    parser.add_argument("--ld", type=Path, default=Path(r"C:\LDPlayer\LDPlayer11\ld.exe"))
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--tables", nargs="*", default=["gacha", "gachalot", "gachagroup",
                        "gachagroupitem", "character", "storytalk", "charactercommand", "story",
                        "gachabutton", "gachabonus", "gachaspecificcountbonus"], help="Master table names to inspect")
    args = parser.parse_args()
    player = Player(args.ld, args.index)
    validate_snapshot(OUT)
    bundles = json.loads(gzip.decompress((OUT / "catalog.gz").read_bytes()))["bundles"]
    catalog = {b["name"]: b for b in bundles}
    cached = json.loads((OUT / "cached.json").read_text())
    result = build_info(args.xapk)
    result["inventory_utc"] = (OUT / "timestamp.txt").read_text()
    result.update(manifest_info(player.read_file("assetbundleManifest"), catalog))
    layouts = {}
    for name in ["gametext/gametext-extend-jp", "gametext/gametext-update-jp"] + [
            "masters/" + key for key in args.tables]:
        if name not in catalog:
            layouts[name] = "absent from catalog"
        elif cached.get(name) != catalog[name]["size"]:
            layouts[name] = "missing or incomplete at inventory time"
        else:
            layouts[name] = table_layout(player.read_file("assetbundle/" + name,
                                                          expected_size=catalog[name]["size"]))
    validate_snapshot(OUT)
    result["layouts"] = layouts
    (OUT / "unity.json").write_text(json.dumps(result, indent=2))
    print(result["unity"], len(result["scenes"]), "scenes")
    print(result["manifest_entries"], "manifest entries,", result["dependencies"], "dependency edges")
    for k in ("catalog_only", "manifest_only", "different_hash"):
        print(k, len(result[k]), result[k][:3])
    print(json.dumps(layouts, indent=2))


if __name__ == "__main__":
    main()

