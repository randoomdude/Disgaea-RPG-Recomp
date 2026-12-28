"""Compare every SQLite record with a fresh read of the archived Unity arrays."""
import argparse
from contextlib import closing
import gc
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
import zipfile

from database import bundle_rows
from offline import DATABASE, connect, identifier as q
from snapshot import MANIFEST, dependencies, selected, verify


def compare_table(db, table, array, records):
    name = table["table_name"]
    if table["row_count"] != len(records) or array != table["array_name"]:
        raise ValueError(f"Different array or row count in {name}")
    rows = db.execute(f"SELECT * FROM {q(name)} ORDER BY _row")
    fields = [col[0] for col in rows.description[1:]]
    if records and set(fields) != records[0].keys():
        raise ValueError(f"Different columns in {name}")
    types = dict(db.execute("SELECT field,storage FROM fields WHERE table_name=?", (name,)))
    for index, (source, row) in enumerate(zip_longest(records, rows), 1):
        if row is None or source is None or row[0] != index:
            raise ValueError(f"Missing or out-of-order row {name} #{index}")
        for field, value in zip(fields, row[1:]):
            if types[field] == "json" and value is not None:
                value = json.loads(value)
            if types[field] == "decimal" and value is not None:
                value = int(value)
            if source[field] != value:
                raise ValueError(f"Value mismatch in {name} #{index}, column {field}")


def check(db, source):
    with source.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    if dict(db.execute("SELECT * FROM metadata"))["snapshot_sha256"] != digest:
        raise ValueError("Database and archive are from different captures")
    with zipfile.ZipFile(source) as z:
        catalog, info = verify(z)
        build = json.loads(z.read("build.json"))
        if build["scenes"] != [s[0] for s in db.execute("SELECT path FROM scenes ORDER BY build_index")]:
            raise ValueError("Scene order mismatch")
        if build["base_files"] != dict(db.execute("SELECT path,bytes FROM base_files")):
            raise ValueError("Base file inventory mismatch")
        resources = db.execute("SELECT path,bytes,unity_hash,archived_sha256 FROM resources")
        expected = {n: (b["size"], b["hash"], info["checksums"].get(n)) for n, b in catalog.items()}
        if expected != {r[0]: tuple(r[1:]) for r in resources}:
            raise ValueError("Resource list mismatch")
        edges = set(dependencies(z.read(MANIFEST), catalog))
        for row in db.execute("SELECT bundle,dependency FROM dependencies"):
            edges.remove(tuple(row))
        if edges:
            raise ValueError("Missing manifest dependencies")
        tables = {r["bundle"]: r for r in db.execute("SELECT * FROM datasets")}
        if tables.keys() != selected(catalog):
            raise ValueError("Dataset list mismatch")
        total = 0
        for i, (path, table) in enumerate(tables.items(), 1):
            compare_table(db, table, *bundle_rows(z.read(path)))
            total += table["row_count"]
            if i % 50 == 0:
                gc.collect()
                print(f"Checked {i} tables", flush=True)
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute(
            "PRAGMA foreign_key_check").fetchone():
        raise ValueError("Database integrity error")
    print(f"Checked all {total:,} rows, {len(tables)} tables, scenes and resource manifest.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--db", type=Path, default=DATABASE)
    args = parser.parse_args()
    with closing(connect(args.db)) as connection:
        check(connection, args.snapshot)
