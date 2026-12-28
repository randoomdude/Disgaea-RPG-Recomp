"""Check paired dialogue text in memory. Only IDs and review reasons are saved."""
from collections import Counter
import csv
from pathlib import Path

from check_links import rows_for
from compare_fields import github_json
from coverage_refs import JP_SCRIPT
from inventory import Player
from track import load_catalog, now, save

FIELDS = {"character": "name", "story": "title", "characterclassname": "class_name",
          "characterstorytalk": "talk_text", "storytalk": "talk_text"}


def classify(source, target):
    source = (source or "").strip()
    target = (target or "").strip()
    if not source:
        return "source_blank"
    if not target:
        return "target_blank"
    if source == target:
        return "identical_cjk" if JP_SCRIPT.search(source) else "identical_other"
    if JP_SCRIPT.search(target):
        return "changed_contains_cjk"
    return "changed_no_cjk"


def main():
    player = Player(r"C:\LDPlayer\LDPlayer11\ld.exe", 0)
    digest, catalog = load_catalog(player)
    report = {"time": now(), "catalog_sha256": digest, "tables": {}}
    target = Path(".local/translation_review.csv")
    temp = target.with_suffix(".tmp")
    with temp.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["table", "id", "field", "reason"])
        for key, field in FIELDS.items():
            rows = github_json("translator", f"Source_Translated/{key}.json")
            index = {row["id"]: row[field] for row in rows}
            if len(index) != len(rows):
                raise ValueError("Duplicate translator IDs")
            del rows
            counts = Counter()
            seen = set()
            for row in rows_for(player, catalog, key):
                identifier = row["id"]
                if identifier in seen:
                    raise ValueError("Duplicate installed IDs")
                seen.add(identifier)
                reason = classify(row[field], index[identifier]) if identifier in index else "no_record"
                counts[reason] += 1
                if reason in {"no_record", "target_blank", "identical_cjk", "changed_contains_cjk"}:
                    writer.writerow([key, identifier, field, reason])
            report["tables"][key] = dict(counts)
            print(key, counts, flush=True)
    if player.read("sha256sum assetBundleList.txt").split()[0].decode() != digest:
        raise RuntimeError("Catalog changed, try again")
    temp.replace(target)
    save(Path(".local/translation_summary.json"), report)


if __name__ == "__main__":
    main()
