"""Compare historical field names with translator exports and local Unity layouts."""
import json
from pathlib import Path
import subprocess

from inventory import REFS

OUT = Path(".local")
TABLES = ["Character", "CharacterCommand", "Story", "Gacha", "GachaLot", "GachaGroup",
          "GachaGroupItem", "GachaButton", "GachaBonus", "GachaSpecificCountBonus"]


def github_json(key, path):
    repo, sha, _ = REFS[key]
    url = f"https://raw.githubusercontent.com/{repo}/{sha}/{path}"
    return json.loads(subprocess.check_output(["curl.exe", "-fsS", "--max-time", "45", url]))


def compare(before, after):
    return {"common": len(set(before) & set(after)), "added": sorted(set(after) - set(before)),
            "removed": sorted(set(before) - set(after))}


def main():
    layouts = json.loads((OUT / "unity.json").read_text())["layouts"]
    translated = json.loads((OUT / "translator.json").read_text())
    report = {}
    for name in TABLES:
        key = name.lower()
        fields = github_json("mine", f"structs/Master{name}Data.json")["fields"]
        entry = report[key] = {"historical_fields": fields}
        if key + ".json" in translated:
            rows = github_json("translator", f"Source_Translated/{key}.json")
            variants = {tuple(sorted(r)) for r in rows}
            entry["translator_rows"] = len(rows)
            entry["translator_key_sets"] = len(variants)
            entry["translator_vs_history"] = [compare(fields, keys) for keys in sorted(variants)]
        layout = layouts.get("masters/" + key, "not sampled")
        entry["local_vs_history"] = layout if isinstance(layout, str) else [
            compare(fields, field["first_row_keys"]) for field in layout
            if field["field"] == "DataList" and field["first_row_keys"]]
        print(key, len(fields), entry.get("translator_vs_history", "no translation sample"))
    (OUT / "schemas.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
