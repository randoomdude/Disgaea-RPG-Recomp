"""Recover the pinned Unity player object graph and verify its binary representation."""
from collections import Counter, defaultdict
from contextlib import closing
import csv
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import tempfile
import time

import UnityPy

from asset_index import DEFAULT_CACHE, DEST, OUT
from metadata_extract import DEFAULT_DATA
import recover_base_assets as base
from recover_media_and_ui import publish_atomic_set, readonly
from recover_prefab_graph import (
    GameObject, Transform, binary_flag, component_links, file_digest, hierarchy, local_pointer,
    privacy_violation,
)
from recover_scene_graph import (
    pack_text, scan_csv_for_privacy, scan_json_values_for_privacy, scan_sqlite_for_privacy,
    scan_text_file_for_privacy,
)
from snapshot import CATALOG, sha

VERSION = '4.6.4'
BASE_FILES = base.BASE_FILES
JSON_MANIFESTS = (base.RUNTIME, base.ASSEMBLIES)
BINARY_FILES = tuple(name for name in BASE_FILES if name not in JSON_MANIFESTS)
UI_TYPES = ('Canvas', 'CanvasGroup', 'Camera', 'Animator')
TRANSFORM_TYPES = ('Transform', 'RectTransform')
EXPECTED_COUNTS = {
    'allowlisted_files': 75, 'binary_files': 73, 'json_manifests': 2,
    'total_objects': 90_477, 'game_objects': 18_278, 'transforms': 400,
    'rect_transforms': 17_878, 'monobehaviours': 25_480, 'decoded_monobehaviours': 25_335,
}
EXPECTED_UI = dict(zip(UI_TYPES, (463, 84, 9, 392)))
MB_STATUSES = {'decoded', 'header only', 'missing layout', 'unverified_layout', 'excluded'}
SAFE_EXTERNAL = re.compile(
    r'(?:Library/unity default resources|Resources/unity_builtin_extra|'
    r'globalgamemanagers\.assets|resources\.assets|sharedassets(?:[0-9]|[1-6][0-9])\.assets)'
)
SHA256_RE = re.compile(r'[0-9a-f]{64}')
DB_NAME = 'base_graph.sqlite3'
CSV_NAME = 'base_hierarchy_summary.csv'
SUMMARY_NAME = 'base_graph_summary.json'
CS_DIR = 'base_graph'
CS_FILES = ('BaseGraph.cs', 'CheckBaseGraph.cs', 'BaseGraph.csproj', 'BaseGraph.dll',
            'BaseGraph.runtimeconfig.json', 'verified.json')
TEMPLATES = Path(__file__).resolve().with_name('recovery_templates')
ARCHIVE_NAME = 'base_graph.bin'
ARCHIVE_MAGIC = b'BGRF'
ARCHIVE_VERSION = 1
REPORT_FIELDS = ('files', 'game_objects', 'transforms', 'rect_transforms', 'roots', 'max_depth',
                 'components', 'monobehaviours', 'externals', 'roundtrip_bytes')
FILE_COLUMNS = (
    'file_idx', 'file', 'file_redacted', 'sha256', 'bytes', 'is_binary', 'total_objects',
    'game_objects', 'roots', 'max_depth', 'transforms', 'rect_transforms', 'components',
    'monobehaviours', 'decoded_monobehaviours', 'canvases', 'canvas_groups', 'cameras',
    'animators', 'external_count',
)
CSV_COLUMNS = FILE_COLUMNS
REDACTION_FIELDS = ('redacted_files', 'redacted_game_objects', 'redacted_mb_assemblies',
                    'redacted_mb_classes', 'redacted_externals')
ZERO_ERROR_FIELDS = ('read_errors', 'parent_child_mismatches', 'cycles',
                     'component_backref_mismatches', 'monobehaviour_parity_mismatches')

SCHEMA = """
CREATE TABLE source(
    catalog TEXT NOT NULL, metadata TEXT NOT NULL, version TEXT NOT NULL,
    base_manifest_sha256 TEXT NOT NULL
);
CREATE TABLE base_files(
    file_idx INTEGER PRIMARY KEY, file TEXT, file_redacted INTEGER NOT NULL,
    sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, is_binary INTEGER NOT NULL,
    total_objects INTEGER NOT NULL, game_objects INTEGER NOT NULL, roots INTEGER NOT NULL,
    max_depth INTEGER NOT NULL, transforms INTEGER NOT NULL, rect_transforms INTEGER NOT NULL,
    components INTEGER NOT NULL, monobehaviours INTEGER NOT NULL, decoded_monobehaviours INTEGER NOT NULL,
    canvases INTEGER NOT NULL, canvas_groups INTEGER NOT NULL, cameras INTEGER NOT NULL,
    animators INTEGER NOT NULL, external_count INTEGER NOT NULL,
    CHECK ((file_redacted=0 AND file IS NOT NULL AND file!='') OR (file_redacted=1 AND file IS NULL))
);
CREATE TABLE game_objects(
    file_idx INTEGER NOT NULL, path_id INTEGER NOT NULL, name TEXT, name_redacted INTEGER NOT NULL,
    layer INTEGER NOT NULL, tag INTEGER NOT NULL, is_active INTEGER NOT NULL,
    transform_id INTEGER NOT NULL, component_count INTEGER NOT NULL, mb_count INTEGER NOT NULL,
    PRIMARY KEY(file_idx, path_id),
    CHECK ((name_redacted=0 AND name IS NOT NULL AND name!='') OR (name_redacted=1 AND name IS NULL))
);
CREATE TABLE transforms(
    file_idx INTEGER NOT NULL, path_id INTEGER NOT NULL, game_object_id INTEGER NOT NULL,
    is_rect INTEGER NOT NULL CHECK (is_rect IN (0,1)), parent_id INTEGER NOT NULL,
    sibling_index INTEGER NOT NULL, child_count INTEGER NOT NULL, depth INTEGER NOT NULL,
    pos_x REAL NOT NULL, pos_y REAL NOT NULL, pos_z REAL NOT NULL,
    scale_x REAL NOT NULL, scale_y REAL NOT NULL, scale_z REAL NOT NULL,
    anchor_min_x REAL, anchor_min_y REAL, anchor_max_x REAL, anchor_max_y REAL,
    anchored_x REAL, anchored_y REAL, size_x REAL, size_y REAL, pivot_x REAL, pivot_y REAL,
    PRIMARY KEY(file_idx, path_id)
);
CREATE TABLE components(
    file_idx INTEGER NOT NULL, path_id INTEGER NOT NULL, type_name TEXT NOT NULL,
    game_object_id INTEGER, comp_order INTEGER, mb_status TEXT, mb_assembly TEXT, mb_class TEXT,
    mb_assembly_redacted INTEGER NOT NULL, mb_class_redacted INTEGER NOT NULL,
    PRIMARY KEY(file_idx, path_id)
);
CREATE TABLE ui_nodes(
    file_idx INTEGER NOT NULL, path_id INTEGER NOT NULL, type_name TEXT NOT NULL,
    game_object_id INTEGER NOT NULL, render_mode INTEGER, sorting_order INTEGER,
    override_sorting INTEGER, alpha REAL, interactable INTEGER, blocks_raycasts INTEGER,
    camera_depth REAL, clear_flags INTEGER, controller_file_id INTEGER, controller_path_id INTEGER,
    PRIMARY KEY(file_idx, path_id)
);
CREATE TABLE externals(
    file_idx INTEGER NOT NULL, file_id INTEGER NOT NULL, external_path TEXT, path_redacted INTEGER NOT NULL,
    PRIMARY KEY(file_idx, file_id),
    CHECK ((path_redacted=0 AND external_path IS NOT NULL AND external_path!='') OR
           (path_redacted=1 AND external_path IS NULL))
);
CREATE TABLE object_counts(
    file_idx INTEGER NOT NULL, type_name TEXT NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY(file_idx, type_name)
);
CREATE INDEX transforms_parent ON transforms(file_idx, parent_id, sibling_index);
CREATE UNIQUE INDEX components_owner_order ON components(file_idx, game_object_id, comp_order);
CREATE INDEX ui_nodes_owner ON ui_nodes(file_idx, game_object_id);
"""


def local_usernames():
    try:
        login = getpass.getuser()
    except (OSError, KeyError, ImportError):
        login = None
    try:
        home_name = Path.home().name
    except RuntimeError:
        home_name = None
    return tuple(sorted({name for name in (login, home_name, os.environ.get('USERNAME'),
                                           os.environ.get('USER')) if name}))


def redact_text(value, usernames):
    if privacy_violation(value, usernames):
        return None, 1
    return value, 0


def redact_external(value, usernames):
    if not isinstance(value, str) or not SAFE_EXTERNAL.fullmatch(value):
        return None, 1
    return redact_text(value, usernames)


@dataclass(frozen=True)
class FilePin:
    index: int
    name: str
    size: int
    digest: str
    objects: int


@dataclass(frozen=True)
class Pins:
    source: tuple
    files: tuple
    manifest_digest: str
    mb_rows: dict
    count_rows: dict


def read_pins(out_dir=OUT, dest_dir=DEST, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE):
    code = json.loads((out_dir / 'code.json').read_bytes())
    if code.get('version') != VERSION:
        raise ValueError(f'Expected DMM version {VERSION}')
    catalog = sha((cache_dir / CATALOG).read_bytes())
    metadata = sha((data_dir / 'il2cpp_data/Metadata/global-metadata.dat').read_bytes())
    if catalog != code.get('dmm_catalog') or metadata != code.get('dmm_metadata_sha256'):
        raise ValueError('Catalog or metadata digest mismatch against code.json')
    source = (catalog, metadata, VERSION)
    mb_rows = defaultdict(dict)
    count_rows = defaultdict(Counter)
    with closing(readonly(dest_dir / base.DB_NAME)) as db:
        db.execute('BEGIN')
        if db.execute('SELECT catalog, metadata, version FROM source').fetchall() != [source]:
            raise ValueError('Base inventory source mismatch against code.json')
        files = {row[0]: row[1:] for row in db.execute('SELECT file, bytes, sha256, objects FROM files')}
        if set(files) != set(BASE_FILES):
            raise ValueError('Base inventory file allowlist mismatch')
        for file, pid, *row in db.execute(
                'SELECT file, id, game_object, game_object_name, enabled, assembly, class, '
                'hash, size, status FROM components'):
            if file not in BINARY_FILES or pid in mb_rows[file]:
                raise ValueError('Unexpected or duplicate base inventory MonoBehaviour')
            mb_rows[file][pid] = tuple(row)
        for file, kind, count in db.execute('SELECT file, kind, n FROM counts'):
            if file not in BINARY_FILES or kind in count_rows[file] or type(count) is not int or count <= 0:
                raise ValueError('Invalid base inventory object count')
            count_rows[file][kind] = count

    ordered = tuple(FilePin(i, name, *files[name]) for i, name in enumerate(BASE_FILES))
    for pin in ordered:
        if (not isinstance(pin.digest, str) or not SHA256_RE.fullmatch(pin.digest)
                or type(pin.size) is not int or pin.size <= 0
                or type(pin.objects) is not int or pin.objects < 0):
            raise ValueError(f'Invalid base inventory file pin at index {pin.index}')
    triples = [(pin.index, pin.name, pin.digest) for pin in ordered]
    digest = sha(json.dumps(triples, separators=(',', ':')).encode('utf-8'))
    return Pins(source, ordered, digest, dict(mb_rows), dict(count_rows))


def read_verified_files(pins, data_dir):
    verified = {}
    for pin in pins.files:
        raw = base.read_base(data_dir, pin.name)
        if len(raw) != pin.size or sha(raw) != pin.digest:
            raise ValueError(f'Base file digest or size mismatch at index {pin.index}')
        verified[pin.name] = raw
    return verified


def verify_pins_unchanged(before, out_dir, dest_dir, data_dir, cache_dir):
    if read_pins(out_dir, dest_dir, data_dir, cache_dir) != before:
        raise ValueError('Base inventory pins drifted during recovery')
    read_verified_files(before, data_dir)


def mono_record(file, obj, header, externals, registries, layouts, names, expected, usernames):
    owner = header.m_GameObject
    if owner.m_FileID:
        raise ValueError('External MonoBehaviour owner')
    script_ref = header.m_Script
    script_file = base.reference_file(file, externals, script_ref.m_FileID)
    script = registries.get(script_file, {}).get(script_ref.m_PathID)
    if script is None:
        if script_ref.m_PathID:
            raise ValueError('Unknown MonoBehaviour script reference')
        script = (None, None, None)
    assembly, cls, _ = script
    if (assembly and base.excluded(assembly)) or (cls and base.excluded(cls)):
        key, status = obj.serialized_type.old_type_hash.hex(), 'excluded'
        assembly = cls = None
    else:
        key, status, _ = base.decode_component(obj, header, script, layouts)
    actual = (owner.m_PathID, names.get(owner.m_PathID, ''), binary_flag(header.m_Enabled),
              assembly, cls, key, obj.byte_size, status)
    if actual != expected:
        raise ValueError(f'MonoBehaviour parity mismatch for object {obj.path_id}')

    if status == 'unverified hash':
        status = 'unverified_layout'
    if status not in MB_STATUSES:
        raise ValueError('Invalid MonoBehaviour status')
    safe_assembly, assembly_flag = redact_text(assembly, usernames)
    safe_class, class_flag = redact_text(cls, usernames)
    return owner.m_PathID, (status, safe_assembly, safe_class, assembly_flag, class_flag)


def ui_row(index, pid, kind, owner, data, external_count):
    render = order = override = alpha = interact = blocks = depth = clear = file_id = path_id = None
    if kind == 'Canvas':
        render, order = data['m_RenderMode'], data['m_SortingOrder']
        override = binary_flag(data['m_OverrideSorting'])
    elif kind == 'CanvasGroup':
        alpha = data['m_Alpha']
        interact, blocks = binary_flag(data['m_Interactable']), binary_flag(data['m_BlocksRaycasts'])
    elif kind == 'Camera':
        depth, clear = data['m_Depth'], data['m_ClearFlags']
    elif kind == 'Animator':
        reference = data['m_Controller']
        file_id, path_id = reference['m_FileID'], reference['m_PathID']
        if not 0 <= file_id <= external_count:
            raise ValueError('Animator controller refers to an unknown external file')
    return (index, pid, kind, owner, render, order, override, alpha, interact, blocks, depth,
            clear, file_id, path_id)


def vector_fields(data, keys, axes):
    return tuple(data[key][axis] for key in keys for axis in axes)


def extract_file(pin, raw, expected_mbs, expected_counts, registries, layouts, usernames):
    env = UnityPy.load(raw)
    objects = {obj.path_id: obj for obj in env.objects}
    if len(objects) != pin.objects or 0 in objects:
        raise ValueError(f'Object inventory mismatch at file index {pin.index}')
    counts = Counter(obj.type.name for obj in objects.values())
    if counts != expected_counts:
        raise ValueError(f'Object type inventory mismatch at file index {pin.index}')
    mono_ids = {pid for pid, obj in objects.items() if obj.type.name == 'MonoBehaviour'}
    if mono_ids != expected_mbs.keys():
        raise ValueError(f'MonoBehaviour ID parity mismatch at file index {pin.index}')

    index = pin.index
    externals = env.file.externals
    external_rows = [(index, fid, *redact_external(ext.path, usernames))
                     for fid, ext in enumerate(externals, 1)]
    gos, names, transforms, geometry, owners, mono, ui_rows = {}, {}, {}, {}, {}, {}, []
    registries[pin.name] = base.script_registry(pin.name, objects.values(), defaultdict(list))
    for pid, obj in objects.items():
        kind = obj.type.name
        if kind in ('MonoBehaviour', 'MonoScript'):
            continue
        data = obj.read_typetree(check_read=True)
        if kind == 'GameObject':
            name = data['m_Name']
            if not name:
                raise ValueError('Unexpected empty GameObject name')
            names[pid] = name
            gos[pid] = GameObject(
                *redact_text(name, usernames), data['m_Layer'], data['m_Tag'],
                binary_flag(data['m_IsActive']),
                tuple(local_pointer(entry['component']) for entry in data['m_Component']),
            )
        if 'm_GameObject' not in data:
            continue
        owner = local_pointer(data['m_GameObject'])
        if not owner:
            raise ValueError('Native component without a GameObject')
        owners[pid] = owner
        if kind in TRANSFORM_TYPES:
            is_rect = int(kind == 'RectTransform')
            transforms[pid] = Transform(owner, is_rect, local_pointer(data['m_Father']),
                                        tuple(local_pointer(ref) for ref in data['m_Children']))
            rect = vector_fields(data, ('m_AnchorMin', 'm_AnchorMax', 'm_AnchoredPosition',
                                        'm_SizeDelta', 'm_Pivot'), 'xy') if is_rect else (None,) * 10
            geometry[pid] = (*vector_fields(data, ('m_LocalPosition', 'm_LocalScale'), 'xyz'), *rect)
        if kind in UI_TYPES:
            ui_rows.append(ui_row(index, pid, kind, owner, data, len(externals)))
    for pid in sorted(mono_ids):
        obj = objects[pid]
        owners[pid], mono[pid] = mono_record(pin.name, obj, obj.parse_monobehaviour_head(),
                                             externals, registries, layouts, names,
                                             expected_mbs[pid], usernames)
    links, go_info = component_links(gos, transforms, owners, mono)
    roots, max_depth, siblings, depths = hierarchy(transforms)
    go_rows = [(index, pid, go.name, go.name_redacted, go.layer, go.tag, go.active,
                go_info[pid][0], len(go.component_ids), go_info[pid][1])
               for pid, go in sorted(gos.items())]
    transform_rows = [(index, pid, tr.owner, tr.is_rect, tr.parent, siblings.get(pid, -1),
                       len(tr.children), depths[pid], *geometry[pid])
                      for pid, tr in sorted(transforms.items())]
    component_rows = [(index, pid, objects[pid].type.name, owner or None, links.get(pid),
                       *mono.get(pid, (None, None, None, 0, 0)))
                      for pid, owner in sorted(owners.items())]
    ui_counts = Counter(row[2] for row in ui_rows)
    if any(ui_counts[kind] != counts[kind] for kind in UI_TYPES):
        raise ValueError('UI node inventory mismatch')
    safe_file, file_redacted = redact_text(pin.name, usernames)
    file_row = (index, safe_file, file_redacted, pin.digest, pin.size, 1, pin.objects,
                len(gos), roots, max_depth, counts['Transform'], counts['RectTransform'], len(owners),
                len(mono), sum(values[0] == 'decoded' for values in mono.values()),
                *(ui_counts[kind] for kind in UI_TYPES), len(external_rows))
    rows = dict(game_objects=go_rows, transforms=transform_rows, components=component_rows,
                ui_nodes=sorted(ui_rows), externals=external_rows,
                object_counts=[(index, kind, n) for kind, n in sorted(counts.items())])
    graph_links = ({pid: go.component_ids for pid, go in gos.items()},
                   {pid: tr.children for pid, tr in transforms.items()})
    return file_row, rows, graph_links


def append_file_binary(buf, file_row, rows, graph_links):
    index, path, _, _, _, _, _, _, roots, depth, *_ = file_row
    go_links, children = graph_links
    buf.extend(struct.pack('<i', index))
    pack_text(buf, path if path is not None else f'<redacted:file_{index}>')
    buf.extend(struct.pack('<iii', roots, depth, len(rows['game_objects'])))
    for _, pid, name, redacted, layer, tag, active, transform_id, count, mb_count in rows['game_objects']:
        buf.extend(struct.pack('<q', pid))
        pack_text(buf, name)
        buf.extend(struct.pack('<BiiBqii', redacted, layer, tag, active, transform_id, count, mb_count))
        for cid in go_links[pid]:
            buf.extend(struct.pack('<q', cid))
    buf.extend(struct.pack('<i', len(rows['transforms'])))
    for row in rows['transforms']:
        _, pid, owner, is_rect, parent, sibling, count, depth, *spatial = row
        buf.extend(struct.pack('<qqBqii', pid, owner, is_rect, parent, sibling, count))
        for cid in children[pid]:
            buf.extend(struct.pack('<q', cid))
        if not is_rect:
            spatial = spatial[:6]
        buf.extend(struct.pack('<i' + 'd' * len(spatial), depth, *spatial))
    buf.extend(struct.pack('<i', len(rows['components'])))
    for _, pid, kind, owner, order, status, assembly, cls, assembly_flag, class_flag in rows['components']:
        buf.extend(struct.pack('<q', pid))
        pack_text(buf, kind)
        buf.extend(struct.pack('<qi', owner or 0, -1 if order is None else order))
        for value in (status, assembly, cls):
            pack_text(buf, value)
        buf.extend(struct.pack('<BB', assembly_flag, class_flag))
    buf.extend(struct.pack('<i', len(rows['externals'])))
    for _, fid, path, _ in rows['externals']:
        buf.extend(struct.pack('<i', fid))
        pack_text(buf, path if path is not None else f'<redacted:external_{fid}>')


def insert_rows(db, table, rows):
    if rows:
        params = ','.join('?' for _ in rows[0])
        db.executemany(f'INSERT INTO {table} VALUES ({params})', rows)


def stage_graph(stage, pins, inputs, layouts, usernames):
    totals = Counter(dict.fromkeys(REDACTION_FIELDS, 0))
    ui_counts, object_types, registries = Counter(), set(), {}
    archive = stage / ARCHIVE_NAME
    with closing(sqlite3.connect(stage / DB_NAME)) as db, \
            (stage / CSV_NAME).open('w', encoding='utf-8', newline='') as csv_file, \
            archive.open('wb') as binary:
        db.executescript(SCHEMA)
        db.execute('INSERT INTO source VALUES (?,?,?,?)', (*pins.source, pins.manifest_digest))
        writer = csv.writer(csv_file)
        writer.writerow(CSV_COLUMNS)
        binary.write(struct.pack('<4sIi', ARCHIVE_MAGIC, ARCHIVE_VERSION, len(BINARY_FILES)))
        for pin in pins.files:
            raw = inputs[pin.name]
            if pin.name in JSON_MANIFESTS:
                list(base.json_rows(pin.name, json.loads(raw)))
                if pin.objects:
                    raise ValueError('JSON manifest has Unity object inventory')
                path, redacted = redact_text(pin.name, usernames)
                row = (pin.index, path, redacted, pin.digest, pin.size, 0, *(0,) * 14)
                insert_rows(db, 'base_files', [row])
                totals['redacted_files'] += redacted
                continue

            row, tables, graph_links = extract_file(
                pin, raw, pins.mb_rows.get(pin.name, {}), pins.count_rows.get(pin.name, Counter()),
                registries, layouts, usernames,
            )
            insert_rows(db, 'base_files', [row])
            writer.writerow(row)
            for table, rows in tables.items():
                insert_rows(db, table, rows)
            block = bytearray()
            append_file_binary(block, row, tables, graph_links)
            binary.write(block)

            metrics = dict(zip(FILE_COLUMNS, row))
            for key in ('total_objects', 'game_objects', 'roots', 'transforms', 'rect_transforms',
                        'components', 'monobehaviours', 'decoded_monobehaviours'):
                totals[key] += metrics[key]
            totals['max_depth'] = max(totals['max_depth'], metrics['max_depth'])
            totals['externals'] += metrics['external_count']
            totals['redacted_files'] += metrics['file_redacted']
            totals['redacted_game_objects'] += sum(r[3] for r in tables['game_objects'])
            totals['redacted_mb_assemblies'] += sum(r[-2] for r in tables['components'])
            totals['redacted_mb_classes'] += sum(r[-1] for r in tables['components'])
            totals['redacted_externals'] += sum(r[-1] for r in tables['externals'])
            ui_counts.update(r[2] for r in tables['ui_nodes'])
            object_types.update(r[1] for r in tables['object_counts'])
        db.commit()
    totals.update(allowlisted_files=len(pins.files), binary_files=len(BINARY_FILES),
                  json_manifests=len(JSON_MANIFESTS), unique_object_types=len(object_types),
                  files=len(BINARY_FILES), roundtrip_bytes=archive.stat().st_size)
    for key, expected in EXPECTED_COUNTS.items():
        if totals[key] != expected:
            raise ValueError(f'Expected {expected} for {key}, found {totals[key]}')
    if ui_counts != EXPECTED_UI:
        raise ValueError('Unexpected UI node totals')
    return totals, {**{kind: ui_counts[kind] for kind in UI_TYPES}, 'total': ui_counts.total()}


def dotnet_env():
    return dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')


def verify_report(report, totals):
    if not isinstance(report, dict) or report.keys() != set(REPORT_FIELDS):
        raise ValueError('Unexpected C# report fields')
    for field in REPORT_FIELDS:
        if type(report[field]) is not int or report[field] != totals[field]:
            raise ValueError(f'C# report mismatch for {field}: {report[field]!r} != {totals[field]}')
    return report


def compile_and_verify(stage, archive, totals, pins, usernames):
    project = (TEMPLATES / 'Recovery.csproj.in').read_text(encoding='utf-8')
    project = project.replace('</PropertyGroup>', """  <AssemblyName>BaseAssetGraph</AssemblyName>
    <DebugType>none</DebugType>
    <DebugSymbols>false</DebugSymbols>
    <GenerateAssemblyInfo>false</GenerateAssemblyInfo>
  </PropertyGroup>""")
    # An empty Win32 resource header suppresses compiler-generated version and manifest strings.
    project = project.replace('</Project>', """  <UsingTask TaskName="WriteEmptyResource" TaskFactory="RoslynCodeTaskFactory"
             AssemblyFile="$(MSBuildToolsPath)/Microsoft.Build.Tasks.Core.dll">
    <ParameterGroup>
      <ResourcePath ParameterType="System.String" Required="true" />
    </ParameterGroup>
    <Task>
      <Code Type="Fragment" Language="cs"><![CDATA[
        System.IO.File.WriteAllBytes(ResourcePath, new byte[] {
            0, 0, 0, 0, 32, 0, 0, 0, 255, 255, 0, 0, 255, 255, 0, 0,
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
        });
      ]]></Code>
    </Task>
  </UsingTask>
  <Target Name="PrepareEmptyResource" BeforeTargets="CoreCompile">
    <PropertyGroup>
      <Win32Resource>$(IntermediateOutputPath)empty.res</Win32Resource>
    </PropertyGroup>
    <WriteEmptyResource ResourcePath="$(Win32Resource)" />
  </Target>
</Project>""")
    (stage / 'BaseGraph.csproj').write_text(project, encoding='utf-8')
    (stage / 'BaseGraph.cs').write_text(CSHARP_MODEL, encoding='utf-8')
    check = (TEMPLATES / 'CheckBaseGraph.cs.in').read_text(encoding='utf-8')
    (stage / 'CheckBaseGraph.cs').write_text(check, encoding='utf-8')
    for name in ('BaseGraph.cs', 'CheckBaseGraph.cs', 'BaseGraph.csproj'):
        scan_text_file_for_privacy(stage / name, usernames)
    subprocess.run(['dotnet', 'build', 'BaseGraph.csproj', '-c', 'Release', '--nologo',
                    '-p:RestoreSources=' + str(stage.resolve()), '-p:UseSharedCompilation=false'],
                   cwd=stage, env=dotnet_env(), check=True)
    output = stage / 'bin/Release/net6.0'
    dll = stage / 'BaseGraph.dll'
    (output / 'BaseAssetGraph.dll').replace(dll)
    scan_dll(dll, usernames)
    runtime_config = json.loads((output / 'BaseAssetGraph.runtimeconfig.json').read_bytes())
    write_checked_json(stage / 'BaseGraph.runtimeconfig.json', runtime_config, usernames)
    result = subprocess.run(['dotnet', str(dll.resolve()), str(archive.resolve())],
                            cwd=stage, env=dotnet_env(), capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f'C# graph validation failed: {result.stderr.strip()}')
    report = verify_report(json.loads(result.stdout), totals)
    catalog, metadata, version = pins.source
    verified = dict(report, dll_sha256=file_digest(dll), version=version, catalog=catalog,
                    metadata=metadata, base_manifest_sha256=pins.manifest_digest)
    write_checked_json(stage / 'verified.json', verified, usernames)
    return verified


def scan_dll(path, usernames):
    data = path.read_bytes()
    long_names = tuple(name for name in usernames if len(name) >= 3)
    short_path_patterns = tuple(
        re.compile(rf'(?:[/\\]){re.escape(name)}(?:[/\\]|$)', re.I)
        for name in usernames if 0 < len(name) < 3
    )
    for encoding, pattern in (('ascii', rb'[ -~]{3,}'), ('utf-16le', rb'(?:[ -~]\x00){3,}')):
        for match in re.finditer(pattern, data):
            value = match[0].decode(encoding)
            if privacy_violation(value, long_names) or any(
                pat.search(value) for pat in short_path_patterns
            ):
                raise ValueError('Privacy violation in compiled graph assembly')


def write_checked_json(path, data, usernames):
    scan_json_values_for_privacy(data, path.name, usernames=usernames)
    path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def publish_graph(stage, dest):
    if (stage / ARCHIVE_NAME).exists():
        raise ValueError('Temporary archive must be deleted before publication')
    cs_dest = dest / CS_DIR
    cs_dest.mkdir(exist_ok=True)
    publish_atomic_set([*((stage / name, cs_dest / name) for name in CS_FILES),
                        *((stage / name, dest / name) for name in (DB_NAME, CSV_NAME, SUMMARY_NAME))])


def build(out_dir=OUT, dest_dir=DEST, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE):
    start = time.monotonic()
    usernames = local_usernames()
    pins = read_pins(out_dir, dest_dir, data_dir, cache_dir)
    inputs = read_verified_files(pins, data_dir)
    layout_db = dest_dir / 'assets.sqlite3'
    layout_digest = file_digest(layout_db)
    with closing(readonly(layout_db)) as assets:
        assets.execute('BEGIN')
        if assets.execute('SELECT catalog FROM source').fetchall() != [(pins.source[0],)]:
            raise ValueError('Layout catalog source mismatch against code.json')
        layouts = base.load_layouts(assets)

    with tempfile.TemporaryDirectory(dir=dest_dir) as temp:
        stage = Path(temp)
        totals, ui_counts = stage_graph(stage, pins, inputs, layouts, usernames)
        archive = stage / ARCHIVE_NAME
        verified = compile_and_verify(stage, archive, totals, pins, usernames)
        archive.unlink()
        summary = {key: verified[key] for key in ('version', 'catalog', 'metadata', 'base_manifest_sha256')}
        for key in ('allowlisted_files', 'binary_files', 'json_manifests', 'total_objects',
                    'unique_object_types', 'game_objects', 'transforms', 'rect_transforms',
                    'components', 'roots', 'max_depth', 'monobehaviours', 'decoded_monobehaviours'):
            summary[key] = totals[key]
        summary.update(ui_nodes=ui_counts, external_entries=totals['externals'])
        summary.update({key: totals[key] for key in REDACTION_FIELDS})
        summary.update(csharp_dll_sha256=verified['dll_sha256'],
                       csharp_roundtrip_bytes=verified['roundtrip_bytes'],
                       csharp_verified_files=verified['files'],
                       csharp_verified_game_objects=verified['game_objects'],
                       csharp_verified_monobehaviours=verified['monobehaviours'])
        summary.update(dict.fromkeys(ZERO_ERROR_FIELDS, 0), errors=[])
        scan_sqlite_for_privacy(stage / DB_NAME, usernames)
        scan_csv_for_privacy(stage / CSV_NAME, usernames)
        write_checked_json(stage / SUMMARY_NAME, summary, usernames)
        verify_pins_unchanged(pins, out_dir, dest_dir, data_dir, cache_dir)
        if file_digest(layout_db) != layout_digest:
            raise ValueError('Layout inventory drifted during recovery')
        publish_graph(stage, dest_dir)

    print(json.dumps(summary, indent=2))
    print(f'Completed in {time.monotonic() - start:.2f}s')
    return summary


CSHARP_MODEL = """// Binary layout of the pinned Unity player object graph.
using System;
using System.IO;
using System.Text;

namespace Recovered.BaseGraph;

public sealed class BaseArchive
{
    public BaseFile[] Files { get; }

    public BaseArchive(BaseFile[] files)
    {
        Files = files;
    }

    public const uint Magic = 0x46524742u;
    public const uint FormatVersion = 1;
    public static readonly UTF8Encoding StrictUtf8 = new(false, true);

    public static BaseArchive Read(BinaryReader reader)
    {
        if (reader.ReadUInt32() != Magic || reader.ReadUInt32() != FormatVersion)
            throw new InvalidDataException("Invalid archive header");
        return new BaseArchive(ReadArray(reader, 32, BaseFile.Read));
    }

    public void Write(BinaryWriter writer)
    {
        writer.Write(Magic);
        writer.Write(FormatVersion);
        WriteArray(writer, Files, (w, file) => file.Write(w));
    }

    internal static T[] ReadArray<T>(BinaryReader reader, int minBytes, Func<BinaryReader, T> read)
    {
        int count = reader.ReadInt32();
        long remaining = reader.BaseStream.Length - reader.BaseStream.Position;
        if (count < 0 || count > remaining / minBytes)
            throw new InvalidDataException("Invalid archive item count");
        var values = new T[count];
        for (int i = 0; i < count; i++)
            values[i] = read(reader);
        return values;
    }

    internal static void WriteArray<T>(BinaryWriter writer, T[] values, Action<BinaryWriter, T> write)
    {
        writer.Write(values.Length);
        foreach (T value in values)
            write(writer, value);
    }

    internal static string ReadText(BinaryReader reader)
    {
        int length = reader.ReadInt32();
        if (length < 0 || length > reader.BaseStream.Length - reader.BaseStream.Position)
            throw new InvalidDataException("Invalid archive text length");
        byte[] value = reader.ReadBytes(length);
        if (value.Length != length)
            throw new EndOfStreamException("Truncated archive text");
        return StrictUtf8.GetString(value);
    }

    internal static void WriteText(BinaryWriter writer, string value)
    {
        byte[] bytes = StrictUtf8.GetBytes(value);
        writer.Write(bytes.Length);
        writer.Write(bytes);
    }
}

public sealed class BaseFile
{
    public int Index { get; }
    public string Path { get; }
    public int Roots { get; }
    public int MaxDepth { get; }
    public GameObjectRecord[] GameObjects { get; }
    public TransformRecord[] Transforms { get; }
    public ComponentRecord[] Components { get; }
    public ExternalRecord[] Externals { get; }

    public BaseFile(int index, string path, int roots, int maxDepth, GameObjectRecord[] gameObjects,
        TransformRecord[] transforms, ComponentRecord[] components, ExternalRecord[] externals)
    {
        Index = index;
        Path = path;
        Roots = roots;
        MaxDepth = maxDepth;
        GameObjects = gameObjects;
        Transforms = transforms;
        Components = components;
        Externals = externals;
    }

    internal static BaseFile Read(BinaryReader r) => new(
        r.ReadInt32(), BaseArchive.ReadText(r), r.ReadInt32(), r.ReadInt32(),
        BaseArchive.ReadArray(r, 38, GameObjectRecord.Read),
        BaseArchive.ReadArray(r, 85, TransformRecord.Read),
        BaseArchive.ReadArray(r, 38, ComponentRecord.Read),
        BaseArchive.ReadArray(r, 8, ExternalRecord.Read));

    internal void Write(BinaryWriter w)
    {
        w.Write(Index);
        BaseArchive.WriteText(w, Path);
        w.Write(Roots);
        w.Write(MaxDepth);
        BaseArchive.WriteArray(w, GameObjects, (writer, go) => go.Write(writer));
        BaseArchive.WriteArray(w, Transforms, (writer, transform) => transform.Write(writer));
        BaseArchive.WriteArray(w, Components, (writer, component) => component.Write(writer));
        BaseArchive.WriteArray(w, Externals, (writer, external) => external.Write(writer));
    }
}

public sealed class GameObjectRecord
{
    public long PathId { get; }
    public string Name { get; }
    public byte NameRedacted { get; }
    public int Layer { get; }
    public int Tag { get; }
    public byte IsActive { get; }
    public long TransformId { get; }
    public int MbCount { get; }
    public long[] ComponentIds { get; }

    public GameObjectRecord(long pathId, string name, byte nameRedacted, int layer, int tag, byte isActive,
        long transformId, int mbCount, long[] componentIds)
    {
        PathId = pathId;
        Name = name;
        NameRedacted = nameRedacted;
        Layer = layer;
        Tag = tag;
        IsActive = isActive;
        TransformId = transformId;
        MbCount = mbCount;
        ComponentIds = componentIds;
    }

    internal static GameObjectRecord Read(BinaryReader r)
    {
        long id = r.ReadInt64();
        string name = BaseArchive.ReadText(r);
        byte redacted = r.ReadByte();
        int layer = r.ReadInt32();
        int tag = r.ReadInt32();
        byte isActive = r.ReadByte();
        long transform = r.ReadInt64();
        int count = r.ReadInt32();
        int mbCount = r.ReadInt32();
        if (count < 0 || count > (r.BaseStream.Length - r.BaseStream.Position) / sizeof(long))
            throw new InvalidDataException("Invalid GameObject component count");
        var componentIds = new long[count];
        for (int i = 0; i < count; i++)
            componentIds[i] = r.ReadInt64();
        return new(id, name, redacted, layer, tag, isActive, transform, mbCount, componentIds);
    }

    internal void Write(BinaryWriter w)
    {
        w.Write(PathId);
        BaseArchive.WriteText(w, Name);
        w.Write(NameRedacted);
        w.Write(Layer);
        w.Write(Tag);
        w.Write(IsActive);
        w.Write(TransformId);
        w.Write(ComponentIds.Length);
        w.Write(MbCount);
        foreach (long id in ComponentIds)
            w.Write(id);
    }
}

public readonly struct Vector2
{
    public double X { get; }
    public double Y { get; }

    public Vector2(double x, double y)
    {
        X = x;
        Y = y;
    }

    internal static Vector2 Read(BinaryReader r) => new(r.ReadDouble(), r.ReadDouble());
    internal void Write(BinaryWriter w) { w.Write(X); w.Write(Y); }
}

public readonly struct Vector3
{
    public double X { get; }
    public double Y { get; }
    public double Z { get; }

    public Vector3(double x, double y, double z)
    {
        X = x;
        Y = y;
        Z = z;
    }

    internal static Vector3 Read(BinaryReader r) => new(r.ReadDouble(), r.ReadDouble(), r.ReadDouble());
    internal void Write(BinaryWriter w) { w.Write(X); w.Write(Y); w.Write(Z); }
}

public readonly struct RectLayout
{
    public Vector2 AnchorMin { get; }
    public Vector2 AnchorMax { get; }
    public Vector2 Position { get; }
    public Vector2 Size { get; }
    public Vector2 Pivot { get; }

    public RectLayout(Vector2 anchorMin, Vector2 anchorMax, Vector2 position, Vector2 size, Vector2 pivot)
    {
        AnchorMin = anchorMin;
        AnchorMax = anchorMax;
        Position = position;
        Size = size;
        Pivot = pivot;
    }

    internal static RectLayout Read(BinaryReader r) =>
        new(Vector2.Read(r), Vector2.Read(r), Vector2.Read(r), Vector2.Read(r), Vector2.Read(r));

    internal void Write(BinaryWriter w)
    {
        AnchorMin.Write(w);
        AnchorMax.Write(w);
        Position.Write(w);
        Size.Write(w);
        Pivot.Write(w);
    }
}

public sealed class TransformRecord
{
    public long PathId { get; }
    public long GameObjectId { get; }
    public byte IsRect { get; }
    public long ParentId { get; }
    public int SiblingIndex { get; }
    public long[] ChildIds { get; }
    public int Depth { get; }
    public Vector3 Position { get; }
    public Vector3 Scale { get; }
    public RectLayout? Rect { get; }

    public TransformRecord(long pathId, long gameObjectId, byte isRect, long parentId, int siblingIndex,
        long[] childIds, int depth, Vector3 position, Vector3 scale, RectLayout? rect)
    {
        PathId = pathId;
        GameObjectId = gameObjectId;
        IsRect = isRect;
        ParentId = parentId;
        SiblingIndex = siblingIndex;
        ChildIds = childIds;
        Depth = depth;
        Position = position;
        Scale = scale;
        Rect = rect;
    }

    internal static TransformRecord Read(BinaryReader r)
    {
        long id = r.ReadInt64();
        long owner = r.ReadInt64();
        byte isRect = r.ReadByte();
        long parent = r.ReadInt64();
        int sibling = r.ReadInt32();
        var children = BaseArchive.ReadArray(r, sizeof(long), reader => reader.ReadInt64());
        int depth = r.ReadInt32();
        var position = Vector3.Read(r);
        var scale = Vector3.Read(r);
        return new(id, owner, isRect, parent, sibling, children, depth, position, scale,
                   isRect != 0 ? RectLayout.Read(r) : null);
    }

    internal void Write(BinaryWriter w)
    {
        w.Write(PathId);
        w.Write(GameObjectId);
        w.Write(IsRect);
        w.Write(ParentId);
        w.Write(SiblingIndex);
        BaseArchive.WriteArray(w, ChildIds, (writer, child) => writer.Write(child));
        w.Write(Depth);
        Position.Write(w);
        Scale.Write(w);
        if (Rect is RectLayout rect)
            rect.Write(w);
    }
}

public sealed class ComponentRecord
{
    public long PathId { get; }
    public string TypeName { get; }
    public long GameObjectId { get; }
    public int CompOrder { get; }
    public string MbStatus { get; }
    public string MbAssembly { get; }
    public string MbClass { get; }
    public byte MbAssemblyRedacted { get; }
    public byte MbClassRedacted { get; }

    public ComponentRecord(long pathId, string typeName, long gameObjectId, int compOrder, string mbStatus,
        string mbAssembly, string mbClass, byte mbAssemblyRedacted, byte mbClassRedacted)
    {
        PathId = pathId;
        TypeName = typeName;
        GameObjectId = gameObjectId;
        CompOrder = compOrder;
        MbStatus = mbStatus;
        MbAssembly = mbAssembly;
        MbClass = mbClass;
        MbAssemblyRedacted = mbAssemblyRedacted;
        MbClassRedacted = mbClassRedacted;
    }

    internal static ComponentRecord Read(BinaryReader r) => new(
        r.ReadInt64(), BaseArchive.ReadText(r), r.ReadInt64(), r.ReadInt32(),
        BaseArchive.ReadText(r), BaseArchive.ReadText(r), BaseArchive.ReadText(r),
        r.ReadByte(), r.ReadByte());

    internal void Write(BinaryWriter w)
    {
        w.Write(PathId);
        BaseArchive.WriteText(w, TypeName);
        w.Write(GameObjectId);
        w.Write(CompOrder);
        BaseArchive.WriteText(w, MbStatus);
        BaseArchive.WriteText(w, MbAssembly);
        BaseArchive.WriteText(w, MbClass);
        w.Write(MbAssemblyRedacted);
        w.Write(MbClassRedacted);
    }
}

public sealed class ExternalRecord
{
    public int FileId { get; }
    public string Path { get; }

    public ExternalRecord(int fileId, string path)
    {
        FileId = fileId;
        Path = path;
    }

    internal static ExternalRecord Read(BinaryReader r) => new(r.ReadInt32(), BaseArchive.ReadText(r));

    internal void Write(BinaryWriter w)
    {
        w.Write(FileId);
        BaseArchive.WriteText(w, Path);
    }
}
"""


if __name__ == '__main__':
    build()
