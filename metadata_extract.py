"""Read stock IL2CPP v31 metadata and compare master bundle schemas offline."""
import argparse
from collections import Counter, defaultdict
import gc
import json
from pathlib import Path
import re
import sqlite3
import struct
import tempfile

import UnityPy

from compare_dmm import DEFAULT_CACHE, OUT, write_csv
from snapshot import CATALOG, catalog_from, sha
from unity_code import GAME, Metadata31, qualified

DEFAULT_DATA = Path.home() / "DisgaeaRPG/DisgaeaRPG_Data"
EXCLUDED = re.compile(r"Org\.BouncyCastle|GameGuard|AppGuard|App\.Fuji\.Dmm|Unagi\.Payment", re.I)
SENSITIVE = re.compile(
    r"bouncycastle|guard|dmm|unagi|payment|billing|purchase|receipt|crypto|cipher|"
    r"encrypt|decrypt|security|anti.?cheat|auth|password|token|secret|session|signature|"
    r"private.?key|public.?key|certificate|cookie|login|oauth|checksum|hash|rsa|sha256|drm|"
    r"gamemon|gamehack|speedhack|nprotect|mycard|dpoint|fsubscription|transaction|"
    r"product|buy_stone|amazon|itunes|_pay_|keypair|consumer_key|fuji_key|rgbKey|"
    r"^HKEY_|^MONO_|^ssl_|^tls_|^/(?:etc|lib|usr)/", re.I)
API_NS = {"Request", "Response", "ConnectionData", "Cloverlab.ConnectionDatas"}
CATEGORIES = ("api_endpoints", "scene_names", "asset_paths", "playerprefs_or_keys")


def compressed_uint(buf, pos):
    b = buf[pos]
    if b < 128:
        return b
    if b < 192:
        return ((b & 63) << 8) | buf[pos + 1]
    if b < 224:
        return struct.unpack_from(">I", buf, pos)[0] & 0x1fffffff
    if b == 240:
        return struct.unpack_from("<I", buf, pos + 1)[0]
    if b >= 254:
        return 0xffffff00 | b
    raise ValueError("Invalid compressed integer prefix")


def decode(buf, pos, kind):
    if kind in ("System.Int32", "System.UInt32"):
        u = compressed_uint(buf, pos)
        if kind == "System.UInt32":
            return u
        return -2147483648 if u == 0xffffffff else (u >> 1) ^ -(u & 1)
    formats = {"System.Byte": "B", "System.SByte": "b", "System.Int16": "h",
               "System.UInt16": "H", "System.Int64": "q", "System.UInt64": "Q"}
    return struct.unpack_from("<" + formats[kind], buf, pos)[0]


class Metadata(Metadata31):
    def __init__(self, data):
        super().__init__(data)
        self.byval = {t[2]: i for i, t in enumerate(self.types)}
        self.params = self.records(10, "<iIi")
        self.props = self.records(4, "<iiiII")
        self.defaults = {i: p for i, _, p in self.records(7, "<iii") if p >= 0}
        self.image = {}
        for r in self.images:
            self.span(self.types, r[2], r[3])
            self.image.update(dict.fromkeys(range(r[2], r[2]+r[3]), self.string(r[0])))
        self.game = [i for i in self.image if self.image[i] == GAME + ".dll"]
        self.names = [self.full_name(i) for i in range(len(self.types))]

    def full_name(self, i):
        t = self.types[i]
        name = self.string(t[0])
        if t[3] in self.byval:
            return self.full_name(self.byval[t[3]]) + "+" + name
        return qualified(self.string(t[1]), name)

    def resolve(self, index):
        if index < 0:
            return None
        return self.names[self.byval[index]] if index in self.byval else f"Type#{index}"

    def chain(self, i):
        seen = set()
        while i is not None:
            if i in seen:
                raise ValueError("Cyclic inheritance")
            seen.add(i)
            yield i
            i = self.byval.get(self.types[i][4])

    def section(self, index):
        off, size = self.sections[index]
        return memoryview(self.data)[off:off+size]

    def literals(self):
        buf = self.section(1)
        for idx, (size, pos) in enumerate(self.records(0, "<II")):
            if pos + size > len(buf):
                raise ValueError("Literal outside section")
            try:
                value = bytes(buf[pos:pos+size]).decode("utf-8")
            except UnicodeDecodeError:
                continue
            if value and value.isprintable():
                yield idx, value

    def members(self, i):
        t = self.types[i]
        fields = [dict(name=self.string(f[0]), type_name=self.resolve(f[1]))
                  for f in self.span(self.fields, t[8], t[18])]
        methods = []
        for m in self.span(self.methods, t[9], t[16]):
            if m[1] != i:
                raise ValueError("Method ownership mismatch")
            params = [dict(name=self.string(p[0]), type_name=self.resolve(p[2]))
                      for p in self.span(self.params, m[4], m[10])]
            methods.append(dict(name=self.string(m[0]), return_type=self.resolve(m[2]), params=params))
        props = []
        for name, get, put, _, _ in self.span(self.props, t[11], t[17]):
            props.append(dict(name=self.string(name),
                              getter_type=methods[get]["return_type"] if get >= 0 else None,
                              setter_type=methods[put]["params"][-1]["type_name"] if put >= 0 else None))
        return fields, props, methods

    def enum_rows(self):
        buf = self.section(8)
        for i in self.game:
            t = self.types[i]
            if not t[24] & 2:
                continue
            kind = self.resolve(t[5])
            for j, f in enumerate(self.span(self.fields, t[8], t[18]), t[8]):
                name = self.string(f[0])
                if name != "value__" and j in self.defaults:
                    yield dict(type_id=i, full_name=self.names[i], underlying_type=kind,
                               member_name=name, value=decode(buf, self.defaults[j], kind))


def category(s):
    if len(s) > 256 or EXCLUDED.search(s) or SENSITIVE.search(s):
        return None
    if re.fullmatch(r"(?i)(?:assets?|resources|assetbundles?|masters|prefabs?|sprites?|textures?|sounds?|images?|ui|icons?|effects?|fonts?|scenes?)/[\w./{} -]+|[\w./{} -]+\.(?:png|jpg|prefab|unity|asset|wav|ogg|ab|bundle)", s):
        return "asset_paths"
    if re.fullmatch(r"/?api/v\d+(?:/[\w{}-]+)*|/?[a-z][a-z0-9_-]*/[a-z][a-z0-9_-]*", s):
        return "api_endpoints"
    if re.fullmatch(r"(?:[a-z0-9_]+_scene|Scene[A-Z_]\w*|[A-Za-z_]\w*Scene(?:_\w+)?)", s):
        return "scene_names"
    if re.fullmatch(r"(?i:[\w.-]*(?:prefs?|_key|_setting|_volume|_enabled|_flag|_save)[\w.-]*)|[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+|[A-Za-z]\w+Key", s):
        return "playerprefs_or_keys"


def normalize(s):
    return re.sub("[^a-z0-9]", "", s.lower())


def catalogs(meta, endpoints):
    lookup = defaultdict(list)
    for path in endpoints:
        lookup[normalize(re.sub(r"^/?api/v\d+/?", "", path))].append(path)
    api, state = [], []
    for i in meta.game:
        t = meta.types[i]
        ns, name = meta.string(t[1]), meta.string(t[0])
        full = meta.names[i]
        if EXCLUDED.search(full):
            continue
        is_api = (any(full.startswith(x + ".") for x in API_NS) or
                  (not ns and t[3] < 0 and name.endswith(("RequestData", "ResponseData", "ConnectionData"))))
        is_state = re.fullmatch(r".*UserData|(?:Player|After).*Data|GachaSumData|UserData.*", name)
        if not (is_api or is_state):
            continue
        chain = list(meta.chain(i))
        if any(EXCLUDED.search(meta.names[j]) for j in chain):
            continue
        row = dict(type_id=i, full_name=full, inheritance=[meta.names[j] for j in chain],
                   fields=[], properties=[])
        for j in reversed(chain):
            fields, props, methods = meta.members(j)
            for key, items in (("fields", fields), ("properties", props)):
                row[key].extend(dict(declared_by=meta.names[j], **x) for x in items
                                if not EXCLUDED.search(json.dumps(x)))
        if is_state:
            state.append(row)
        if is_api:
            stem = re.sub(r"(?:Request|Response|Connection)(?:Data)?$", "", name)
            api.append(dict(**row, methods=[m for m in methods if not EXCLUDED.search(json.dumps(m))],
                            endpoint_candidates=lookup.get(normalize(stem), [])))
    return api, state


def models(cache, meta):
    raw = (cache / CATALOG).read_bytes()
    classes = defaultdict(list)
    for i in meta.game:
        classes[meta.string(meta.types[i][0])].append(i)
    for idx, path in enumerate(sorted(catalog_from(raw))):
        if not path.startswith("masters/"):
            continue
        if not re.fullmatch(r"masters/[\w. -]+", path) or path in ("masters/.", "masters/.."):
            raise ValueError("Invalid master path")
        env = UnityPy.load((cache / "assetbundle" / path).read_bytes())
        obj, = (o for o in env.objects if o.type.name == "MonoBehaviour")
        node = next((n for n in obj.serialized_type.node.m_Children if n.m_Name == "DataList"), None)
        model, chain, serialized, declared, count = "", [], set(), set(), 0
        if node:
            element = node.m_Children[0].m_Children[-1]
            model = element.m_Type
            serialized = {c.m_Name for c in element.m_Children}
            count = len(obj.read_typetree()["DataList"])
            if len(classes[model]) == 1:
                for i in meta.chain(classes[model][0]):
                    chain.append(meta.names[i])
                    declared.update(f["name"] for f in meta.members(i)[0])
        yield dict(bundle=path, status=("populated" if count else "empty_list") if node else "no_datalist",
                   model=model, inheritance=" -> ".join(chain), row_count=count,
                   serialized_fields=len(serialized), declared_fields=len(declared),
                   matched=len(serialized & declared),
                   missing_from_declaration=";".join(sorted(serialized - declared)),
                   declaration_only=";".join(sorted(declared - serialized)))
        if idx % 20 == 0:
            gc.collect()
    if (cache / CATALOG).read_bytes() != raw:
        raise RuntimeError("Catalog changed during extraction")


def database(path, meta, enums, strings):
    db = sqlite3.connect(path)
    try:
        db.executescript("""
            CREATE TABLE types(id INTEGER PRIMARY KEY, image TEXT, namespace TEXT, name TEXT,
                full_name TEXT, declaring_type TEXT, parent_type TEXT, is_value_type INTEGER,
                is_enum INTEGER, enum_underlying_type TEXT, field_count INTEGER,
                property_count INTEGER, method_count INTEGER);
            CREATE TABLE fields(type_id INTEGER, name TEXT, type_name TEXT, ordinal INTEGER);
            CREATE TABLE properties(type_id INTEGER, name TEXT, getter_type TEXT, setter_type TEXT);
            CREATE TABLE methods(type_id INTEGER, name TEXT, return_type TEXT, params_json TEXT, param_count INTEGER);
            CREATE TABLE enums(type_id INTEGER, full_name TEXT, underlying_type TEXT, member_name TEXT, value INTEGER);
            CREATE TABLE strings(idx INTEGER PRIMARY KEY, category TEXT, value TEXT);
        """)
        for i, image in meta.image.items():
            t = meta.types[i]
            fields, props, methods = meta.members(i)
            db.execute("INSERT INTO types VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (i, image, meta.string(t[1]), meta.string(t[0]), meta.names[i],
                        meta.resolve(t[3]), meta.resolve(t[4]), bool(t[24]&1), bool(t[24]&2),
                        meta.resolve(t[5]) if t[24]&2 else None, t[18], t[17], t[16]))
            db.executemany("INSERT INTO fields VALUES(?,?,?,?)",
                           ((i, f["name"], f["type_name"], j) for j, f in enumerate(fields)))
            db.executemany("INSERT INTO properties VALUES(?,?,?,?)",
                           ((i, p["name"], p["getter_type"], p["setter_type"]) for p in props))
            db.executemany("INSERT INTO methods VALUES(?,?,?,?,?)",
                           ((i, m["name"], m["return_type"], json.dumps(m["params"], ensure_ascii=False),
                             len(m["params"])) for m in methods))
        db.executemany("INSERT INTO enums VALUES(:type_id,:full_name,:underlying_type,:member_name,:value)", enums)
        db.executemany("INSERT INTO strings VALUES(?,?,?)", strings)
        db.executescript("""
            CREATE INDEX type_name ON types(full_name);
            CREATE INDEX image_ns ON types(image,namespace);
            CREATE INDEX field_owner ON fields(type_id,name);
            CREATE INDEX property_owner ON properties(type_id,name);
            CREATE INDEX method_owner ON methods(type_id,name);
            CREATE INDEX enum_owner ON enums(type_id,member_name);
            CREATE INDEX enum_name ON enums(full_name,value);
            CREATE INDEX string_category ON strings(category,value);
        """)
        return {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("types", "fields", "properties", "methods", "enums", "strings")}
    finally:
        db.close()


def save_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def extract(data, cache, dest):
    meta = Metadata((data / "il2cpp_data/Metadata/global-metadata.dat").read_bytes())
    enums = list(meta.enum_rows())
    # Keep memberless declarations visible without inventing a database member.
    owners = {row["type_id"] for row in enums}
    empty = [dict(type_id=i, full_name=meta.names[i], underlying_type=meta.resolve(meta.types[i][5]),
                  member_name=None, value=None) for i in meta.game if meta.types[i][24]&2 and i not in owners]
    save_json(dest / "enums.json", enums + empty)
    write_csv(dest / "enums.csv", enums + empty)
    groups = {k: [] for k in CATEGORIES}
    strings = []
    filtered = 0
    for idx, s in meta.literals():
        if EXCLUDED.search(s) or SENSITIVE.search(s):
            filtered += 1
        key = category(s)
        if key:
            strings.append((idx, key, s))
            groups[key].append(s)
    save_json(dest / "strings_categorized.json", groups)
    api, state = catalogs(meta, groups["api_endpoints"])
    save_json(dest / "api_catalog.json", api)
    write_csv(dest / "api_catalog.csv", [
        {k: json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v for k, v in row.items()}
        for row in api])
    save_json(dest / "player_state.json", state)
    counts = database(dest / "metadata.sqlite3", meta, enums, strings)
    rows = list(models(cache, meta))
    write_csv(dest / "models_resolved.csv", rows)
    populated = [r for r in rows if r["status"] == "populated"]
    matches = sum(bool(r["serialized_fields"]) and not r["missing_from_declaration"] for r in populated)
    summary = dict(
        metadata_sha256=sha(meta.data), sqlite_rows=counts, assembly_csharp_types=len(meta.game),
        enum_types=sum(bool(meta.types[i][24]&2) for i in meta.game), enum_members=len(enums),
        enum_export_rows=len(enums)+len(empty), enums_without_values=len(empty),
        unresolved_field_types=sum(f[1] not in meta.byval for f in meta.fields),
        literal_records=meta.sections[0][1]//8, categories={k: len(v) for k, v in groups.items()},
        api_types=len(api), api_with_candidates=sum(bool(r["endpoint_candidates"]) for r in api),
        player_state_types=len(state),
        excluded_game_types=Counter(m.group().lower() for i in meta.game if (m := EXCLUDED.search(meta.names[i]))),
        filtered_printable_literals=filtered,
        note="Literal ownership is unavailable. Categories and exclusions use text patterns. Endpoint candidates use normalized name equality. Type# denotes an unresolved type index.",
        models_resolved=dict(total=len(rows), statuses=Counter(r["status"] for r in rows),
                             populated_matches=matches, match_rate=matches/len(populated) if populated else None,
                             exact_field_sets=sum(bool(r["serialized_fields"]) and not r["missing_from_declaration"]
                                                  and not r["declaration_only"] for r in populated)))
    save_json(dest / "extract_summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--out", type=Path, default=OUT / "extracted")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out) as tmp:
        dest = Path(tmp)
        summary = extract(args.data, args.cache, dest)
        # Same-volume atomic file replacements, publishing the summary last.
        for file in sorted(dest.iterdir(), key=lambda p: p.name == "extract_summary.json"):
            file.replace(args.out / file.name)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
