"""Export a portable catalog and relationship guide from the offline database."""
import argparse
from contextlib import closing
import csv
from pathlib import Path

from offline import DATABASE, connect


EXPORTS = {
    "scenes": "SELECT * FROM scenes ORDER BY build_index",
    "resources": """SELECT path, category, bytes, cached_bytes, phase, unity_hash, crc,
                           archived_sha256,
                           (SELECT count(*) FROM dependencies d WHERE d.bundle=r.path) AS dependencies,
                           (SELECT count(*) FROM dependencies d WHERE d.dependency=r.path) AS used_by
                    FROM resources r ORDER BY path""",
    "dependencies": "SELECT bundle,dependency FROM dependencies ORDER BY bundle,dependency",
    "base_files": "SELECT * FROM base_files ORDER BY path",
    "datasets": "SELECT * FROM datasets ORDER BY table_name",
    "fields": "SELECT * FROM fields ORDER BY table_name,field",
    "relationships": "SELECT * FROM relationships ORDER BY source_table,source_field",
    "unresolved_links": "SELECT * FROM unresolved_links ORDER BY source_table,source_field,source_id",
}


def export(db, folder):
    folder.mkdir(exist_ok=True, parents=True)
    for name, sql in EXPORTS.items():
        result = db.execute(sql)
        temp = folder / (name + ".tmp")
        with temp.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            writer.writerow([column[0] for column in result.description])
            writer.writerows(result)
        temp.replace(folder / (name + ".csv"))
    meta = dict(db.execute("SELECT * FROM metadata"))
    lines = [
        f"# Disgaea RPG JP {meta['version']} offline catalog", "",
        f"Captured {meta['captured_utc']} with Unity {meta['unity']}.",
        "", f"Archive SHA-256 `{meta['snapshot_sha256']}`.", "",
        "## Datasets", "",
        "Use [datasets](datasets.csv) to map original filenames to SQL tables. "
        "The [field inventory](fields.csv) gives the storage type for each column. "
        "The source array order starts at one in `_row`. Game IDs are preserved separately.", "",
        "| Kind | State | Tables | Rows |", "|---|---|---:|---:|",
    ]
    for kind, status, count, rows in db.execute("""
        SELECT substr(bundle,1,instr(bundle,'/')-1) AS kind,status,count(*),sum(row_count)
        FROM datasets GROUP BY kind,status ORDER BY kind,status"""):
        lines.append(f"| {kind} | {status} | {count:,} | {rows:,} |")
    lines.extend(["", "## Resources", "",
                  "The [resource list](resources.csv) records sizes at capture. "
                  "Only entries with an archived SHA-256 have bundle bytes in the ZIP. "
                  "The [dependency list](dependencies.csv) follows direct edges in Unity's manifest. "
                  "The first column uses the second column. A file path alone does not establish which scene loads it.",
                  "", "| Category | Listed | Same size | In ZIP | MiB listed |", "|---|---:|---:|---:|---:|"])
    for category, total, good, archived, size in db.execute("""
        SELECT category,count(*),sum(bytes=cached_bytes),count(archived_sha256),sum(bytes)
        FROM resources GROUP BY category ORDER BY sum(bytes) DESC"""):
        lines.append(f"| {category} | {total:,} | {good:,} | {archived:,} | {size / 2**20:,.2f} |")
    lines.extend(["", "## Scenes", "",
                  "The [scene inventory](scenes.csv) follows BuildSettings order. Sizes sum uncompressed "
                  "level files in the [base APK inventory](base_files.csv), excluding shared resources.",
                  "", "| Index | Build path | Parts | Bytes |", "|---:|---|---:|---:|"])
    for i, path, parts, size in db.execute(EXPORTS["scenes"]):
        lines.append(f"| {i} | `{path}` | {parts} | {size:,} |")
    lines.extend(["", "See the [relationship guide](relationships.md) for table joins.", ""])
    (folder / "catalog.md").write_text("\n".join(lines), encoding="utf-8")
    write_relationships(db, folder)


def write_relationships(db, folder):
    rows = db.execute(EXPORTS["relationships"]).fetchall()
    lines = [
        "# Master table relationships", "",
        "Each source field was compared with the target table's `id`. Historical links come from "
        "the project's ten earlier checks. Other candidates follow a matching `m_…_id` name, including "
        "role prefixes and numbered leader skill slots. Matching IDs measure coverage, not game logic. "
        "Polymorphic reward IDs, lists and fields without a unique named target are excluded.", "",
        "Linked and unresolved counts refer to rows. Null and zero are counted separately as empty, "
        "a convention that may not fit every table. Unresolved rows remain in the database. "
        "The index is descriptive and does not enforce these links as constraints.", "",
        f"Of {len(rows)} candidates, {sum(bool(r['linked']) and not r['unresolved'] for r in rows)} "
        f"had matches for every nonempty value, {sum(bool(r['unresolved']) for r in rows)} "
        f"had unresolved values and {sum(not r['linked'] and not r['unresolved'] for r in rows)} "
        "had only empty values.", "",
        "[All candidate joins](relationships.csv) · [Unresolved IDs](unresolved_links.csv)", "",
        "## Useful joins", "",
        "A dialogue row links to a story title through the story ID. Its three speaker slots "
        "refer to the story character table, which has its own IDs.", "",
        "```sql",
        "SELECT s.id, s.title, t.no, t.talk_text",
        "FROM m_story AS s JOIN m_storytalk AS t ON t.m_story_id = s.id",
        "ORDER BY s.id, t.no LIMIT 10",
        "```", "",
        "The character command table connects characters to learnable commands.", "",
        "```sql",
        "SELECT c.id, c.name, cc.m_command_id, cc.lv",
        "FROM m_character AS c JOIN m_charactercommand AS cc ON cc.m_character_id = c.id",
        "ORDER BY c.id, cc.lv LIMIT 10",
        "```", "",
        "The lot table connects summon configurations to groups. Group items link to those groups. "
        "This shows static membership only. It does not determine active banners or server behavior.", "",
        "```sql",
        "SELECT l.m_gacha_id, l.m_gacha_group_id, count(i.id) AS group_items",
        "FROM m_gachalot AS l LEFT JOIN m_gachagroupitem AS i",
        "ON i.m_gacha_group_id = l.m_gacha_group_id",
        "GROUP BY l.id ORDER BY l.id LIMIT 10",
        "```", "",
        "## References needing review", "",
        "| Source field | Target | Linked | Empty | Unresolved |",
        "|---|---|---:|---:|---:|",
    ]
    for r in rows:
        if r["unresolved"]:
            lines.append(f"| `{r['source_table']}.{r['source_field']}` | `{r['target_table']}.id` | "
                         f"{r['linked']:,} | {r['empty']:,} | {r['unresolved']:,} |")
    lines.extend(["", "## Links by source", ""])
    previous = None
    for source, field, target, basis, linked, empty, missing, distinct in rows:
        if source != previous:
            if previous:
                lines.append("")
            lines.extend([f"### `{source}`", "", "| Field | Target | Basis | Linked | Empty | Unresolved | Target IDs used |",
                          "|---|---|---|---:|---:|---:|---:|"])
            previous = source
        lines.append(f"| `{field}` | `{target}.id` | {basis} | {linked:,} | {empty:,} | {missing:,} | {distinct:,} |")
    lines.append("")
    (folder / "relationships.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with closing(connect(args.db)) as connection:
        export(connection, args.out or args.db.parent)
