"""Project pinned prefab hierarchy, MonoBehaviour, and event inventories into a pure C# UI runtime."""
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
from functools import lru_cache
import getpass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import struct
import subprocess
from tempfile import TemporaryDirectory

from ui_trace import CATALOG_464, CATALOG_PATH, METADATA, OUT, _definitions, recover_media_and_ui

filters = _definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
publish_atomic_set = recover_media_and_ui.publish_atomic_set

VERSION = '4.6.4'
METADATA_464 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'
PREFABS_MANIFEST_464 = '2d779b3d60d08377c47dee3bf272cd31f58384964f9000f73b50cd5c34f2789a'

EXPECTED_BUNDLES = 13_893
EXPECTED_GAME_OBJECTS = 2_866_855
EXPECTED_TRANSFORMS = 886_167
EXPECTED_RECT_TRANSFORMS = 1_980_688
EXPECTED_ROOTS = 13_918
EXPECTED_MAX_DEPTH = 343
EXPECTED_UI_NODES = {'Canvas': 670_202, 'CanvasGroup': 501_524, 'Camera': 0, 'Animator': 23_303}
EXPECTED_TARGET_BUNDLES = 11_105
EXPECTED_TARGET_MBS = 161_963
EXPECTED_PREFAB_EDGES = 59_444
EXPECTED_EVENT_BUNDLES = 2_433

UI_KINDS = {'Canvas': 0, 'CanvasGroup': 1, 'Animator': 2}
ARCHIVE_MAGIC = b'PUI1'
ARCHIVE_VERSION = 1

TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
ARCHIVE = 'prefab_ui_runtime.bin'
SUMMARY = 'prefab_ui_runtime_summary.json'
SOURCES = ('PrefabUiRuntime.cs', 'CheckPrefabUiRuntime.cs')
PROJECT = 'PrefabUiRuntime.csproj'
DLL = 'PrefabUiRuntime.dll'
CONFIG = 'PrefabUiRuntime.runtimeconfig.json'
ARTIFACTS = (*SOURCES, PROJECT, DLL, CONFIG, 'verified.json')
ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}

PATH_PATTERN = re.compile(
    r'\bfile:|(?<![A-Za-z0-9])[A-Za-z]:[/\\]|\\\\|//|'
    r'(?<![\w./\\-])/(?:[^\s]|$)|'
    r'(?<![\w./\\-])/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)', re.I)
EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)


def safe_getpass_user():
    try:
        return getpass.getuser()
    except Exception:
        return None


def local_usernames():
    return {Path.home().name, os.getenv('USERNAME'), os.getenv('USER'), safe_getpass_user()}


@lru_cache(maxsize=64)
def username_pattern(name):
    literal = re.escape(name)
    return re.compile(literal if len(name) >= 3 else rf'(?<![^\W_]){literal}(?![^\W_])', re.I)


def validate_text(value, usernames=None):
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if usernames is None:
        usernames = local_usernames()
    if (PATH_PATTERN.search(value) or filters.EXCLUDED.search(value)
            or filters.SENSITIVE.search(value) or EXTRA.search(value)
            or any(n and username_pattern(n).search(value) for n in usernames)):
        raise ValueError('Disallowed prefab UI text')


def validate_json(value, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for name, child in value.items():
            if name not in ('dll_sha256', 'prefabs_manifest_sha256'):
                validate_text(name, usernames)
            validate_json(child, usernames)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError('Expected JSON value')


def validate_dll(data, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    for name in filter(None, usernames):
        for encoding in ('utf-8', 'utf-16le'):
            literal = re.escape(name.encode(encoding))
            if len(name) < 3:
                sep = rb'[/\\]' if encoding == 'utf-8' else rb'[/\\]\x00'
                literal = sep + literal + rb'(?:' + sep + rb'|$)'
            if re.search(literal, data, re.I):
                raise ValueError('Local user in prefab UI binary')


def digest(path):
    h = sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def check(ok, label):
    if not ok:
        raise ValueError('Prefab UI runtime mismatch in ' + label)


def verify_prefab_graph_inventory(db, summary):
    bundles, gos, roots, max_depth, trs, rtrs = db.execute(
        'SELECT count(*), sum(game_objects), sum(roots), max(max_depth), '
        'sum(transforms), sum(rect_transforms) FROM prefab_bundles'
    ).fetchone()
    go_rows = db.execute('SELECT count(*) FROM game_objects').fetchone()[0]
    tr_rows = db.execute('SELECT sum(is_rect=0), sum(is_rect=1) FROM transforms').fetchone()
    ui = dict(db.execute('SELECT type_name, count(*) FROM ui_nodes GROUP BY 1'))
    ui_full = {k: ui.get(k, 0) for k in EXPECTED_UI_NODES}
    check(
        bundles == summary['bundles'] == EXPECTED_BUNDLES
        and gos == go_rows == summary['game_objects'] == EXPECTED_GAME_OBJECTS
        and trs == tr_rows[0] == summary['transforms'] == EXPECTED_TRANSFORMS
        and rtrs == tr_rows[1] == summary['rect_transforms'] == EXPECTED_RECT_TRANSFORMS
        and roots == summary['roots'] == EXPECTED_ROOTS
        and max_depth == summary['max_depth'] == EXPECTED_MAX_DEPTH
        and ui_full == EXPECTED_UI_NODES
        and set(ui).issubset(set(EXPECTED_UI_NODES))
        and summary['ui_nodes'] == {**EXPECTED_UI_NODES, 'total': sum(EXPECTED_UI_NODES.values())},
        'prefab_graph inventory',
    )


def verify_prefabs_inventory(db, summary):
    bundles = db.execute('SELECT count(*) FROM bundles').fetchone()[0]
    mbs = db.execute('SELECT count(*) FROM components').fetchone()[0]
    check(
        bundles == summary['bundles'] == EXPECTED_TARGET_BUNDLES
        and mbs == summary['target_components'] == EXPECTED_TARGET_MBS,
        'prefabs inventory',
    )


def verify_ui_wiring_inventory(db, summary):
    edges, distinct_bundles = db.execute(
        "SELECT count(*), count(DISTINCT container) FROM persistent_edges WHERE source_domain='prefab'"
    ).fetchone()
    wiring_row = db.execute(
        "SELECT persistent_event_calls - excluded_event_rows FROM wiring_sources WHERE source_domain='prefab'"
    ).fetchone()
    check(
        wiring_row is not None
        and edges == wiring_row[0] == EXPECTED_PREFAB_EDGES
        and distinct_bundles == EXPECTED_EVENT_BUNDLES
        and summary['errors'] == [],
        'ui_wiring inventory',
    )


@contextmanager
def snapshot(out=OUT, catalog=CATALOG_PATH, metadata=METADATA):
    """Hold validated read transactions across archive streaming and execution."""
    recovery = out / 'recovery'
    db_specs = (
        ('prefab_graph', 'prefab_graph.sqlite3', 'prefab_graph_summary.json',
         dict(catalog=CATALOG_464, metadata=METADATA_464, version=VERSION,
              prefabs_manifest_sha256=PREFABS_MANIFEST_464), 'quick_check'),
        ('prefabs', 'prefabs.sqlite3', 'prefab_summary.json',
         dict(catalog=CATALOG_464, metadata=METADATA_464), 'quick_check'),
        ('ui_wiring', 'ui_wiring.sqlite3', 'ui_wiring_summary.json',
         dict(catalog=CATALOG_464, metadata=METADATA_464, version=VERSION), 'integrity_check'),
    )
    paths = [out / 'code.json', catalog, metadata]
    for _, db_name, sum_name, _, _ in db_specs:
        paths.extend([recovery / db_name, recovery / sum_name])
    before = {path: digest(path) for path in paths}
    code = json.loads(paths[0].read_bytes())
    check(
        code['version'] == VERSION
        and code['dmm_catalog'] == before[catalog] == CATALOG_464
        and code['dmm_metadata_sha256'] == before[metadata] == METADATA_464,
        'code pins',
    )
    pins = dict(
        catalog=before[catalog],
        metadata=before[metadata],
        version=VERSION,
        prefabs_manifest_sha256=PREFABS_MANIFEST_464,
    )
    databases = {}
    with ExitStack() as stack:
        for name, db_name, sum_name, source, pragma in db_specs:
            summary = json.loads((recovery / sum_name).read_bytes())
            check(all(summary.get(k) == v for k, v in source.items()) and summary['errors'] == [],
                  name + ' summary')
            db = stack.enter_context(closing(recover_media_and_ui.readonly(recovery / db_name)))
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            check(
                db.execute(f'PRAGMA {pragma}').fetchall() == [('ok',)]
                and db.execute('SELECT ' + ','.join(source) + ' FROM source').fetchall()
                == [tuple(source.values())],
                name + ' integrity or source',
            )
            if name == 'prefab_graph':
                verify_prefab_graph_inventory(db, summary)
            elif name == 'prefabs':
                verify_prefabs_inventory(db, summary)
            else:
                verify_ui_wiring_inventory(db, summary)
            databases[name] = db
        yield pins, databases
        check(all(digest(path) == value for path, value in before.items()), 'input drift')


class CursorStream:
    """Iterate rows grouped by ascending integer bundle_idx from an ordered SQLite cursor."""
    def __init__(self, cursor):
        self.cursor = cursor
        self.pending = next(cursor, None)

    def take(self, bundle_idx):
        rows = []
        while self.pending is not None and self.pending[0] == bundle_idx:
            rows.append(self.pending)
            self.pending = next(self.cursor, None)
        if self.pending is not None and self.pending[0] < bundle_idx:
            raise ValueError('Out-of-order cursor stream')
        return rows

    def finish(self):
        check(self.pending is None, 'trailing cursor rows')


class ArchiveWriter:
    """Stream per-bundle little-endian slices with privacy redaction and zero full-graph buffering."""
    def __init__(self, stream, usernames=None):
        self.stream = stream
        self.users = local_usernames() if usernames is None else usernames
        self.cache = {}
        self.redactions = Counter()

    def encode_text(self, buf, field, value):
        if value is None:
            value = ''
        if value not in self.cache:
            try:
                validate_text(value, self.users)
                data = value.encode('utf-8')
            except ValueError:
                data = None
            self.cache[value] = data
        data = self.cache[value]
        if data is None:
            self.redactions[field] += 1
            data = b''
        buf.extend(struct.pack('<i', len(data)))
        buf.extend(data)

    def write(self, databases):
        pg = databases['prefab_graph']
        pf = databases['prefabs']
        uw = databases['ui_wiring']

        bundle_rows = pg.execute(
            'SELECT bundle_idx, bundle, digest, roots, max_depth, bundle_redacted, target_monobehaviours '
            'FROM prefab_bundles ORDER BY bundle_idx'
        ).fetchall()
        check(len(bundle_rows) > 0, 'empty prefab_bundles')

        by_name = {}
        by_digest = {}
        expected_tmb = {}
        for expected_idx, (idx, name, dig, _, _, redacted, tmb) in enumerate(bundle_rows):
            check(idx == expected_idx, 'noncontiguous bundle_idx')
            check(name not in by_name, 'duplicate bundle name')
            check(dig not in by_digest, 'duplicate bundle digest')
            by_name[name] = idx
            by_digest[dig] = (idx, redacted)
            expected_tmb[idx] = tmb

        pf_bundle_to_idx = {}
        for bname, dig in pf.execute('SELECT bundle, digest FROM bundles'):
            if bname in by_name:
                idx = by_name[bname]
                check(by_digest.get(dig) == (idx, 0), 'prefabs digest mismatch')
            else:
                match = by_digest.get(dig)
                check(match is not None and match[1] == 1, 'unmatched redacted prefab bundle')
                idx = match[0]
            pf_bundle_to_idx[bname] = idx

        mbs_by_bundle = defaultdict(list)
        for bname, pid, go_id, enabled, cls in pf.execute(
            'SELECT bundle, id, game_object, enabled, class FROM components ORDER BY bundle, id'
        ):
            check(bname in pf_bundle_to_idx, 'prefab component bundle')
            check(enabled in (0, 1), 'prefab component enabled flag')
            mbs_by_bundle[pf_bundle_to_idx[bname]].append((pid, go_id, enabled, cls or ''))
        for idx, rows in mbs_by_bundle.items():
            check(len(rows) == expected_tmb[idx], 'target_monobehaviours count parity')

        edges_by_bundle = defaultdict(list)
        for cont, src, src_cls, field, fid, tgt, tgt_cls, method in uw.execute(
            "SELECT container, source_id, source_class, event_field, file_id, target_id, "
            "target_class, method FROM persistent_edges WHERE source_domain='prefab' ORDER BY rowid"
        ):
            if cont in by_name:
                idx = by_name[cont]
            elif cont in pf_bundle_to_idx:
                idx = pf_bundle_to_idx[cont]
            else:
                raise ValueError('Prefab UI runtime mismatch in event container')
            edges_by_bundle[idx].append((src, fid, tgt, src_cls or '', field or '', tgt_cls or '', method or ''))

        self.stream.write(struct.pack('<4sIi', ARCHIVE_MAGIC, ARCHIVE_VERSION, len(bundle_rows)))

        go_stream = CursorStream(pg.execute(
            'SELECT bundle_idx, path_id, transform_id, is_active, component_count, mb_count '
            'FROM game_objects ORDER BY bundle_idx, path_id'
        ))
        tr_stream = CursorStream(pg.execute(
            'SELECT bundle_idx, path_id, game_object_id, parent_id, is_rect, sibling_index, '
            'child_count, depth FROM transforms ORDER BY bundle_idx, path_id'
        ))
        ui_stream = CursorStream(pg.execute(
            'SELECT bundle_idx, path_id, type_name, game_object_id, render_mode, sorting_order, '
            'alpha, interactable, blocks_raycasts, controller_file_id, controller_path_id '
            'FROM ui_nodes ORDER BY bundle_idx, path_id'
        ))

        pack_go = struct.Struct('<qqBii').pack
        pack_tr = struct.Struct('<qqqBiii').pack
        pack_ui_head = struct.Struct('<qqB').pack
        pack_canvas = struct.Struct('<ii').pack
        pack_cg = struct.Struct('<dBB').pack
        pack_anim = struct.Struct('<iq').pack
        pack_mb = struct.Struct('<qqB').pack
        pack_edge = struct.Struct('<qiq').pack

        for idx, name, _, roots, max_depth, redacted, _ in bundle_rows:
            gos = go_stream.take(idx)
            trs = tr_stream.take(idx)
            uis = ui_stream.take(idx)
            mbs = mbs_by_bundle.pop(idx, ())
            edges = edges_by_bundle.pop(idx, ())

            buf = bytearray()
            buf.extend(struct.pack('<iiiB', idx, roots, max_depth, redacted))
            self.encode_text(buf, 'bundle_name', name)

            buf.extend(struct.pack('<i', len(gos)))
            for _, pid, tid, active, comp_count, mb_count in gos:
                buf.extend(pack_go(pid, tid, active, comp_count, mb_count))

            buf.extend(struct.pack('<i', len(trs)))
            for _, pid, owner, parent, is_rect, sib, child_cnt, depth in trs:
                buf.extend(pack_tr(pid, owner, parent, is_rect, sib, child_cnt, depth))

            buf.extend(struct.pack('<i', len(uis)))
            for _, pid, kind_name, owner, rmode, sorder, alpha, interact, blocks, cfile, cpath in uis:
                check(kind_name in UI_KINDS, 'unexpected ui_node kind')
                kind = UI_KINDS[kind_name]
                buf.extend(pack_ui_head(pid, owner, kind))
                if kind == 0:
                    buf.extend(pack_canvas(rmode, sorder))
                elif kind == 1:
                    buf.extend(pack_cg(alpha, interact, blocks))
                else:
                    buf.extend(pack_anim(cfile, cpath))

            buf.extend(struct.pack('<i', len(mbs)))
            for pid, go_id, enabled, cls in mbs:
                buf.extend(pack_mb(pid, go_id, enabled))
                self.encode_text(buf, 'mb_class', cls)

            buf.extend(struct.pack('<i', len(edges)))
            for src, fid, tgt, scls, field, tcls, method in edges:
                buf.extend(pack_edge(src, fid, tgt))
                self.encode_text(buf, 'source_class', scls)
                self.encode_text(buf, 'event_field', field)
                self.encode_text(buf, 'target_class', tcls)
                self.encode_text(buf, 'method', method)

            self.stream.write(struct.pack('<i', len(buf)))
            self.stream.write(buf)

        go_stream.finish()
        tr_stream.finish()
        ui_stream.finish()
        check(not mbs_by_bundle and not edges_by_bundle, 'unconsumed prefab rows')
        return dict(redacted_strings=sum(self.redactions.values()), redacted_by_field=dict(self.redactions))


RUNTIME = r'''using static Recovered.PrefabUi.PrefabUiEngine;

namespace Recovered.PrefabUi;

public enum PrefabUiKind : byte
{
    Canvas = 0,
    CanvasGroup = 1,
    Animator = 2
}

public enum PrefabTargetKind : byte
{
    Null = 0,
    External = 1,
    LocalMonoBehaviour = 2,
    LocalAnimator = 3,
    LocalGameObject = 4,
    UnboundLocalOtherComponent = 5
}

public sealed class PrefabObject
{
    public long Id, TransformId;
    public bool ActiveSelf;
    public int ComponentCount, MbCount;
    public PrefabTransform Transform;
    public PrefabObject Parent;
    public readonly List<PrefabUiNode> Ui = new();
    public bool ActiveInHierarchy, EffectiveInteractable, EffectiveBlocksRaycasts, HasCanvas;
    public double EffectiveAlpha;
    public int SortingOrder;
    public bool Reachable => ActiveInHierarchy && EffectiveInteractable && EffectiveBlocksRaycasts;
}

public sealed class PrefabTransform
{
    public long Id, Owner, ParentId;
    public bool IsRect;
    public int SiblingIndex, ChildCount, Depth;
}

public sealed class PrefabUiNode
{
    public long Id, Owner, ControllerPath;
    public PrefabUiKind Kind;
    public int RenderMode, Order, ControllerFile;
    public double Alpha;
    public bool Interactable, BlocksRaycasts, Root;
    public PrefabObject Node;
}

public sealed class PrefabMonoBehaviour
{
    public long Id, GameObjectId;
    public bool Enabled;
    public string ClassName;
    public PrefabObject Node;
}

public sealed class PrefabEventCall
{
    public long SourceId, TargetId;
    public int FileId;
    public string SourceClass, EventField, TargetClass, Method;
    public PrefabMonoBehaviour Sender, TargetMb;
    public PrefabObject TargetObject;
    public PrefabTargetKind TargetKind;
    public bool Reachable;
}

public sealed class PrefabUiMetrics
{
    public int bundles, script_bearing_bundles, zero_go_bundles, event_bearing_bundles;
    public long game_objects, transforms, rect_transforms, roots;
    public int max_depth;
    public long target_monobehaviours;
    public long ui_nodes_total, canvases, canvas_groups, cameras, animators;
    public long root_canvases, nested_canvases;
    public long canvas_render_mode_overlay, canvas_render_mode_camera, canvas_render_mode_world;
    public long active_self_count, active_in_hierarchy_count, inactive_by_ancestor_count;
    public long canvas_groups_non_finite_alpha, canvas_groups_blocking, canvas_groups_non_interactable;
    public long prefab_event_edges, missing_senders;
    public long null_event_targets, external_event_targets;
    public long bound_local_targets, bound_local_mb_targets, bound_local_animator_targets, bound_local_game_object_targets;
    public long unbound_local_other_component_targets;
    public long reachable_bound_events, inactive_or_blocked_events;
    public long sender_disabled_events, target_disabled_events;
    public int parity_mismatches;
    public long roundtrip_bytes;
    public string[] errors = Array.Empty<string>();

    void Compare(long actual, long expected)
    {
        if (actual != expected) parity_mismatches++;
    }

    public void Check(int expectedBundles)
    {
        Compare(bundles, expectedBundles);
        Compare(game_objects, transforms + rect_transforms);
        Compare(active_self_count, active_in_hierarchy_count + inactive_by_ancestor_count);
        Compare(ui_nodes_total, canvases + canvas_groups + cameras + animators);
        Compare(cameras, 0);
        Compare(canvases, root_canvases + nested_canvases);
        Compare(canvases, canvas_render_mode_overlay + canvas_render_mode_camera + canvas_render_mode_world);
        Compare(bound_local_targets, bound_local_mb_targets + bound_local_animator_targets + bound_local_game_object_targets);
        Compare(prefab_event_edges, null_event_targets + external_event_targets
                + bound_local_targets + unbound_local_other_component_targets);
        Compare(bound_local_targets, reachable_bound_events + inactive_or_blocked_events);
        Require(parity_mismatches == 0 && missing_senders == 0 && canvas_groups_non_finite_alpha == 0);
    }
}

public sealed class PrefabBundle
{
    public int Index, ExpectedRoots, ExpectedMaxDepth;
    public bool BundleRedacted;
    public string BundleName;
    public readonly List<PrefabObject> Objects = new();
    public readonly List<PrefabTransform> Transforms = new();
    public readonly List<PrefabUiNode> UiNodes = new();
    public readonly List<PrefabMonoBehaviour> MonoBehaviours = new();
    public readonly List<PrefabEventCall> Events = new();

    public void Evaluate(PrefabUiMetrics m)
    {
        m.bundles++;
        if (Objects.Count == 0) m.zero_go_bundles++;
        if (MonoBehaviours.Count > 0) m.script_bearing_bundles++;
        if (Events.Count > 0) m.event_bearing_bundles++;
        m.game_objects += Objects.Count;
        m.ui_nodes_total += UiNodes.Count;
        m.target_monobehaviours += MonoBehaviours.Count;

        var objects = new Dictionary<long, PrefabObject>(Objects.Count);
        foreach (var n in Objects)
        {
            Require(n.Id != 0 && n.TransformId != 0 && n.ComponentCount > 0 && n.MbCount >= 0 && n.MbCount < n.ComponentCount);
            Require(objects.TryAdd(n.Id, n));
        }

        var byTransform = new Dictionary<long, PrefabObject>(Transforms.Count);
        foreach (var t in Transforms)
        {
            Require(t.Id != 0 && !objects.TryGetValue(t.Id, out _));
            Require(objects.TryGetValue(t.Owner, out var n) && n.TransformId == t.Id);
            Require(byTransform.TryAdd(t.Id, n));
            Require(t.ChildCount >= 0 && t.Depth >= 0);
            n.Transform = t;
            if (t.IsRect) m.rect_transforms++; else m.transforms++;
        }

        var hierarchy = new List<PrefabObject>(Objects.Count);
        var children = new Dictionary<long, List<PrefabObject>>();
        int rootCount = 0;
        foreach (var n in Objects)
        {
            Require(n.Transform != null);
            long parent = n.Transform.ParentId;
            if (parent == 0)
            {
                Require(n.Transform.SiblingIndex == -1 && n.Transform.Depth == 0);
                hierarchy.Add(n);
                rootCount++;
            }
            else
            {
                Require(byTransform.TryGetValue(parent, out var parentObj) && n.Transform.SiblingIndex >= 0);
                n.Parent = parentObj;
                if (!children.TryGetValue(parent, out var list)) children.Add(parent, list = new());
                list.Add(n);
            }
        }
        Require(rootCount == ExpectedRoots);
        m.roots += rootCount;

        int bundleMaxDepth = 0;
        for (int i = 0; i < hierarchy.Count; i++)
        {
            var cur = hierarchy[i];
            int expectedDepth = cur.Parent == null ? 0 : cur.Parent.Transform.Depth + 1;
            Require(cur.Transform.Depth == expectedDepth);
            if (expectedDepth > bundleMaxDepth) bundleMaxDepth = expectedDepth;
            if (children.TryGetValue(cur.TransformId, out var list))
            {
                Require(list.Count == cur.Transform.ChildCount);
                hierarchy.AddRange(list);
            }
            else
            {
                Require(cur.Transform.ChildCount == 0);
            }
        }
        Require(hierarchy.Count == Objects.Count && bundleMaxDepth == ExpectedMaxDepth);
        if (bundleMaxDepth > m.max_depth) m.max_depth = bundleMaxDepth;

        var uiSeen = new Dictionary<long, byte>(UiNodes.Count);
        var animators = new Dictionary<long, PrefabUiNode>();
        foreach (var u in UiNodes)
        {
            Require(u.Id != 0 && !objects.TryGetValue(u.Id, out _) && !byTransform.TryGetValue(u.Id, out _));
            Require(uiSeen.TryAdd(u.Id, 0));
            Require(objects.TryGetValue(u.Owner, out var owner));
            u.Node = owner;
            owner.Ui.Add(u);
            switch (u.Kind)
            {
                case PrefabUiKind.Canvas:
                    m.canvases++;
                    break;
                case PrefabUiKind.CanvasGroup:
                    m.canvas_groups++;
                    break;
                case PrefabUiKind.Animator:
                    m.animators++;
                    animators.Add(u.Id, u);
                    break;
                default:
                    throw new InvalidDataException();
            }
        }

        foreach (var n in hierarchy)
        {
            var p = n.Parent;
            n.ActiveInHierarchy = n.ActiveSelf && (p?.ActiveInHierarchy ?? true);
            if (n.ActiveSelf) m.active_self_count++;
            if (n.ActiveInHierarchy) m.active_in_hierarchy_count++;
            else if (n.ActiveSelf) m.inactive_by_ancestor_count++;

            n.EffectiveAlpha = p?.EffectiveAlpha ?? 1.0;
            n.EffectiveInteractable = p?.EffectiveInteractable ?? true;
            n.EffectiveBlocksRaycasts = p?.EffectiveBlocksRaycasts ?? true;
            n.HasCanvas = p?.HasCanvas ?? false;
            n.SortingOrder = p?.SortingOrder ?? 0;

            foreach (var u in n.Ui)
            {
                if (u.Kind == PrefabUiKind.CanvasGroup)
                {
                    n.EffectiveAlpha *= u.Alpha;
                    n.EffectiveInteractable &= u.Interactable;
                    n.EffectiveBlocksRaycasts &= u.BlocksRaycasts;
                }
                else if (u.Kind == PrefabUiKind.Canvas)
                {
                    u.Root = !n.HasCanvas;
                    if (u.Root) m.root_canvases++; else m.nested_canvases++;
                    if (u.RenderMode == 0) m.canvas_render_mode_overlay++;
                    else if (u.RenderMode == 1) m.canvas_render_mode_camera++;
                    else if (u.RenderMode == 2) m.canvas_render_mode_world++;
                    if (u.Root) n.SortingOrder = u.Order;
                    n.HasCanvas = true;
                }
            }

            foreach (var u in n.Ui)
            {
                if (u.Kind != PrefabUiKind.CanvasGroup) continue;
                if (!double.IsFinite(n.EffectiveAlpha)) m.canvas_groups_non_finite_alpha++;
                if (n.EffectiveBlocksRaycasts) m.canvas_groups_blocking++;
                if (!n.EffectiveInteractable) m.canvas_groups_non_interactable++;
            }
        }

        var mbs = new Dictionary<long, PrefabMonoBehaviour>(MonoBehaviours.Count);
        foreach (var mb in MonoBehaviours)
        {
            Require(mb.Id != 0 && !objects.TryGetValue(mb.Id, out _) && !byTransform.TryGetValue(mb.Id, out _)
                    && !uiSeen.TryGetValue(mb.Id, out _) && mbs.TryAdd(mb.Id, mb));
            if (mb.GameObjectId != 0)
            {
                Require(objects.TryGetValue(mb.GameObjectId, out var owner));
                mb.Node = owner;
            }
        }

        foreach (var e in Events)
        {
            m.prefab_event_edges++;
            Require(e.SourceId != 0 && e.FileId >= 0 && (e.TargetId != 0 || e.FileId == 0));
            if (!mbs.TryGetValue(e.SourceId, out e.Sender) || e.Sender.Node == null)
            {
                m.missing_senders++;
                continue;
            }
            if (e.TargetId == 0)
            {
                e.TargetKind = PrefabTargetKind.Null;
                m.null_event_targets++;
                continue;
            }
            if (e.FileId != 0)
            {
                e.TargetKind = PrefabTargetKind.External;
                m.external_event_targets++;
                continue;
            }

            if (mbs.TryGetValue(e.TargetId, out var targetMb))
            {
                e.TargetKind = PrefabTargetKind.LocalMonoBehaviour;
                e.TargetMb = targetMb;
                e.TargetObject = targetMb.Node;
                m.bound_local_mb_targets++;
            }
            else if (animators.TryGetValue(e.TargetId, out var anim))
            {
                e.TargetKind = PrefabTargetKind.LocalAnimator;
                e.TargetObject = anim.Node;
                m.bound_local_animator_targets++;
            }
            else if (objects.TryGetValue(e.TargetId, out var go))
            {
                e.TargetKind = PrefabTargetKind.LocalGameObject;
                e.TargetObject = go;
                m.bound_local_game_object_targets++;
            }
            else
            {
                e.TargetKind = PrefabTargetKind.UnboundLocalOtherComponent;
                m.unbound_local_other_component_targets++;
                continue;
            }

            m.bound_local_targets++;
            bool senderEnabled = e.Sender.Enabled;
            bool targetEnabled = e.TargetMb == null || e.TargetMb.Enabled;
            if (!senderEnabled) m.sender_disabled_events++;
            if (!targetEnabled) m.target_disabled_events++;
            e.Reachable = senderEnabled && e.Sender.Node.Reachable
                          && (e.TargetObject?.Reachable ?? false) && targetEnabled;
            if (e.Reachable) m.reachable_bound_events++; else m.inactive_or_blocked_events++;
        }
    }
}

public static class PrefabUiEngine
{
    public static void Require(bool ok)
    {
        if (!ok) throw new InvalidDataException();
    }
}
'''


def compile_runtime(stage):
    stage = stage.resolve()
    (stage / SOURCES[0]).write_text(RUNTIME, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_bytes((TEMPLATES / (SOURCES[1] + '.in')).read_bytes())
    (stage / PROJECT).write_bytes((TEMPLATES / 'Recovery.csproj.in').read_bytes())
    for name in SOURCES:
        validate_text((stage / name).read_text('utf-8'))
    subprocess.run(
        ['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo', '-v:q',
         f'-p:RestoreSources={stage}', '-p:TreatWarningsAsErrors=true',
         '-p:UseAppHost=false', '-p:DebugType=None', '-p:Deterministic=true',
         f'-p:PathMap={stage}=.'],
        cwd=stage, check=True, env={**os.environ, **ENV},
    )
    for name in (DLL, CONFIG):
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_json(json.loads((stage / CONFIG).read_bytes()))
    validate_dll((stage / DLL).read_bytes())
    return stage / DLL


def run_runtime(dll, archive, inspect_bundle=None):
    command = ['dotnet', str(dll), str(archive)]
    if inspect_bundle is not None:
        command.extend(['--inspect', str(inspect_bundle)])
    proc = subprocess.run(command, capture_output=True, env={**os.environ, **ENV})
    if proc.returncode:
        raise ValueError('Compiled runtime rejected prefab UI archive')
    result = json.loads(proc.stdout)
    validate_json(result)
    report = result['report'] if inspect_bundle is not None else result
    check(
        report['roundtrip_bytes'] == archive.stat().st_size > 0
        and report['errors'] == []
        and report['parity_mismatches'] == 0,
        'round trip',
    )
    return result


def verify_report(report, databases):
    pg = databases['prefab_graph']
    uw = databases['ui_wiring']
    active_self = pg.execute('SELECT sum(is_active) FROM game_objects').fetchone()[0]
    zero_go = pg.execute('SELECT count(*) FROM prefab_bundles WHERE game_objects=0').fetchone()[0]
    null_targets, external_targets = uw.execute(
        "SELECT sum(target_id=0), sum(target_id<>0 AND file_id<>0) "
        "FROM persistent_edges WHERE source_domain='prefab'"
    ).fetchone()
    expected = dict(
        bundles=EXPECTED_BUNDLES,
        script_bearing_bundles=EXPECTED_TARGET_BUNDLES,
        zero_go_bundles=zero_go,
        event_bearing_bundles=EXPECTED_EVENT_BUNDLES,
        game_objects=EXPECTED_GAME_OBJECTS,
        transforms=EXPECTED_TRANSFORMS,
        rect_transforms=EXPECTED_RECT_TRANSFORMS,
        roots=EXPECTED_ROOTS,
        max_depth=EXPECTED_MAX_DEPTH,
        target_monobehaviours=EXPECTED_TARGET_MBS,
        ui_nodes_total=sum(EXPECTED_UI_NODES.values()),
        canvases=EXPECTED_UI_NODES['Canvas'],
        canvas_groups=EXPECTED_UI_NODES['CanvasGroup'],
        cameras=EXPECTED_UI_NODES['Camera'],
        animators=EXPECTED_UI_NODES['Animator'],
        active_self_count=active_self,
        canvas_groups_non_finite_alpha=0,
        prefab_event_edges=EXPECTED_PREFAB_EDGES,
        missing_senders=0,
        null_event_targets=null_targets,
        external_event_targets=external_targets,
        parity_mismatches=0,
    )
    for field, value in expected.items():
        check(type(report[field]) is int and report[field] == value, field)
    check(
        report['active_self_count'] == report['active_in_hierarchy_count'] + report['inactive_by_ancestor_count'],
        'active propagation',
    )
    check(
        report['canvases'] == report['root_canvases'] + report['nested_canvases'],
        'canvas nesting',
    )
    check(
        report['bound_local_targets']
        == report['bound_local_mb_targets'] + report['bound_local_animator_targets']
        + report['bound_local_game_object_targets'],
        'bound local breakdown',
    )
    check(
        report['prefab_event_edges']
        == report['null_event_targets'] + report['external_event_targets']
        + report['bound_local_targets'] + report['unbound_local_other_component_targets'],
        'event classification',
    )
    check(
        report['bound_local_targets']
        == report['reachable_bound_events'] + report['inactive_or_blocked_events'],
        'event reachability',
    )


def publish(stage, recovery, summary):
    check(not (stage / ARCHIVE).exists(), 'archive cleanup')
    validate_json(summary)
    target = recovery / 'prefab_ui_runtime'
    payload = (json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
    pairs = [(stage / name, target / name) for name in ARTIFACTS]
    pairs.append((stage / SUMMARY, recovery / SUMMARY))
    for path, _ in pairs:
        if path.name in (SUMMARY, 'verified.json'):
            path.write_bytes(payload)
        if path.suffix == '.json':
            validate_json(json.loads(path.read_bytes()))
        if path.suffix == '.cs':
            validate_text(path.read_text('utf-8'))
    validate_dll((stage / DLL).read_bytes())
    check(digest(stage / DLL) == summary['dll_sha256'], 'binary')
    target.mkdir(exist_ok=True)
    publish_atomic_set(pairs)


def build(out=OUT, catalog=CATALOG_PATH, metadata=METADATA):
    recovery = out / 'recovery'
    with ExitStack() as stack:
        with snapshot(out, catalog, metadata) as (pins, databases):
            stage = Path(stack.enter_context(TemporaryDirectory(dir=recovery))).resolve()
            dll = compile_runtime(stage)
            archive = stage / ARCHIVE
            with archive.open('wb') as stream:
                redactions = ArchiveWriter(stream).write(databases)
            result = run_runtime(dll, archive)
            archive.unlink()
            verify_report(result, databases)
            summary = dict(**pins, **result, **redactions, dll_sha256=digest(dll))
        publish(stage, recovery, summary)
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
