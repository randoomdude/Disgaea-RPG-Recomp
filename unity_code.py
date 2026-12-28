"""Compare serialized scripts and scene bindings, and read stock Windows IL2CPP v31 declarations."""
import argparse
from collections import Counter, defaultdict
import gc
import io
import json
from pathlib import Path
import struct
import tempfile
import zipfile

import UnityPy

from compare_dmm import DEFAULT_CACHE, OUT, write_csv
from inventory import PACKAGE
from snapshot import CATALOG, catalog_from, sha

GAME = "Assembly-CSharp"
FOCUS = {"GachaEngine", "GachaTopController", "GachaController", "GachaEffectEngine",
         "PanelGachaResult", "GachaResultCharaController", "HomeCharacterController",
         "BattleEngine", "StoryEngine", "PartyEngine", "CharacterContainer", "GachaContainer",
         "MasterGachaData", "MasterGachaLotData", "MasterGachaGroupItemData", "MasterCharacterData"}


def qualified(namespace, name):
    return f"{namespace}.{name}" if namespace else name


class Metadata31:
    """Small fixed-layout reader for the Windows build. Reads no executable instructions."""
    def __init__(self, data):
        self.data = data
        if len(data) < 256 or struct.unpack_from("<II", data) != (0xFAB11BAF, 31):
            raise ValueError("Expected a standard Unity metadata v31 file")
        self.sections = list(struct.iter_unpack("<II", data[8:256]))
        if any(off + size > len(data) for off, size in self.sections):
            raise ValueError("Invalid metadata section")
        self.strings, self.length = self.sections[2]
        # Type, method, field and image definitions. Sizes are specific to this layout.
        self.types = self.records(19, "<16i8H2I")
        self.methods = self.records(5, "<7i4H")
        self.fields = self.records(11, "<iii")
        self.images = self.records(20, "<10i")

    def records(self, section, fmt):
        off, size = self.sections[section]
        if size % struct.calcsize(fmt):
            raise ValueError(f"Unsupported v31 layout for section {section}")
        return list(struct.iter_unpack(fmt, memoryview(self.data)[off:off+size]))

    def string(self, index):
        if not 0 <= index < self.length:
            raise ValueError("Invalid name index")
        offset = self.strings + index
        end = self.data.index(0, offset, self.strings + self.length)
        return self.data[offset:end].decode("utf-8")

    @staticmethod
    def span(records, start, count):
        if not count:
            return ()
        if start < 0 or start + count > len(records):
            raise ValueError("Invalid declaration range")
        return records[start:start+count]

    def declarations(self):
        image, = (r for r in self.images if self.string(r[0]) == GAME + ".dll")
        for i, typ in enumerate(self.span(self.types, image[2], image[3]), image[2]):
            fields = self.span(self.fields, typ[8], typ[18])
            methods = self.span(self.methods, typ[9], typ[16])
            if (typ[-1] >> 24 != 2 or any(m[1] != i or m[6] >> 24 != 6 for m in methods)
                    or any(f[2] >> 24 != 4 for f in fields)):
                raise ValueError("Declaration ownership or token mismatch")
            yield dict(name=self.string(typ[0]), namespace=self.string(typ[1]), nested=typ[3] >= 0,
                       fields=[self.string(f[0]) for f in fields],
                       methods=[(self.string(m[0]), m[-1]) for m in methods])


def android_reader(xapk):
    with zipfile.ZipFile(xapk) as outer:
        base = outer.read(PACKAGE + ".apk")
    archive = zipfile.ZipFile(io.BytesIO(base))
    files = set(archive.namelist())

    def read(name):
        path = "assets/bin/Data/" + name
        if path in files:
            return archive.read(path)
        count = sum(f.startswith(path + ".split") for f in files)
        if not count:
            raise FileNotFoundError(name)
        return b"".join(archive.read(f"{path}.split{i}") for i in range(count))

    return read, sha(base)


def build(read):
    env = UnityPy.load(read("globalgamemanagers"))
    settings = next(o.read() for o in env.objects if o.type.name == "BuildSettings")
    player = next(o.read_typetree() for o in env.objects if o.type.name == "PlayerSettings")
    return dict(version=player["bundleVersion"], unity=settings.m_Version, scenes=settings.scenes)


def scripts(read):
    env = UnityPy.load(read("globalgamemanagers.assets"))
    result = {}
    for obj in env.objects:
        if obj.type.name == "MonoScript":
            s = obj.read_typetree()
            key = (s["m_AssemblyName"].removesuffix(".dll"), qualified(s["m_Namespace"], s["m_ClassName"]))
            prop = bytes(s["m_PropertiesHash"][f"bytes[{i}]"] for i in range(16))
            result[obj.path_id] = key, prop.hex(), s["m_ExecutionOrder"]
    return result


def scene(read, index, registry):
    env = UnityPy.load(read(f"level{index}"))
    objects = Counter()
    components = Counter()
    unresolved = 0
    for obj in env.objects:
        objects[obj.type.name] += 1
        if obj.type.name != "MonoBehaviour":
            continue
        ref = obj.parse_monobehaviour_head().m_Script
        externals = obj.assets_file.externals
        if (0 < ref.m_FileID <= len(externals) and
                externals[ref.m_FileID - 1].path == "globalgamemanagers.assets"
                and ref.m_PathID in registry):
            components[registry[ref.m_PathID][0]] += 1
        else:
            unresolved += 1
    return objects, components, unresolved


def compare_scenes(readers, registries, scenes, dest):
    summary, links = [], []
    for i, path in enumerate(scenes):
        (oa, ca, ua), (ow, cw, uw) = [scene(read, i, reg) for read, reg in zip(readers, registries)]
        summary.append(dict(index=i, scene=path, android_behaviours=oa["MonoBehaviour"],
                            dmm_behaviours=ow["MonoBehaviour"], android_unresolved=ua, dmm_unresolved=uw,
                            same_object_counts=oa == ow, same_component_counts=ca == cw))
        for assembly, name in sorted(ca.keys() | cw.keys()):
            key = assembly, name
            links.append(dict(index=i, scene=Path(path).stem, assembly=assembly, script=name,
                              android=ca[key], dmm=cw[key]))
        if i % 10 == 9:
            print(f"Compared {i+1} scenes", flush=True)
            gc.collect()
    write_csv(dest / "scenes.csv", summary)
    write_csv(dest / "components.csv", links)
    return dict(scenes=len(scenes), same_object_counts=sum(x["same_object_counts"] for x in summary),
                same_component_counts=sum(x["same_component_counts"] for x in summary),
                unresolved=sum(x["android_unresolved"] + x["dmm_unresolved"] for x in summary),
                android_behaviours=sum(x["android_behaviours"] for x in summary),
                dmm_behaviours=sum(x["dmm_behaviours"] for x in summary))


def compare_scripts(registries, dest):
    by_platform = []
    for registry in registries:
        names = defaultdict(Counter)
        for key, prop, order in registry.values():
            names[key][prop, order] += 1
        by_platform.append(names)
    a, b = by_platform
    rows = []
    for key in sorted(a.keys() | b.keys()):
        rows.append(dict(assembly=key[0], script=key[1], android=sum(a[key].values()),
                         dmm=sum(b[key].values()), same_signature=a[key] == b[key],
                         has_property_hash=any(p != "0"*32 for p, _ in a[key].keys() | b[key].keys())))
    write_csv(dest / "scripts.csv", rows)
    project = [r for r in rows if r["assembly"] == GAME]
    return dict(android_scripts=len(registries[0]), dmm_scripts=len(registries[1]),
                android_game_scripts=sum(r["android"] for r in project),
                dmm_game_scripts=sum(r["dmm"] for r in project),
                common_game_names=sum(bool(r["android"] and r["dmm"]) for r in project),
                matching_game_signatures=sum(r["same_signature"] for r in project),
                android_only=[r["script"] for r in project if not r["dmm"]],
                dmm_only=[r["script"] for r in project if not r["android"]])


def crosswalk(cache, classes, dest):
    # Actual container name from the Unity asset. Row type inferred by naming and field overlap.
    raw = (cache / CATALOG).read_bytes()
    names = sorted(n for n in catalog_from(raw) if n.startswith("masters/"))
    rows = []
    for path in names:
        env = UnityPy.load((cache / "assetbundle" / path).read_bytes())
        objects = list(env.objects)
        containers = [o.read().m_ClassName for o in objects if o.type.name == "MonoScript"]
        container = containers[0] if len(containers) == 1 else ""
        model = "Master" + container.removesuffix("Container") + "Data" if container else ""
        data = next(o.read_typetree() for o in objects if o.type.name == "MonoBehaviour")
        entries = data.get("DataList", [])
        keys = set(entries[0]) if entries else set()
        candidates = classes.get(model, [])
        fields = set(candidates[0]["fields"]) if len(candidates) == 1 else set()
        rows.append(dict(bundle=path, container=container, model_candidate=model, candidates=len(candidates),
                         row_count=len(entries), serialized_fields=len(keys), matched=len(keys & fields),
                         missing_from_declaration=";".join(sorted(keys-fields)),
                         declaration_only=";".join(sorted(fields-keys)) if keys else ""))
    if (cache / CATALOG).read_bytes() != raw:
        raise RuntimeError("Catalog changed while reading tables")
    write_csv(dest / "models.csv", rows)
    return dict(dmm_catalog=sha(raw), populated_tables=sum(bool(r["row_count"]) for r in rows),
                model_matches=sum(bool(r["serialized_fields"]) and r["serialized_fields"] == r["matched"]
                                  for r in rows))


def analyze(xapk, data, cache, dest):
    android, digest = android_reader(xapk)
    readers = [android, lambda name: (data / name).read_bytes()]
    a, b = map(build, readers)
    if a != b:
        raise ValueError("Version, Unity revision or scene list mismatch. Review before comparing by index.")
    metadata = (data / "il2cpp_data/Metadata/global-metadata.dat").read_bytes()
    declarations = list(Metadata31(metadata).declarations())
    classes = defaultdict(list)
    for record in declarations:
        if not record["nested"]:
            classes[record["name"]].append(record)
    focus = [r for r in declarations if not r["nested"] and r["name"] in FOCUS]
    (dest / "focus.json").write_text(json.dumps(focus, indent=2))
    summary = dict(version=a["version"], unity=a["unity"], android_base_sha256=digest,
                   dmm_metadata_sha256=sha(metadata), assembly=GAME, types=len(declarations),
                   methods=sum(len(r["methods"]) for r in declarations),
                   fields=sum(len(r["fields"]) for r in declarations))
    aa, aw = (set(json.loads(read("ScriptingAssemblies.json"))["names"]) for read in readers)
    summary.update(android_only_assemblies=sorted(aa-aw), dmm_only_assemblies=sorted(aw-aa))
    registries = list(map(scripts, readers))
    summary.update(compare_scripts(registries, dest))
    summary.update(compare_scenes(readers, registries, a["scenes"], dest))
    summary.update(crosswalk(cache, classes, dest))
    print(summary, flush=True)
    (dest / "code.json").write_text(json.dumps(summary, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("xapk", type=Path)
    parser.add_argument("--data", type=Path, default=Path.home() / "DisgaeaRPG/DisgaeaRPG_Data")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out) as tmp:
        analyze(args.xapk, args.data, args.cache, Path(tmp))
        for path in Path(tmp).iterdir():
            path.replace(args.out / path.name)
