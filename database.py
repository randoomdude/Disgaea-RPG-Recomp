"""Build a searchable offline SQLite database from a verified snapshot ZIP."""
import argparse
from collections import Counter
import gc
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import zipfile

import UnityPy

from check_links import LINKS
from offline import DATABASE, identifier as q, normalize
from snapshot import CATALOG, MANIFEST, dependencies, selected, verify


SCHEMA = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE resources(path TEXT PRIMARY KEY, category TEXT, bytes INTEGER, cached_bytes INTEGER,
                       phase TEXT, unity_hash TEXT, crc INTEGER, archived_sha256 TEXT);
CREATE INDEX resources_category ON resources(category);
CREATE TABLE dependencies(bundle TEXT REFERENCES resources(path), dependency TEXT REFERENCES resources(path),
                          PRIMARY KEY(bundle, dependency)) WITHOUT ROWID;
CREATE INDEX dependency_reverse ON dependencies(dependency,bundle);
CREATE TABLE base_files(path TEXT PRIMARY KEY, bytes INTEGER, scene_index INTEGER REFERENCES scenes(build_index));
CREATE TABLE scenes(build_index INTEGER PRIMARY KEY, path TEXT UNIQUE, parts INTEGER, bytes INTEGER);
CREATE TABLE datasets(table_name TEXT PRIMARY KEY, bundle TEXT UNIQUE REFERENCES resources(path),
                      status TEXT, array_name TEXT, row_count INTEGER, key_field TEXT);
CREATE TABLE fields(table_name TEXT REFERENCES datasets(table_name), field TEXT, storage TEXT,
                    PRIMARY KEY(table_name, field));
CREATE TABLE relationships(source_table TEXT REFERENCES datasets(table_name), source_field TEXT,
                           target_table TEXT REFERENCES datasets(table_name), basis TEXT,
                           linked INTEGER, empty INTEGER, unresolved INTEGER, distinct_targets INTEGER,
                           PRIMARY KEY(source_table, source_field));
CREATE TABLE unresolved_links(source_table TEXT, source_field TEXT, source_id, missing_id,
                              FOREIGN KEY(source_table,source_field)
                              REFERENCES relationships(source_table,source_field));
CREATE VIRTUAL TABLE search_text USING fts5(
    body, source UNINDEXED, record_id UNINDEXED, field UNINDEXED, value UNINDEXED,
    tokenize='trigram', columnsize=0
);
"""


def insert_catalog(db, archive, catalog, info):
    build = json.loads(archive.read("build.json"))
    cached = json.loads(archive.read("sizes.json"))
    meta = {k: build[k] for k in ("package", "version", "unity", "base_sha256")}
    meta.update(captured_utc=info["captured_utc"], catalog_sha256=info["checksums"][CATALOG])
    db.executemany("INSERT INTO metadata VALUES(?,?)", meta.items())
    db.executemany("INSERT INTO resources VALUES(?,?,?,?,?,?,?,?)", (
        (n, n.partition("/")[0], b["size"], cached[n], b["downloadTiming"], b["hash"],
         b["crc"], info["checksums"].get(n)) for n, b in catalog.items()))
    db.executemany("INSERT INTO dependencies VALUES(?,?)",
                   dependencies(archive.read(MANIFEST), catalog))
    files = []
    lengths, parts = Counter(), Counter()
    for name, size in build["base_files"].items():
        level = re.fullmatch(r"assets/bin/Data/level(\d+)(?:\.split\d+)?", name)
        idx = int(level[1]) if level else None
        files.append((name, size, idx))
        if idx is not None:
            lengths[idx] += size
            parts[idx] += 1
    db.executemany("INSERT INTO scenes VALUES(?,?,?,?)", (
        (i, name, parts[i], lengths[i]) for i, name in enumerate(build["scenes"])))
    db.executemany("INSERT INTO base_files VALUES(?,?,?)", files)
    for source, column in (("resources", "path"), ("base_files", "path"), ("scenes", "build_index")):
        db.executemany("INSERT INTO search_text VALUES(?,?,?,?,?)", (
            (normalize(path), source, key, "path", path)
            for key, path in db.execute(f"SELECT {column},path FROM {source}")))


def bundle_rows(data):
    arrays = []
    objects = 0
    env = UnityPy.load(data)
    for obj in env.objects:
        if obj.type.name == "MonoBehaviour":
            objects += 1
            tree = obj.read_typetree()
            arrays.extend((key, val) for key, val in tree.items() if isinstance(val, list))
    if objects != 1 or len(arrays) > 1:
        raise ValueError("Ambiguous Unity table structure")
    return arrays[0] if arrays else (None, [])


def table_name(path):
    group, _, base = path.partition("/")
    return ("m_" if group == "masters" else "gt_") + re.sub("[^a-z0-9_]", "_", base.lower())


def classify(rows, key):
    kinds = {type(row[key]) for row in rows if row[key] is not None}
    if kinds <= {int, bool}:
        if any(row[key] is not None and not -(2**63) <= row[key] < 2**63 for row in rows):
            return "decimal"
        return "integer"
    if kinds == {float}:
        return "real"
    if kinds == {str}:
        return "text"
    return "json"


def json_cell(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def insert_dataset(db, path, array, rows):
    name = table_name(path)
    status = "no_list" if array is None else "populated" if rows else "empty_list"
    columns = list(rows[0]) if rows else []
    if rows and any(r.keys() != rows[0].keys() for r in rows):
        raise ValueError(f"Nonuniform rows in {path}")
    pk = ("id" if "id" in columns else "guid") if rows else None
    if rows and (pk not in columns or any(row[pk] is None for row in rows)):
        raise ValueError(f"Missing key in {path}")
    db.execute("INSERT INTO datasets VALUES(?,?,?,?,?,?)", (name, path, status, array, len(rows), pk))
    types = {col: classify(rows, col) for col in columns}
    db.executemany("INSERT INTO fields VALUES(?,?,?)", ((name, c, t) for c, t in types.items()))
    definitions = ["_row INTEGER PRIMARY KEY"]
    for col, kind in types.items():
        affinity = "text" if kind in ("json", "decimal") else kind
        definitions.append(q(col) + " " + affinity + (" NOT NULL UNIQUE" if col == pk else ""))
    db.execute(f"CREATE TABLE {q(name)} ({','.join(definitions)}) STRICT")
    if not rows:
        return
    # Keep one-based array order independently of the game's own IDs.
    convert = {col: json_cell if kind == "json" else str for col, kind in types.items()
               if kind in ("json", "decimal")}

    def values():
        for i, row in enumerate(rows, 1):
            yield (i, *(convert[c](row[c]) if c in convert and row[c] is not None else row[c]
                        for c in columns))

    placeholders = ",".join("?" for _ in definitions)
    db.executemany(f"INSERT INTO {q(name)} VALUES({placeholders})", values())
    texts = [c for c in columns if types[c] == "text"]
    if texts:
        # FTS stores the lookup key too, so preserve oversized IDs there as decimal text.
        record_key = convert.get(pk, lambda value: value)
        db.executemany("INSERT INTO search_text VALUES(?,?,?,?,?)", (
            (normalize(row[c]), name, record_key(row[pk]), c, row[c]) for row in rows for c in texts
            if row[c] and row[c].strip()))
    if db.execute(f"SELECT count(*) FROM {q(name)}").fetchone()[0] != len(rows):
        raise ValueError(f"Row count failed for {name}")


def candidates(db):
    targets = {name[2:]: name for name, in db.execute(
        "SELECT table_name FROM datasets WHERE key_field='id' AND table_name GLOB 'm_*'")}
    for source, field in db.execute(
            "SELECT table_name, field FROM fields WHERE storage='integer' ORDER BY 1,2"):
        explicit = LINKS.get(source[2:], {}).get(field)
        match = re.search(r"(?:^|_)m_([a-z0-9_]+)_id(?:_sub_\d+)?$", field)
        target = explicit or (match[1].replace("_", "") if match else None)
        if target in targets:
            yield source, field, targets[target], "historical" if explicit else "name"


def relationships(db):
    for source, field, target, basis in list(candidates(db)):
        column = f"s.{q(field)}"
        join = f" FROM {q(source)} s LEFT JOIN {q(target)} t ON t.id={column} AND {column}!=0"
        db.execute(f"CREATE INDEX {q('ref_' + source + '__' + field)} ON {q(source)}({q(field)})")
        total, linked, empty, distinct = db.execute(
            f"SELECT count(*),count(t.id),sum({column} IS NULL OR {column}=0),count(DISTINCT t.id)"
            + join).fetchone()
        missing = total - linked - empty
        db.execute("INSERT INTO relationships VALUES(?,?,?,?,?,?,?,?)",
                   (source, field, target, basis, linked, empty, missing, distinct))
        if missing:
            db.execute(f"INSERT INTO unresolved_links SELECT ?,?,s.id,{column}" + join
                       + f" WHERE {column}!=0 AND t.id IS NULL", (source, field))


def validate(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Broken reference in database catalog")
    db.execute("INSERT INTO search_text(search_text) VALUES('integrity-check')")
    missing, = db.execute("SELECT coalesce(sum(unresolved),0) FROM relationships").fetchone()
    if missing != db.execute("SELECT count(*) FROM unresolved_links").fetchone()[0]:
        raise ValueError("Relationship counts disagree")


def build(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp, zipfile.ZipFile(source) as archive:
        catalog, info = verify(archive)
        pending = Path(tmp) / "pending.sqlite3"
        db = sqlite3.connect(pending)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(SCHEMA)
            with source.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            db.execute("INSERT INTO metadata VALUES('snapshot_sha256',?)", (digest,))
            insert_catalog(db, archive, catalog, info)
            print("Catalog and scene files indexed.", flush=True)
            for i, path in enumerate(sorted(selected(catalog)), 1):
                insert_dataset(db, path, *bundle_rows(archive.read(path)))
                if i % 25 == 0:
                    gc.collect()
                    print(f"Loaded {i} bundles.", flush=True)
            relationships(db)
            db.execute("INSERT INTO search_text(search_text) VALUES('optimize')")
            db.execute("ANALYZE")
            db.commit()
            validate(db)
            db.commit()
        finally:
            db.close()
        pending.replace(destination)
    print("Verified", destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--out", type=Path, default=DATABASE)
    args = parser.parse_args()
    if args.out.suffix.lower() not in (".sqlite", ".sqlite3", ".db"):
        parser.error("--out must be a SQLite database path")
    build(args.snapshot, args.out)
