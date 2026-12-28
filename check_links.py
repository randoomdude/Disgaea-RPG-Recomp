"""Check references in selected installed master tables. Save only aggregate counts."""
from collections import Counter
from pathlib import Path
import UnityPy

from inventory import Player
from track import load_catalog, now, save

# Relationships suggested by historical schemas. Zero is reported separately
# since some optional relationships use an empty ID.
LINKS = {
    "gachalot": {"m_gacha_id": "gacha", "m_gacha_group_id": "gachagroup"},
    "gachagroupitem": {"m_gacha_group_id": "gachagroup"},
    "gachabutton": {"m_gacha_id": "gacha"},
    "gachaspecificcountbonus": {"m_gacha_id": "gacha", "m_gacha_group_id": "gachagroup"},
    "charactercommand": {"m_character_id": "character", "m_command_id": "command"},
    "characterclassname": {"m_character_id": "character"},
    "characterstorytalk": {"m_character_story_id": "characterstory"},
}


def joined(values, targets):
    counts = Counter(values)
    blank = counts.pop(0, 0) + counts.pop(None, 0)
    matched = targets.intersection(counts)
    return {"linked_rows": sum(counts[k] for k in matched),
            "unresolved_rows": sum(counts[k] for k in counts.keys() - targets),
            "empty_rows": blank, "distinct_targets_used": len(matched),
            "unused_target_ids": len(targets - matched)}


def rows_for(player, catalog, key):
    path = "masters/" + key
    data = player.read_file("assetbundle/" + path, expected_size=catalog[path]["size"])
    env = UnityPy.load(data)
    lists = []
    for obj in env.objects:
        if obj.type.name == "MonoBehaviour":
            tree = obj.read_typetree()
            if isinstance(tree.get("DataList"), list):
                lists.append(tree["DataList"])
    if len(lists) != 1:
        raise ValueError(f"Expected one DataList for {key}, got {len(lists)}")
    return lists[0]


def main():
    player = Player(r"C:\LDPlayer\LDPlayer11\ld.exe", 0)
    digest, catalog = load_catalog(player)
    ids = {}
    output = {"time": now(), "catalog_sha256": digest, "tables": {}, "relationships": {}}
    targets = {table for links in LINKS.values() for table in links.values()}
    for key in sorted(targets) + sorted(LINKS):
        rows = rows_for(player, catalog, key)
        if any(type(row.get("id")) is not int for row in rows):
            raise ValueError(f"Non-integer key in {key}")
        unique = {row["id"] for row in rows}
        output["tables"][key] = {"rows": len(rows), "duplicate_ids": len(rows) - len(unique)}
        if key in targets:
            ids[key] = unique
        if key in LINKS:
            output["tables"][key]["rows_with_unresolved_links"] = sum(
                any(row[field] not in (None, 0) and row[field] not in ids[target]
                    for field, target in LINKS[key].items()) for row in rows)
        for field, target in LINKS.get(key, {}).items():
            stats = joined((row[field] for row in rows), ids[target])
            output["relationships"][f"{key}.{field} -> {target}.id"] = stats
            print(key, field, stats, flush=True)
        del rows
    if player.read("sha256sum assetBundleList.txt").split()[0].decode() != digest:
        raise RuntimeError("The catalog changed, rerun this check")
    save(Path(".local/relationships.json"), output)


if __name__ == "__main__":
    main()
