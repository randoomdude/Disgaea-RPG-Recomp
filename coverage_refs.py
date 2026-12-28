"""Measure translator record overlap without storing any dialogue or artwork."""
import json
from pathlib import Path
import re
from compare_fields import github_json
from inventory import REFS

# Only check static public master tables, never player records.
TEXT_FIELDS = {"character": "name", "story": "title", "storytalk": "talk_text", "characterstorytalk": "talk_text",
               "characterclassname": "class_name", "charactercommand": None}
JP_SCRIPT = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u3400-\u9fff]")
EXTRA_HISTORY = ("GachaBonusCategory", "GachaBonusGroup", "GachaPickup", "GachaSeries",
                 "GachaSpecificPrice", "GachaPotentialBonuses", "EventGacha", "EventGachaItem",
                 "CharacterStoryTalk", "CharacterClassName")


def describe_reference(rows, field):
    ids = set()
    possible_jp = set()
    blank = set()
    for row in rows:
        key = row["id"]
        if type(key) is not int or key in ids:
            raise ValueError("Reference requires unique integer IDs")
        ids.add(key)
        if field:
            text = row[field] or ""
            if not text.strip():
                blank.add(key)
            elif JP_SCRIPT.search(text):
                possible_jp.add(key)
    return {"ids": sorted(ids), "field": field, "jp_script": sorted(possible_jp),
            "blank": sorted(blank)}


def overlap(rows, reference):
    ids = {r["id"] for r in rows if isinstance(r, dict) and type(r.get("id")) is int}
    valid = sum(isinstance(r, dict) and type(r.get("id")) is int for r in rows)
    known = set(reference["ids"])
    result = {"local_ids": len(ids), "matched_ids": len(ids & known), "local_only": len(ids - known),
              "reference_only": len(known - ids), "duplicate_rows": valid - len(ids),
              "missing_or_invalid_ids": len(rows) - valid}
    if reference["field"]:
        result.update(field=reference["field"], blank_reference=len(ids.intersection(reference["blank"])),
                      jp_script_reference=len(ids.intersection(reference["jp_script"])))
    return result


def main():
    output = {"sources": {k: ref[1] for k, ref in REFS.items()}, "translator": {}, "mine": {}}
    for key, field in TEXT_FIELDS.items():
        rows = github_json("translator", f"Source_Translated/{key}.json")
        summary = describe_reference(rows, field)
        output["translator"][key] = summary
        print(key, len(rows), "IDs,", len(summary["jp_script"]), "with Japanese script,",
              len(summary["blank"]), "blank")
    for key in EXTRA_HISTORY:
        schema = github_json("mine", f"structs/Master{key}Data.json")
        output["mine"][key.lower()] = {"historical_fields": schema["fields"]}
    target = Path(".local/coverage_refs.json")
    target.parent.mkdir(exist_ok=True)
    target.with_suffix(".tmp").write_text(json.dumps(output))
    target.with_suffix(".tmp").replace(target)


if __name__ == "__main__":
    main()
