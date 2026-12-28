"""Search or inspect a local Disgaea reference database using only Python's standard library."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys
import unicodedata

DATABASE = Path(".local/database/disgaea.sqlite3")


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def normalize(value):
    return unicodedata.normalize("NFKC", value).casefold()


def connect(path):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def search(conn, term, table=None, limit=15):
    text = normalize(term.strip())
    if not text or "\0" in text:
        raise ValueError("Enter a nonempty search term")
    if len(text) >= 3:
        condition, args = "body MATCH ?", ['"' + text.replace('"', '""') + '"']
    else:
        condition, args = "instr(body, ?) > 0", [text]
    if table:
        condition += " AND source = ?"
        args.append(table)
    sql = ("SELECT source,record_id,field,value FROM search_text WHERE "
           + condition + " LIMIT ?")
    return conn.execute(sql, [*args, limit])


def lookup(conn, table, key):
    meta = conn.execute("SELECT key_field FROM datasets WHERE table_name=?", (table,)).fetchone()
    if not meta or not meta[0]:
        raise ValueError("Choose a populated table from the tables command")
    return conn.execute(f"SELECT * FROM {identifier(table)} WHERE {identifier(meta[0])}=?", (key,))


def resource_links(conn, path, limit, reverse=False):
    start, end = ("dependency", "bundle") if reverse else ("bundle", "dependency")
    return conn.execute(f"SELECT {end} FROM dependencies WHERE {start}=? ORDER BY {end} LIMIT ?",
                        (path, limit))


def detail(conn, hit):
    source, key = hit["source"], hit["record_id"]
    if source in ("resources", "scenes", "base_files"):
        field = "build_index" if source == "scenes" else "path"
        return conn.execute(f"SELECT * FROM {source} WHERE {field}=?", (key,)).fetchone()
    return lookup(conn, source, key).fetchone()


def browse(conn, limit=15):
    meta = dict(conn.execute("SELECT key,value FROM metadata"))
    print(f"Disgaea RPG JP {meta['version']}   |   Offline search")
    print("Search text or paths. Prefix a search with @table to narrow results.")
    print("Examples    @scenes gacha    @resources atlas/chara    @m_character ラハール")
    print("Enter a result number for the full record. Press Enter on an empty line to exit.")
    hits = []
    while True:
        try:
            query = input("\nSearch > ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if not query:
            return
        if hits and query.isdecimal() and len(query) < 5 and 1 <= int(query) <= len(hits):
            row = detail(conn, hits[int(query) - 1])
            print(json.dumps(dict(row), ensure_ascii=False, indent=2))
            continue
        source = None
        if query.startswith("@"):
            name, _, query = query.partition(" ")
            source = name[1:]
        if not query.strip():
            print("Enter a search term after the table name.")
            continue
        hits = list(search(conn, query, source, limit))
        if not hits:
            print("No matches. Try a shorter phrase or another table.")
        for i, row in enumerate(hits, 1):
            value = " ".join(row["value"].split())
            key = row["record_id"]
            label = row["source"] if key == row["value"] else f"{row['source']} #{key}"
            print(f"{i:>2}. {label}   {row['field']}   {value[:160]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--limit", type=int, help="Maximum results, default 15 for searches")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("browse", help="Interactive search and record details")
    find = sub.add_parser("search", help="Literal Unicode search across text, scenes and resource paths")
    find.add_argument("term")
    find.add_argument("--table", help="Restrict to one source, e.g. m_character or resources")
    get = sub.add_parser("get", help="Retrieve a full record by its original ID")
    get.add_argument("table")
    get.add_argument("id")
    for label in ("tables", "scenes", "links"):
        sub.add_parser(label).add_argument("filter", nargs="?", default="")
    deps = sub.add_parser("deps", help="Direct dependencies of a resource")
    deps.add_argument("path")
    deps.add_argument("--reverse", action="store_true", help="List bundles that use this resource")
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be positive")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        conn = connect(args.db)
        if args.action == "browse":
            try:
                browse(conn, args.limit or 15)
            finally:
                conn.close()
            return
        if args.action == "search":
            rows = search(conn, args.term, args.table, args.limit or 15)
        elif args.action == "get":
            rows = lookup(conn, args.table, args.id)
        elif args.action == "deps":
            rows = resource_links(conn, args.path, args.limit or 100, args.reverse)
        else:
            sql = {
                "tables": "SELECT table_name, row_count, status FROM datasets WHERE instr(table_name, ?) ORDER BY table_name",
                "scenes": "SELECT build_index, path, bytes FROM scenes WHERE instr(lower(path), ?) ORDER BY build_index",
                "links": ("SELECT * FROM relationships WHERE instr(source_table || '.' || source_field || ' ' || "
                          "target_table, ?) ORDER BY source_table, source_field"),
            }[args.action]
            rows = conn.execute(sql + " LIMIT ?", (args.filter.lower(), args.limit or -1))
        count = 0
        for row in rows:
            print(json.dumps(dict(row), ensure_ascii=False))
            count += 1
        if not count:
            print("No matching records.", file=sys.stderr)
        conn.close()
    except (sqlite3.Error, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
