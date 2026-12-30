"""Reconstruct the full 70-scene Unity object graph offline and verify via compiled C#."""
from collections import Counter, defaultdict
from contextlib import closing
import csv
import gc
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
from metadata_extract import DEFAULT_DATA, EXCLUDED, SENSITIVE
from recover_media_and_ui import publish_atomic_set, readonly
from snapshot import CATALOG, sha

EXPECTED_VERSION = '4.6.4'
EXPECTED_SCENES = 70
EXPECTED_TOTAL_OBJECTS = 455288
EXPECTED_GAME_OBJECTS = 102749
EXPECTED_TRANSFORMS = 950
EXPECTED_RECT_TRANSFORMS = 101799
EXPECTED_ROOTS = 281
EXPECTED_MONOBEHAVIOURS = 152676
EXPECTED_DECODED_MONOBEHAVIOURS = 152110

ARCHIVE_MAGIC = b'SGRF'
ARCHIVE_VERSION = 1

SQLITE_NAME = 'scene_graph.sqlite3'
CSV_NAME = 'scene_hierarchy_summary.csv'
SUMMARY_NAME = 'scene_graph_summary.json'
CSHARP_DIR_NAME = 'scene_graph'
CSHARP_FILES = (
    'SceneGraph.cs',
    'CheckSceneGraph.cs',
    'SceneGraph.csproj',
    'SceneGraph.dll',
    'SceneGraph.runtimeconfig.json',
    'verified.json',
)

UI_NODE_TYPES = ('Canvas', 'CanvasGroup', 'Camera', 'Animator')

WINDOWS_DRIVE_RE = re.compile(r'(?<![A-Za-z0-9])[A-Za-z]:[\\/]')
UNC_PATH_RE = re.compile(r'\\\\[^\\\s]+\\[^\\\s]+')
POSIX_ROOT_RE = re.compile(
    r'(?:^|[\s"\'(\[{=,;])/(?:etc|home|Users|tmp|opt|root|var|mnt|workspace|private|Volumes|usr|lib|bin|sbin|srv|System|Applications|Library)(?:/|$)'
)
FILE_URI_RE = re.compile(r'\bfile:/{1,3}', re.I)
SAFE_EXTERNAL_RE = re.compile(
    r'^(?:Library/unity default resources|globalgamemanagers\.assets|resources\.assets|sharedassets\d+\.assets)$'
)

SCHEMA_SQL = """
CREATE TABLE source(
    catalog TEXT NOT NULL,
    metadata TEXT NOT NULL,
    version TEXT NOT NULL,
    scenes_sha256 TEXT NOT NULL
);
CREATE TABLE scenes(
    scene INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    digest TEXT NOT NULL,
    total_objects INTEGER NOT NULL,
    game_objects INTEGER NOT NULL,
    roots INTEGER NOT NULL,
    max_depth INTEGER NOT NULL,
    transforms INTEGER NOT NULL,
    rect_transforms INTEGER NOT NULL,
    monobehaviours INTEGER NOT NULL,
    decoded_monobehaviours INTEGER NOT NULL,
    canvases INTEGER NOT NULL,
    canvas_groups INTEGER NOT NULL,
    cameras INTEGER NOT NULL,
    animators INTEGER NOT NULL,
    external_count INTEGER NOT NULL
);
CREATE TABLE game_objects(
    scene INTEGER NOT NULL,
    path_id INTEGER NOT NULL,
    name TEXT,
    name_redacted INTEGER NOT NULL,
    layer INTEGER NOT NULL,
    tag INTEGER NOT NULL,
    is_active INTEGER NOT NULL,
    transform_id INTEGER NOT NULL,
    component_count INTEGER NOT NULL,
    mb_count INTEGER NOT NULL,
    PRIMARY KEY(scene, path_id)
);
CREATE TABLE transforms(
    scene INTEGER NOT NULL,
    path_id INTEGER NOT NULL,
    game_object_id INTEGER NOT NULL,
    is_rect INTEGER NOT NULL,
    parent_id INTEGER NOT NULL,
    sibling_index INTEGER NOT NULL,
    child_count INTEGER NOT NULL,
    depth INTEGER NOT NULL,
    pos_x REAL NOT NULL,
    pos_y REAL NOT NULL,
    pos_z REAL NOT NULL,
    scale_x REAL NOT NULL,
    scale_y REAL NOT NULL,
    scale_z REAL NOT NULL,
    anchor_min_x REAL,
    anchor_min_y REAL,
    anchor_max_x REAL,
    anchor_max_y REAL,
    anchored_x REAL,
    anchored_y REAL,
    size_x REAL,
    size_y REAL,
    pivot_x REAL,
    pivot_y REAL,
    PRIMARY KEY(scene, path_id)
);
CREATE TABLE components(
    scene INTEGER NOT NULL,
    path_id INTEGER NOT NULL,
    type_name TEXT NOT NULL,
    game_object_id INTEGER,
    comp_order INTEGER,
    mb_status TEXT,
    mb_assembly TEXT,
    mb_class TEXT,
    PRIMARY KEY(scene, path_id)
);
CREATE TABLE ui_nodes(
    scene INTEGER NOT NULL,
    path_id INTEGER NOT NULL,
    type_name TEXT NOT NULL,
    game_object_id INTEGER NOT NULL,
    render_mode INTEGER,
    sorting_order INTEGER,
    override_sorting INTEGER,
    alpha REAL,
    interactable INTEGER,
    blocks_raycasts INTEGER,
    camera_depth REAL,
    clear_flags INTEGER,
    controller_file_id INTEGER,
    controller_path_id INTEGER,
    PRIMARY KEY(scene, path_id)
);
CREATE TABLE scene_externals(
    scene INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    external_path TEXT NOT NULL,
    PRIMARY KEY(scene, file_id)
);
CREATE TABLE object_counts(
    scene INTEGER NOT NULL,
    type_name TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY(scene, type_name)
);
CREATE INDEX idx_transforms_parent ON transforms(scene, parent_id);
CREATE INDEX idx_components_go ON components(scene, game_object_id);
CREATE INDEX idx_ui_nodes_go ON ui_nodes(scene, game_object_id);
"""

CSV_COLUMNS = (
    'scene',
    'path',
    'digest',
    'total_objects',
    'game_objects',
    'roots',
    'max_depth',
    'transforms',
    'rect_transforms',
    'monobehaviours',
    'decoded_monobehaviours',
    'canvases',
    'canvas_groups',
    'cameras',
    'animators',
    'external_count',
)

SCENE_GRAPH_CS = """// Generated scene graph binary model and round-trip serializer.
using System;
using System.IO;
using System.Text;

namespace Recovered.SceneGraph;

public sealed class SceneArchive
{
    public const uint Magic = 0x46524753u; // "SGRF" little-endian
    public const uint FormatVersion = 1u;
    public static readonly UTF8Encoding StrictUtf8 = new(false, true);

    public SceneBundle[] Scenes { get; set; } = Array.Empty<SceneBundle>();

    public static SceneArchive Read(BinaryReader r)
    {
        uint magic = r.ReadUInt32();
        if (magic != Magic)
            throw new InvalidDataException($"Unexpected archive marker: 0x{magic:X8}");
        uint version = r.ReadUInt32();
        if (version != FormatVersion)
            throw new InvalidDataException($"Unsupported archive version: {version}");
        int count = ReadCount(r, 1);
        var scenes = new SceneBundle[count];
        for (int i = 0; i < count; i++)
            scenes[i] = SceneBundle.Read(r);
        return new SceneArchive { Scenes = scenes };
    }

    public void Write(BinaryWriter w)
    {
        w.Write(Magic);
        w.Write(FormatVersion);
        w.Write(Scenes.Length);
        foreach (var scene in Scenes)
            scene.Write(w);
    }

    internal static int ReadCount(BinaryReader r, int minBytes)
    {
        int n = r.ReadInt32();
        long remaining = r.BaseStream.Length - r.BaseStream.Position;
        if (n < 0 || (minBytes > 0 && n > remaining / minBytes))
            throw new InvalidDataException($"Invalid item count: {n}");
        return n;
    }

    internal static string ReadText(BinaryReader r)
    {
        int len = ReadCount(r, 1);
        if (len == 0) return string.Empty;
        byte[] bytes = r.ReadBytes(len);
        if (bytes.Length != len)
            throw new EndOfStreamException("Truncated UTF-8 string");
        return StrictUtf8.GetString(bytes);
    }

    internal static void WriteText(BinaryWriter w, string value)
    {
        if (string.IsNullOrEmpty(value))
        {
            w.Write(0);
            return;
        }
        byte[] bytes = StrictUtf8.GetBytes(value);
        w.Write(bytes.Length);
        w.Write(bytes);
    }
}

public sealed class SceneBundle
{
    public int SceneIndex { get; set; }
    public string Path { get; set; } = string.Empty;
    public GameObjectRecord[] GameObjects { get; set; } = Array.Empty<GameObjectRecord>();
    public TransformRecord[] Transforms { get; set; } = Array.Empty<TransformRecord>();
    public ComponentRecord[] Components { get; set; } = Array.Empty<ComponentRecord>();
    public ExternalRecord[] Externals { get; set; } = Array.Empty<ExternalRecord>();

    internal static SceneBundle Read(BinaryReader r)
    {
        int index = r.ReadInt32();
        string path = SceneArchive.ReadText(r);

        int goCount = SceneArchive.ReadCount(r, 1);
        var gos = new GameObjectRecord[goCount];
        for (int i = 0; i < goCount; i++)
            gos[i] = GameObjectRecord.Read(r);

        int trCount = SceneArchive.ReadCount(r, 1);
        var trs = new TransformRecord[trCount];
        for (int i = 0; i < trCount; i++)
            trs[i] = TransformRecord.Read(r);

        int compCount = SceneArchive.ReadCount(r, 1);
        var comps = new ComponentRecord[compCount];
        for (int i = 0; i < compCount; i++)
            comps[i] = ComponentRecord.Read(r);

        int extCount = SceneArchive.ReadCount(r, 1);
        var exts = new ExternalRecord[extCount];
        for (int i = 0; i < extCount; i++)
            exts[i] = ExternalRecord.Read(r);

        return new SceneBundle
        {
            SceneIndex = index,
            Path = path,
            GameObjects = gos,
            Transforms = trs,
            Components = comps,
            Externals = exts,
        };
    }

    internal void Write(BinaryWriter w)
    {
        w.Write(SceneIndex);
        SceneArchive.WriteText(w, Path);

        w.Write(GameObjects.Length);
        foreach (var go in GameObjects)
            go.Write(w);

        w.Write(Transforms.Length);
        foreach (var tr in Transforms)
            tr.Write(w);

        w.Write(Components.Length);
        foreach (var comp in Components)
            comp.Write(w);

        w.Write(Externals.Length);
        foreach (var ext in Externals)
            ext.Write(w);
    }
}

public sealed class GameObjectRecord
{
    public long PathId { get; set; }
    public string Name { get; set; } = string.Empty;
    public byte NameRedacted { get; set; }
    public int Layer { get; set; }
    public int Tag { get; set; }
    public byte IsActive { get; set; }
    public long TransformId { get; set; }
    public int ComponentCount { get; set; }
    public int MbCount { get; set; }

    internal static GameObjectRecord Read(BinaryReader r) => new()
    {
        PathId = r.ReadInt64(),
        Name = SceneArchive.ReadText(r),
        NameRedacted = r.ReadByte(),
        Layer = r.ReadInt32(),
        Tag = r.ReadInt32(),
        IsActive = r.ReadByte(),
        TransformId = r.ReadInt64(),
        ComponentCount = r.ReadInt32(),
        MbCount = r.ReadInt32(),
    };

    internal void Write(BinaryWriter w)
    {
        w.Write(PathId);
        SceneArchive.WriteText(w, Name);
        w.Write(NameRedacted);
        w.Write(Layer);
        w.Write(Tag);
        w.Write(IsActive);
        w.Write(TransformId);
        w.Write(ComponentCount);
        w.Write(MbCount);
    }
}

public sealed class TransformRecord
{
    public long PathId { get; set; }
    public long GameObjectId { get; set; }
    public byte IsRect { get; set; }
    public long ParentId { get; set; }
    public int SiblingIndex { get; set; }
    public long[] ChildIds { get; set; } = Array.Empty<long>();
    public int Depth { get; set; }
    public double PosX { get; set; }
    public double PosY { get; set; }
    public double PosZ { get; set; }
    public double ScaleX { get; set; }
    public double ScaleY { get; set; }
    public double ScaleZ { get; set; }
    public double AnchorMinX { get; set; }
    public double AnchorMinY { get; set; }
    public double AnchorMaxX { get; set; }
    public double AnchorMaxY { get; set; }
    public double AnchoredX { get; set; }
    public double AnchoredY { get; set; }
    public double SizeX { get; set; }
    public double SizeY { get; set; }
    public double PivotX { get; set; }
    public double PivotY { get; set; }

    internal static TransformRecord Read(BinaryReader r)
    {
        var rec = new TransformRecord
        {
            PathId = r.ReadInt64(),
            GameObjectId = r.ReadInt64(),
            IsRect = r.ReadByte(),
            ParentId = r.ReadInt64(),
            SiblingIndex = r.ReadInt32(),
        };
        int childCount = SceneArchive.ReadCount(r, 8);
        var children = new long[childCount];
        for (int i = 0; i < childCount; i++)
            children[i] = r.ReadInt64();
        rec.ChildIds = children;
        rec.Depth = r.ReadInt32();
        rec.PosX = r.ReadDouble();
        rec.PosY = r.ReadDouble();
        rec.PosZ = r.ReadDouble();
        rec.ScaleX = r.ReadDouble();
        rec.ScaleY = r.ReadDouble();
        rec.ScaleZ = r.ReadDouble();
        if (rec.IsRect != 0)
        {
            rec.AnchorMinX = r.ReadDouble();
            rec.AnchorMinY = r.ReadDouble();
            rec.AnchorMaxX = r.ReadDouble();
            rec.AnchorMaxY = r.ReadDouble();
            rec.AnchoredX = r.ReadDouble();
            rec.AnchoredY = r.ReadDouble();
            rec.SizeX = r.ReadDouble();
            rec.SizeY = r.ReadDouble();
            rec.PivotX = r.ReadDouble();
            rec.PivotY = r.ReadDouble();
        }
        return rec;
    }

    internal void Write(BinaryWriter w)
    {
        w.Write(PathId);
        w.Write(GameObjectId);
        w.Write(IsRect);
        w.Write(ParentId);
        w.Write(SiblingIndex);
        w.Write(ChildIds.Length);
        foreach (long cid in ChildIds)
            w.Write(cid);
        w.Write(Depth);
        w.Write(PosX);
        w.Write(PosY);
        w.Write(PosZ);
        w.Write(ScaleX);
        w.Write(ScaleY);
        w.Write(ScaleZ);
        if (IsRect != 0)
        {
            w.Write(AnchorMinX);
            w.Write(AnchorMinY);
            w.Write(AnchorMaxX);
            w.Write(AnchorMaxY);
            w.Write(AnchoredX);
            w.Write(AnchoredY);
            w.Write(SizeX);
            w.Write(SizeY);
            w.Write(PivotX);
            w.Write(PivotY);
        }
    }
}

public sealed class ComponentRecord
{
    public long PathId { get; set; }
    public string TypeName { get; set; } = string.Empty;
    public long GameObjectId { get; set; }
    public int CompOrder { get; set; }
    public string MbStatus { get; set; } = string.Empty;
    public string MbAssembly { get; set; } = string.Empty;
    public string MbClass { get; set; } = string.Empty;

    internal static ComponentRecord Read(BinaryReader r) => new()
    {
        PathId = r.ReadInt64(),
        TypeName = SceneArchive.ReadText(r),
        GameObjectId = r.ReadInt64(),
        CompOrder = r.ReadInt32(),
        MbStatus = SceneArchive.ReadText(r),
        MbAssembly = SceneArchive.ReadText(r),
        MbClass = SceneArchive.ReadText(r),
    };

    internal void Write(BinaryWriter w)
    {
        w.Write(PathId);
        SceneArchive.WriteText(w, TypeName);
        w.Write(GameObjectId);
        w.Write(CompOrder);
        SceneArchive.WriteText(w, MbStatus);
        SceneArchive.WriteText(w, MbAssembly);
        SceneArchive.WriteText(w, MbClass);
    }
}

public sealed class ExternalRecord
{
    public int FileId { get; set; }
    public string ExternalPath { get; set; } = string.Empty;

    internal static ExternalRecord Read(BinaryReader r) => new()
    {
        FileId = r.ReadInt32(),
        ExternalPath = SceneArchive.ReadText(r),
    };

    internal void Write(BinaryWriter w)
    {
        w.Write(FileId);
        SceneArchive.WriteText(w, ExternalPath);
    }
}
"""


def local_usernames():
    names = set()
    for candidate in (
        getpass.getuser(),
        Path.home().name,
        os.environ.get('USERNAME'),
        os.environ.get('USER'),
    ):
        if candidate:
            names.add(candidate)
    return tuple(sorted(names))


def is_sensitive_or_excluded(text):
    return bool(text and (EXCLUDED.search(text) or SENSITIVE.search(text)))


def find_privacy_violation(text, usernames=None):
    """Return a short violation reason string, or None if text is clean."""
    if not text:
        return None
    if WINDOWS_DRIVE_RE.search(text):
        return 'windows_drive_path'
    if UNC_PATH_RE.search(text):
        return 'unc_path'
    if POSIX_ROOT_RE.search(text):
        return 'posix_abs_path'
    if FILE_URI_RE.search(text):
        return 'file_uri'
    users = local_usernames() if usernames is None else usernames
    lowered = text.casefold()
    for user in users:
        if not user:
            continue
        if len(user) >= 3:
            if user.casefold() in lowered:
                return 'local_username'
        elif re.search(rf'(?<![^\W_]){re.escape(user)}(?![^\W_])', text, re.I):
            return 'local_username'
    if EXCLUDED.search(text):
        return 'excluded_token'
    if SENSITIVE.search(text):
        return 'sensitive_token'
    return None


def validate_external_path(external_path, usernames=None):
    """Ensure a scene external path is a safe relative Unity asset reference."""
    if not isinstance(external_path, str) or not external_path:
        raise ValueError(f'Empty or invalid external path: {external_path!r}')
    if '..' in external_path.replace('\\', '/').split('/'):
        raise ValueError(f'Traversal external path rejected: {external_path!r}')
    reason = find_privacy_violation(external_path, usernames=usernames)
    if reason is not None:
        raise ValueError(f'Unsafe external path ({reason})')
    if not SAFE_EXTERNAL_RE.fullmatch(external_path):
        raise ValueError(f'Unexpected external path format: {external_path!r}')
    return external_path


def redact_game_object_name(name):
    """Redact GameObject.m_Name if it matches EXCLUDED or SENSITIVE."""
    if name is None:
        return '', 0
    if is_sensitive_or_excluded(name):
        return None, 1
    return name, 0


def redact_optional_text(value):
    """Redact optional metadata text (e.g. mb_class, mb_assembly) if sensitive."""
    if value is None:
        return None, False
    if is_sensitive_or_excluded(value):
        return None, True
    return value, False


def redact_scene_path(scene_idx, scene_path):
    """Redact scene path if it matches EXCLUDED or SENSITIVE."""
    if is_sensitive_or_excluded(scene_path):
        return f'<redacted:scene_{scene_idx}>', True
    return scene_path, False


def compute_scenes_sha256(ordered_scenes):
    """Deterministically hash ordered (scene, path, digest) triples."""
    payload = json.dumps(
        [[int(s), str(p), str(d)] for s, p, d in ordered_scenes],
        separators=(',', ':'),
    ).encode('utf-8')
    return sha(payload)


def read_pins(out_dir=OUT, dest_dir=DEST, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE):
    """Read and verify all pinned inputs before or after extraction/staging."""
    code_path = out_dir / 'code.json'
    code = json.loads(code_path.read_text(encoding='utf-8'))
    if code.get('version') != EXPECTED_VERSION:
        raise ValueError(f"Expected version {EXPECTED_VERSION!r}, got {code.get('version')!r}")
    catalog_raw = (cache_dir / CATALOG).read_bytes()
    catalog_digest = sha(catalog_raw)
    if catalog_digest != code.get('dmm_catalog'):
        raise ValueError('Catalog SHA-256 mismatch against code.json')
    metadata_path = data_dir / 'il2cpp_data/Metadata/global-metadata.dat'
    metadata_digest = sha(metadata_path.read_bytes())
    if metadata_digest != code.get('dmm_metadata_sha256'):
        raise ValueError('global-metadata.dat SHA-256 mismatch against code.json')

    scenes_csv_path = out_dir / 'scenes.csv'
    scenes_csv_bytes = scenes_csv_path.read_bytes()
    scenes_csv_digest = sha(scenes_csv_bytes)
    with scenes_csv_path.open(encoding='utf-8-sig', newline='') as f:
        csv_rows = list(csv.DictReader(f))
    if len(csv_rows) != EXPECTED_SCENES:
        raise ValueError(f'Expected {EXPECTED_SCENES} rows in scenes.csv, got {len(csv_rows)}')

    with closing(readonly(dest_dir / 'scenes.sqlite3')) as sdb:
        ordered_scenes = sdb.execute(
            'SELECT scene, path, digest FROM scenes ORDER BY scene'
        ).fetchall()
    if len(ordered_scenes) != EXPECTED_SCENES:
        raise ValueError(f'Expected {EXPECTED_SCENES} rows in scenes.sqlite3, got {len(ordered_scenes)}')

    for i, ((scene_idx, db_path, _), csv_row) in enumerate(zip(ordered_scenes, csv_rows)):
        if scene_idx != i or int(csv_row['index']) != i or csv_row['scene'] != db_path:
            raise ValueError(f'scenes.csv / scenes.sqlite3 mismatch at index {i}')

    scenes_sha256 = compute_scenes_sha256(ordered_scenes)
    return {
        'version': code['version'],
        'catalog': catalog_digest,
        'metadata': metadata_digest,
        'scenes_csv_sha256': scenes_csv_digest,
        'scenes_sha256': scenes_sha256,
        'scenes': ordered_scenes,
    }


def verify_pins_unchanged(before, out_dir=OUT, dest_dir=DEST, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE):
    after = read_pins(out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)
    for key in ('version', 'catalog', 'metadata', 'scenes_csv_sha256', 'scenes_sha256'):
        if after[key] != before[key]:
            raise ValueError(f'Input pin drifted for {key}')
    return after


def validate_scene_graph(scene_idx, game_objects, transforms, components):
    """Validate parent-child reciprocity, acyclicity, depths, and component backrefs.

    Returns (roots_count, max_depth, depth_by_tr_id).
    """
    if not isinstance(game_objects, dict):
        game_objects = {go['path_id']: go for go in game_objects}
    if not isinstance(transforms, dict):
        transforms = {tr['path_id']: tr for tr in transforms}
    comp_map = components if isinstance(components, dict) else {c['path_id']: c for c in components}

    # Check GameObject -> component backrefs and single-Transform invariant.
    seen_from_go = set()
    for go_id, go in game_objects.items():
        comp_ids = go['component_ids']
        tr_matches = []
        for cid in comp_ids:
            comp = comp_map.get(cid)
            if comp is None:
                raise ValueError(f'Scene {scene_idx}: GameObject {go_id} references missing component {cid}')
            if comp['game_object_id'] != go_id:
                raise ValueError(
                    f'Scene {scene_idx}: component backref mismatch on {cid}: '
                    f'expected GO {go_id}, got {comp["game_object_id"]}'
                )
            seen_from_go.add(cid)
            if comp['type_name'] in ('Transform', 'RectTransform'):
                tr_matches.append(cid)
        if len(tr_matches) != 1:
            raise ValueError(f'Scene {scene_idx}: GameObject {go_id} has {len(tr_matches)} transforms')
        if go['transform_id'] != tr_matches[0]:
            raise ValueError(f'Scene {scene_idx}: GameObject {go_id} transform_id mismatch')

    for cid, comp in comp_map.items():
        go_id = comp['game_object_id']
        if go_id is not None and cid not in seen_from_go:
            raise ValueError(f'Scene {scene_idx}: component {cid} claims GO {go_id} but is absent from m_Component')

    # Check mutual parent-child references.
    roots = []
    for tid, tr in transforms.items():
        parent_id = tr['parent_id']
        if parent_id == 0:
            if tr['sibling_index'] != -1:
                raise ValueError(f'Scene {scene_idx}: root transform {tid} has sibling_index {tr["sibling_index"]}')
            roots.append(tid)
        else:
            parent = transforms.get(parent_id)
            if parent is None:
                raise ValueError(f'Scene {scene_idx}: transform {tid} references missing parent {parent_id}')
            children = parent['child_ids']
            if children.count(tid) != 1:
                raise ValueError(
                    f'Scene {scene_idx}: parent {parent_id} lists child {tid} {children.count(tid)} times'
                )
            s_idx = tr['sibling_index']
            if not (0 <= s_idx < len(children)) or children[s_idx] != tid:
                raise ValueError(f'Scene {scene_idx}: transform {tid} sibling_index {s_idx} mismatch')

        seen_children = set()
        for idx, cid in enumerate(tr['child_ids']):
            if cid in seen_children:
                raise ValueError(f'Scene {scene_idx}: duplicate child {cid} under transform {tid}')
            seen_children.add(cid)
            child = transforms.get(cid)
            if child is None:
                raise ValueError(f'Scene {scene_idx}: transform {tid} references missing child {cid}')
            if child['parent_id'] != tid or child['sibling_index'] != idx:
                raise ValueError(f'Scene {scene_idx}: child {cid} parent backref mismatch under {tid}')

    # Iterative cycle detection and depth computation.
    depth_by_id = {}
    max_depth = 0
    stack = [(rid, 0) for rid in reversed(roots)]
    while stack:
        node_id, depth = stack.pop()
        if node_id in depth_by_id:
            raise ValueError(f'Scene {scene_idx}: cycle detected at transform {node_id}')
        depth_by_id[node_id] = depth
        if depth > max_depth:
            max_depth = depth
        children = transforms[node_id]['child_ids']
        for cid in reversed(children):
            stack.append((cid, depth + 1))

    if len(depth_by_id) != len(transforms):
        raise ValueError(
            f'Scene {scene_idx}: cycle or unreachable transform detected '
            f'(visited {len(depth_by_id)} of {len(transforms)})'
        )
    return len(roots), max_depth, depth_by_id


def pack_text(buf, value):
    data = value.encode('utf-8') if value else b''
    buf.extend(struct.pack('<I', len(data)))
    if data:
        buf.extend(data)


def append_scene_binary(buf, scene_idx, safe_path, go_rows, tr_rows, child_ids_map, comp_rows, ext_rows):
    buf.extend(struct.pack('<i', scene_idx))
    pack_text(buf, safe_path)

    buf.extend(struct.pack('<i', len(go_rows)))
    for row in go_rows:
        # (scene, path_id, name, name_redacted, layer, tag, is_active, transform_id, component_count, mb_count)
        _, path_id, name, name_redacted, layer, tag, is_active, transform_id, comp_count, mb_count = row
        buf.extend(struct.pack('<q', path_id))
        pack_text(buf, '' if name is None else name)
        buf.extend(struct.pack('<BiiBqii', name_redacted, layer, tag, is_active, transform_id, comp_count, mb_count))

    buf.extend(struct.pack('<i', len(tr_rows)))
    for row in tr_rows:
        (
            _, path_id, go_id, is_rect, parent_id, sibling_index, _child_count, depth,
            pos_x, pos_y, pos_z, scale_x, scale_y, scale_z,
            anchor_min_x, anchor_min_y, anchor_max_x, anchor_max_y,
            anchored_x, anchored_y, size_x, size_y, pivot_x, pivot_y,
        ) = row
        child_ids = child_ids_map[path_id]
        buf.extend(struct.pack('<qqBqi', path_id, go_id, is_rect, parent_id, sibling_index))
        buf.extend(struct.pack('<i', len(child_ids)))
        for cid in child_ids:
            buf.extend(struct.pack('<q', cid))
        buf.extend(struct.pack('<idddddd', depth, pos_x, pos_y, pos_z, scale_x, scale_y, scale_z))
        if is_rect:
            buf.extend(struct.pack(
                '<dddddddddd',
                anchor_min_x, anchor_min_y, anchor_max_x, anchor_max_y,
                anchored_x, anchored_y, size_x, size_y, pivot_x, pivot_y,
            ))

    buf.extend(struct.pack('<i', len(comp_rows)))
    for row in comp_rows:
        _, path_id, type_name, go_id, comp_order, mb_status, mb_assembly, mb_class = row
        buf.extend(struct.pack('<q', path_id))
        pack_text(buf, type_name)
        buf.extend(struct.pack('<qi', 0 if go_id is None else go_id, -1 if comp_order is None else comp_order))
        pack_text(buf, '' if mb_status is None else mb_status)
        pack_text(buf, '' if mb_assembly is None else mb_assembly)
        pack_text(buf, '' if mb_class is None else mb_class)

    buf.extend(struct.pack('<i', len(ext_rows)))
    for _, file_id, ext_path in ext_rows:
        buf.extend(struct.pack('<i', file_id))
        pack_text(buf, ext_path)


def extract_scene(scene_idx, scene_path, expected_digest, mb_parity, data_dir=DEFAULT_DATA, usernames=None):
    raw = (data_dir / f'level{scene_idx}').read_bytes()
    actual_digest = sha(raw)
    if actual_digest != expected_digest:
        raise ValueError(f'Scene level{scene_idx} digest mismatch: {actual_digest} != {expected_digest}')

    env = UnityPy.load(raw)
    safe_path, path_redacted = redact_scene_path(scene_idx, scene_path)

    ext_rows = []
    for file_id, ext in enumerate(env.file.externals, 1):
        safe_ext = validate_external_path(ext.path, usernames=usernames)
        ext_rows.append((scene_idx, file_id, safe_ext))

    game_objects = {}
    transforms = {}
    tr_raw = {}
    components = {}
    ui_rows = []
    type_counts = Counter()
    ui_counts = Counter()
    decoded_mbs = 0
    redacted_gos = 0
    redacted_mb_classes = 0
    redacted_mb_assemblies = 0

    for obj in env.objects:
        tname = obj.type.name
        type_counts[tname] += 1
        pid = obj.path_id

        if tname == 'GameObject':
            d = obj.read_typetree(check_read=True)
            comp_ids = []
            for entry in d['m_Component']:
                ref = entry['component']
                if ref['m_FileID'] != 0:
                    raise ValueError(f'Scene {scene_idx}: external component ref on GO {pid}')
                comp_ids.append(ref['m_PathID'])
            clean_name, is_redacted = redact_game_object_name(d['m_Name'])
            if is_redacted:
                redacted_gos += 1
            game_objects[pid] = {
                'path_id': pid,
                'name': clean_name,
                'name_redacted': is_redacted,
                'layer': int(d['m_Layer']),
                'tag': int(d['m_Tag']),
                'is_active': int(bool(d['m_IsActive'])),
                'component_ids': comp_ids,
                'transform_id': 0,
            }
            continue

        if tname in ('Transform', 'RectTransform'):
            d = obj.read_typetree(check_read=True)
            go_id = int(d['m_GameObject']['m_PathID'])
            father = d['m_Father']
            if father['m_FileID'] != 0:
                raise ValueError(f'Scene {scene_idx}: external parent ref on transform {pid}')
            child_ids = []
            for c_ref in d['m_Children']:
                if c_ref['m_FileID'] != 0:
                    raise ValueError(f'Scene {scene_idx}: external child ref on transform {pid}')
                child_ids.append(int(c_ref['m_PathID']))
            transforms[pid] = {
                'path_id': pid,
                'game_object_id': go_id,
                'is_rect': 1 if tname == 'RectTransform' else 0,
                'parent_id': int(father['m_PathID']),
                'sibling_index': -1,
                'child_ids': child_ids,
            }
            tr_raw[pid] = d
            components[pid] = {
                'path_id': pid,
                'type_name': tname,
                'game_object_id': go_id,
                'comp_order': None,
                'mb_status': None,
                'mb_assembly': None,
                'mb_class': None,
            }
            continue

        if tname == 'MonoBehaviour':
            h = obj.parse_monobehaviour_head()
            go_id = int(h.m_GameObject.m_PathID)
            parity = mb_parity.get((scene_idx, pid))
            if parity is None:
                raise ValueError(f'Scene {scene_idx}: MonoBehaviour {pid} missing from scenes.sqlite3')
            p_go, p_asm, p_cls, p_status = parity
            if p_go != go_id:
                raise ValueError(
                    f'Scene {scene_idx}: MonoBehaviour {pid} game_object parity mismatch: {go_id} vs {p_go}'
                )
            if p_status == 'decoded':
                decoded_mbs += 1
            safe_asm, asm_red = redact_optional_text(p_asm)
            safe_cls, cls_red = redact_optional_text(p_cls)
            if asm_red:
                redacted_mb_assemblies += 1
            if cls_red:
                redacted_mb_classes += 1
            components[pid] = {
                'path_id': pid,
                'type_name': tname,
                'game_object_id': go_id,
                'comp_order': None,
                'mb_status': p_status,
                'mb_assembly': safe_asm,
                'mb_class': safe_cls,
            }
            continue

        d = obj.read_typetree(check_read=True)
        go_id = int(d['m_GameObject']['m_PathID']) if 'm_GameObject' in d else None
        components[pid] = {
            'path_id': pid,
            'type_name': tname,
            'game_object_id': go_id,
            'comp_order': None,
            'mb_status': None,
            'mb_assembly': None,
            'mb_class': None,
        }
        if tname in UI_NODE_TYPES:
            ui_counts[tname] += 1
            render_mode = sorting_order = override_sorting = None
            alpha = interactable = blocks_raycasts = None
            camera_depth = clear_flags = None
            controller_file_id = controller_path_id = None
            if tname == 'Canvas':
                render_mode = int(d['m_RenderMode'])
                sorting_order = int(d['m_SortingOrder'])
                override_sorting = int(bool(d['m_OverrideSorting']))
            elif tname == 'CanvasGroup':
                alpha = float(d['m_Alpha'])
                interactable = int(bool(d['m_Interactable']))
                blocks_raycasts = int(bool(d['m_BlocksRaycasts']))
            elif tname == 'Camera':
                camera_depth = float(d['m_Depth'])
                clear_flags = int(d['m_ClearFlags'])
            elif tname == 'Animator':
                ctrl = d['m_Controller']
                controller_file_id = int(ctrl['m_FileID'])
                controller_path_id = int(ctrl['m_PathID'])
            ui_rows.append((
                scene_idx, pid, tname, go_id,
                render_mode, sorting_order, override_sorting,
                alpha, interactable, blocks_raycasts,
                camera_depth, clear_flags,
                controller_file_id, controller_path_id,
            ))

    # Populate comp_order, transform_id, and sibling_index before validation.
    for go_id, go in game_objects.items():
        tr_id = 0
        for order, cid in enumerate(go['component_ids']):
            comp = components.get(cid)
            if comp is not None:
                comp['comp_order'] = order
                if comp['type_name'] in ('Transform', 'RectTransform'):
                    tr_id = cid
        go['transform_id'] = tr_id

    for tid, tr in transforms.items():
        for s_idx, cid in enumerate(tr['child_ids']):
            child = transforms.get(cid)
            if child is not None and child['parent_id'] == tid:
                child['sibling_index'] = s_idx

    roots, max_depth, depth_by_id = validate_scene_graph(scene_idx, game_objects, transforms, components)

    go_rows = []
    for pid in sorted(game_objects):
        go = game_objects[pid]
        mb_count = sum(1 for cid in go['component_ids'] if components[cid]['type_name'] == 'MonoBehaviour')
        go_rows.append((
            scene_idx, pid, go['name'], go['name_redacted'],
            go['layer'], go['tag'], go['is_active'],
            go['transform_id'], len(go['component_ids']), mb_count,
        ))

    tr_rows = []
    child_ids_map = {}
    num_plain_tr = 0
    num_rect_tr = 0
    for pid in sorted(transforms):
        tr = transforms[pid]
        d = tr_raw[pid]
        pos = d['m_LocalPosition']
        scale = d['m_LocalScale']
        child_ids_map[pid] = tr['child_ids']
        if tr['is_rect']:
            num_rect_tr += 1
            amin = d['m_AnchorMin']
            amax = d['m_AnchorMax']
            apos = d['m_AnchoredPosition']
            size = d['m_SizeDelta']
            pivot = d['m_Pivot']
            rect_vals = (
                float(amin['x']), float(amin['y']),
                float(amax['x']), float(amax['y']),
                float(apos['x']), float(apos['y']),
                float(size['x']), float(size['y']),
                float(pivot['x']), float(pivot['y']),
            )
        else:
            num_plain_tr += 1
            rect_vals = (None,) * 10
        tr_rows.append((
            scene_idx, pid, tr['game_object_id'], tr['is_rect'],
            tr['parent_id'], tr['sibling_index'], len(tr['child_ids']), depth_by_id[pid],
            float(pos['x']), float(pos['y']), float(pos['z']),
            float(scale['x']), float(scale['y']), float(scale['z']),
            *rect_vals,
        ))

    comp_rows = []
    for pid in sorted(components):
        c = components[pid]
        comp_rows.append((
            scene_idx, pid, c['type_name'], c['game_object_id'],
            c['comp_order'], c['mb_status'], c['mb_assembly'], c['mb_class'],
        ))

    ui_rows.sort(key=lambda r: r[1])
    count_rows = [(scene_idx, tname, cnt) for tname, cnt in sorted(type_counts.items())]
    mb_count_total = type_counts['MonoBehaviour']

    scene_row = (
        scene_idx, safe_path, actual_digest,
        sum(type_counts.values()), len(go_rows), roots, max_depth,
        num_plain_tr, num_rect_tr, mb_count_total, decoded_mbs,
        ui_counts['Canvas'], ui_counts['CanvasGroup'], ui_counts['Camera'], ui_counts['Animator'],
        len(ext_rows),
    )

    stats = {
        'redacted_game_objects': redacted_gos,
        'redacted_mb_classes': redacted_mb_classes,
        'redacted_mb_assemblies': redacted_mb_assemblies,
        'redacted_scene_paths': int(path_redacted),
        'type_counts': type_counts,
        'ui_counts': ui_counts,
    }
    return scene_row, safe_path, go_rows, tr_rows, child_ids_map, comp_rows, ui_rows, ext_rows, count_rows, stats


def scan_sqlite_for_privacy(db_path, usernames=None):
    """Scan every cell of every table in db_path for privacy violations."""
    violations = []
    with closing(readonly(db_path)) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for table in tables:
            for row in db.execute(f'SELECT * FROM "{table}"'):
                for col_idx, val in enumerate(row):
                    if isinstance(val, str):
                        reason = find_privacy_violation(val, usernames=usernames)
                        if reason is not None:
                            violations.append((table, col_idx, reason))
                            if len(violations) >= 10:
                                raise ValueError(f'Privacy violation(s) in {db_path.name}: {violations}')
    if violations:
        raise ValueError(f'Privacy violation(s) in {db_path.name}: {violations}')


def scan_csv_for_privacy(csv_path, usernames=None):
    violations = []
    with csv_path.open(encoding='utf-8', newline='') as f:
        reader = csv.reader(f)
        next(reader, None)  # skip header names
        for row_idx, row in enumerate(reader):
            for col_idx, cell in enumerate(row):
                reason = find_privacy_violation(cell, usernames=usernames)
                if reason is not None:
                    violations.append((row_idx, col_idx, reason))
                    if len(violations) >= 10:
                        raise ValueError(f'Privacy violation(s) in {csv_path.name}: {violations}')
    if violations:
        raise ValueError(f'Privacy violation(s) in {csv_path.name}: {violations}')


def scan_json_values_for_privacy(obj, label, path='$', usernames=None):
    if isinstance(obj, str):
        reason = find_privacy_violation(obj, usernames=usernames)
        if reason is not None:
            raise ValueError(f'Privacy violation in {label} at {path}: {reason}')
    elif isinstance(obj, dict):
        for k, v in obj.items():
            scan_json_values_for_privacy(v, label, f'{path}.{k}', usernames=usernames)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            scan_json_values_for_privacy(v, label, f'{path}[{i}]', usernames=usernames)


def scan_text_file_for_privacy(file_path, usernames=None):
    text = file_path.read_text(encoding='utf-8')
    reason = find_privacy_violation(text, usernames=usernames)
    if reason is not None:
        raise ValueError(f'Privacy violation in {file_path.name}: {reason}')


def build_and_verify_csharp(
    stage_dir,
    bin_path,
    expected_scenes,
    expected_gos,
    expected_transforms,
    expected_rect_transforms,
    expected_roots,
    expected_max_depth,
    expected_components,
    expected_mbs,
    expected_externals,
    pins,
):
    template_dir = Path(__file__).with_name('recovery_templates')
    cs_model = stage_dir / 'SceneGraph.cs'
    cs_check = stage_dir / 'CheckSceneGraph.cs'
    csproj = stage_dir / 'SceneGraph.csproj'

    cs_model.write_text(SCENE_GRAPH_CS, encoding='utf-8')
    cs_check.write_text((template_dir / 'CheckSceneGraph.cs.in').read_text(encoding='utf-8'), encoding='utf-8')
    csproj.write_text((template_dir / 'Recovery.csproj.in').read_text(encoding='utf-8'), encoding='utf-8')

    scan_text_file_for_privacy(cs_model)
    scan_text_file_for_privacy(cs_check)

    env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')
    subprocess.run(
        ['dotnet', 'build', 'SceneGraph.csproj', '-c', 'Release', '--nologo',
         '-p:RestoreSources=' + str(stage_dir.resolve())],
        cwd=stage_dir, env=env, check=True,
    )
    dll = stage_dir / 'bin/Release/net6.0/SceneGraph.dll'
    runtimeconfig = stage_dir / 'bin/Release/net6.0/SceneGraph.runtimeconfig.json'
    proc = subprocess.run(
        ['dotnet', str(dll.resolve()), str(bin_path.resolve()),
         str(expected_scenes), str(expected_gos), str(expected_roots), str(expected_mbs)],
        cwd=stage_dir, env=env, check=True, capture_output=True, text=True,
    )
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    expected_report = {
        'scenes': expected_scenes,
        'game_objects': expected_gos,
        'transforms': expected_transforms,
        'rect_transforms': expected_rect_transforms,
        'roots': expected_roots,
        'max_depth': expected_max_depth,
        'components': expected_components,
        'monobehaviours': expected_mbs,
        'externals': expected_externals,
    }
    for key, expected_val in expected_report.items():
        if report.get(key) != expected_val:
            raise ValueError(f'C# report mismatch for {key}: {report.get(key)!r} != {expected_val!r} ({report})')
    roundtrip_bytes = report.get('roundtrip_bytes')
    if not isinstance(roundtrip_bytes, int) or isinstance(roundtrip_bytes, bool) or roundtrip_bytes <= 0:
        raise ValueError(f'C# report invalid roundtrip_bytes: {roundtrip_bytes!r} ({report})')

    dll_sha256 = sha(dll.read_bytes())
    verified = {
        'dll_sha256': dll_sha256,
        'roundtrip_bytes': report['roundtrip_bytes'],
        'scenes': report['scenes'],
        'game_objects': report['game_objects'],
        'transforms': report['transforms'],
        'rect_transforms': report['rect_transforms'],
        'roots': report['roots'],
        'max_depth': report['max_depth'],
        'components': report['components'],
        'monobehaviours': report['monobehaviours'],
        'externals': report['externals'],
        'metadata': pins['metadata'],
        'catalog': pins['catalog'],
        'version': pins['version'],
    }
    verified_path = stage_dir / 'verified.json'
    verified_path.write_text(json.dumps(verified, indent=2) + '\n', encoding='utf-8')
    scan_json_values_for_privacy(verified, 'verified.json')

    return {
        'staged': {
            'SceneGraph.cs': cs_model,
            'CheckSceneGraph.cs': cs_check,
            'SceneGraph.csproj': csproj,
            'SceneGraph.dll': dll,
            'SceneGraph.runtimeconfig.json': runtimeconfig,
            'verified.json': verified_path,
        },
        'verified': verified,
        'report': report,
    }


def build(out_dir=OUT, dest_dir=DEST, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE):
    t0 = time.monotonic()
    pins = read_pins(out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)
    usernames = local_usernames()

    with closing(readonly(dest_dir / 'scenes.sqlite3')) as sdb:
        mb_parity = {
            (scene, pid): (go_id, asm, cls, status)
            for scene, pid, go_id, asm, cls, status in sdb.execute(
                'SELECT scene, id, game_object, assembly, class, status FROM components'
            )
        }
    if len(mb_parity) != EXPECTED_MONOBEHAVIOURS:
        raise ValueError(f'Expected {EXPECTED_MONOBEHAVIOURS} MonoBehaviour parity rows, got {len(mb_parity)}')

    dest_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest_dir) as tmp:
        stage = Path(tmp)
        sqlite_path = stage / SQLITE_NAME
        csv_path = stage / CSV_NAME
        summary_path = stage / SUMMARY_NAME
        bin_path = stage / 'scenes_graph.bin'
        cs_stage = stage / 'cs_build'
        cs_stage.mkdir()

        archive_buf = bytearray()
        archive_buf.extend(ARCHIVE_MAGIC)
        archive_buf.extend(struct.pack('<Ii', ARCHIVE_VERSION, len(pins['scenes'])))

        scene_rows_out = []
        total_type_counts = Counter()
        total_ui_counts = Counter()
        total_redacted_gos = 0
        total_redacted_mb_classes = 0
        total_redacted_mb_assemblies = 0
        total_redacted_scene_paths = 0
        seen_mb_keys = set()

        with closing(sqlite3.connect(sqlite_path)) as db:
            db.executescript(SCHEMA_SQL)
            db.execute(
                'INSERT INTO source VALUES(?,?,?,?)',
                (pins['catalog'], pins['metadata'], pins['version'], pins['scenes_sha256']),
            )
            for idx, scene_path, expected_digest in pins['scenes']:
                (
                    scene_row, safe_path, go_rows, tr_rows, child_ids_map,
                    comp_rows, ui_rows, ext_rows, count_rows, stats,
                ) = extract_scene(idx, scene_path, expected_digest, mb_parity, data_dir=data_dir, usernames=usernames)

                db.execute('INSERT INTO scenes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', scene_row)
                db.executemany('INSERT INTO game_objects VALUES(?,?,?,?,?,?,?,?,?,?)', go_rows)
                db.executemany('INSERT INTO transforms VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', tr_rows)
                db.executemany('INSERT INTO components VALUES(?,?,?,?,?,?,?,?)', comp_rows)
                if ui_rows:
                    db.executemany('INSERT INTO ui_nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', ui_rows)
                if ext_rows:
                    db.executemany('INSERT INTO scene_externals VALUES(?,?,?)', ext_rows)
                db.executemany('INSERT INTO object_counts VALUES(?,?,?)', count_rows)

                for c in comp_rows:
                    if c[2] == 'MonoBehaviour':
                        seen_mb_keys.add((idx, c[1]))

                append_scene_binary(archive_buf, idx, safe_path, go_rows, tr_rows, child_ids_map, comp_rows, ext_rows)
                scene_rows_out.append(scene_row)
                total_type_counts.update(stats['type_counts'])
                total_ui_counts.update(stats['ui_counts'])
                total_redacted_gos += stats['redacted_game_objects']
                total_redacted_mb_classes += stats['redacted_mb_classes']
                total_redacted_mb_assemblies += stats['redacted_mb_assemblies']
                total_redacted_scene_paths += stats['redacted_scene_paths']

                if idx % 10 == 9:
                    gc.collect()
                    print(f'{idx + 1} / {len(pins["scenes"])}', flush=True)
            db.commit()

        # Check full MonoBehaviour parity set equality.
        if seen_mb_keys != set(mb_parity.keys()):
            missing = len(mb_parity.keys() - seen_mb_keys)
            extra = len(seen_mb_keys - mb_parity.keys())
            raise ValueError(f'MonoBehaviour parity mismatch: {missing} missing, {extra} extra')

        # Compute totals and assert exact structural invariants.
        total_objects = sum(r[3] for r in scene_rows_out)
        total_gos = sum(r[4] for r in scene_rows_out)
        total_roots = sum(r[5] for r in scene_rows_out)
        max_depth = max(r[6] for r in scene_rows_out)
        total_plain_tr = sum(r[7] for r in scene_rows_out)
        total_rect_tr = sum(r[8] for r in scene_rows_out)
        total_mbs = sum(r[9] for r in scene_rows_out)
        total_decoded_mbs = sum(r[10] for r in scene_rows_out)
        total_externals = sum(r[15] for r in scene_rows_out)

        checks = (
            ('total_objects', total_objects, EXPECTED_TOTAL_OBJECTS),
            ('game_objects', total_gos, EXPECTED_GAME_OBJECTS),
            ('transforms', total_plain_tr, EXPECTED_TRANSFORMS),
            ('rect_transforms', total_rect_tr, EXPECTED_RECT_TRANSFORMS),
            ('roots', total_roots, EXPECTED_ROOTS),
            ('monobehaviours', total_mbs, EXPECTED_MONOBEHAVIOURS),
            ('decoded_monobehaviours', total_decoded_mbs, EXPECTED_DECODED_MONOBEHAVIOURS),
        )
        for label, actual, expected in checks:
            if actual != expected:
                raise ValueError(f'Structural invariant failed for {label}: {actual} != {expected}')
        if total_gos != total_plain_tr + total_rect_tr:
            raise ValueError(f'game_objects ({total_gos}) != transforms + rect_transforms ({total_plain_tr + total_rect_tr})')

        # Write CSV summary.
        with csv_path.open('w', encoding='utf-8', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(CSV_COLUMNS)
            writer.writerows(scene_rows_out)

        # Write temporary binary payload, compile & run C# round-trip verifier, then delete .bin.
        bin_path.write_bytes(archive_buf)
        del archive_buf
        try:
            cs_result = build_and_verify_csharp(
                cs_stage, bin_path,
                len(pins['scenes']), total_gos, total_plain_tr, total_rect_tr,
                total_roots, max_depth, total_objects - total_gos, total_mbs,
                total_externals, pins,
            )
        finally:
            bin_path.unlink(missing_ok=True)
        if bin_path.exists():
            raise RuntimeError('Temporary binary archive was not deleted')

        # Re-verify all input pins AFTER extraction and C# staging.
        verify_pins_unchanged(pins, out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)

        summary = {
            'version': pins['version'],
            'catalog': pins['catalog'],
            'metadata': pins['metadata'],
            'scenes_sha256': pins['scenes_sha256'],
            'scenes': len(pins['scenes']),
            'total_objects': total_objects,
            'unique_object_types': len(total_type_counts),
            'game_objects': total_gos,
            'transforms': total_plain_tr,
            'rect_transforms': total_rect_tr,
            'components': total_objects - total_gos,
            'roots': total_roots,
            'max_depth': max_depth,
            'monobehaviours': total_mbs,
            'decoded_monobehaviours': total_decoded_mbs,
            'ui_nodes': {
                'Canvas': total_ui_counts['Canvas'],
                'CanvasGroup': total_ui_counts['CanvasGroup'],
                'Camera': total_ui_counts['Camera'],
                'Animator': total_ui_counts['Animator'],
                'total': sum(total_ui_counts[t] for t in UI_NODE_TYPES),
            },
            'external_entries': total_externals,
            'redacted_game_objects': total_redacted_gos,
            'redacted_mb_classes': total_redacted_mb_classes,
            'redacted_mb_assemblies': total_redacted_mb_assemblies,
            'redacted_scene_paths': total_redacted_scene_paths,
            'redacted_external_paths': 0,
            'read_errors': 0,
            'parent_child_mismatches': 0,
            'cycles': 0,
            'component_backref_mismatches': 0,
            'monobehaviour_parity_mismatches': 0,
            'errors': 0,
            'csharp_dll_sha256': cs_result['verified']['dll_sha256'],
            'csharp_roundtrip_bytes': cs_result['verified']['roundtrip_bytes'],
            'csharp_verified_scenes': cs_result['verified']['scenes'],
            'csharp_verified_nodes': cs_result['verified']['game_objects'],
            'csharp_verified_components': cs_result['verified']['components'],
        }
        summary_path.write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')

        # Privacy scans before publishing.
        scan_sqlite_for_privacy(sqlite_path, usernames=usernames)
        scan_csv_for_privacy(csv_path, usernames=usernames)
        scan_json_values_for_privacy(summary, SUMMARY_NAME, usernames=usernames)
        for name, path in cs_result['staged'].items():
            if name.endswith('.cs'):
                scan_text_file_for_privacy(path, usernames=usernames)

        # Publish C# artifacts atomically into .local/dmm/recovery/scene_graph/.
        cs_dest = dest_dir / CSHARP_DIR_NAME
        cs_dest.mkdir(parents=True, exist_ok=True)
        publish_atomic_set([(cs_result['staged'][name], cs_dest / name) for name in CSHARP_FILES])

        # Publish SQLite, CSV, and JSON atomically into .local/dmm/recovery/ (summary LAST!).
        publish_atomic_set([
            (sqlite_path, dest_dir / SQLITE_NAME),
            (csv_path, dest_dir / CSV_NAME),
            (summary_path, dest_dir / SUMMARY_NAME),
        ])

    elapsed = time.monotonic() - t0
    print(f'Completed in {elapsed:.2f}s', flush=True)
    print(json.dumps(summary, indent=2), flush=True)
    return summary


if __name__ == '__main__':
    build()
