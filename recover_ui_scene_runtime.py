"""Project the pinned scene, binary base and event inventories into a transient UI model."""
from collections import Counter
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
MANIFESTS = {
    'scene_graph': ('scenes_sha256', 'fa2484403bac9cad5ed0ee836ab5be2aacb72ee9466598856812c7638c38987d'),
    'base_graph': ('base_manifest_sha256', '06379884c45dde001f5ac7cf6280c37f33761abf88a6bc5f311239b6a4c7ad4e'),
}
INVENTORY = {
    'scene_graph': (70, 102749, 950, 101799, 352539, 2344, 249, 68, 2437),
    'base_graph': (73, 18278, 400, 17878, 60837, 463, 84, 9, 392),
}
EDGE_COUNTS = {'scene': 23912, 'base': 3958, 'prefab': 59444}
UI_TYPES = ('Canvas', 'CanvasGroup', 'Camera', 'Animator')
DATABASES = (*MANIFESTS, 'ui_wiring')
TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
ARCHIVE = 'ui_scene_runtime.bin'
SUMMARY = 'ui_scene_runtime_summary.json'
SOURCES = ('UiSceneRuntime.cs', 'CheckUiSceneRuntime.cs')
PROJECT = 'UiSceneRuntime.csproj'
DLL = 'UiSceneRuntime.dll'
CONFIG = 'UiSceneRuntime.runtimeconfig.json'
ARTIFACTS = (*SOURCES, PROJECT, DLL, CONFIG, 'verified.json')
ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}
PATH_PATTERN = re.compile(
    r'file:|[a-z]:[/\\]|\\\\|//|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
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
        raise ValueError('Disallowed UI text')


def validate_json(value, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for name, child in value.items():
            if name not in ('dll_sha256', 'scenes_sha256', 'base_manifest_sha256', 'prefabs_manifest_sha256'):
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
                raise ValueError('Local user in UI binary')


def digest(path):
    h = sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def check(ok, label):
    if not ok:
        raise ValueError('UI runtime mismatch in ' + label)


def verify_inventory(db, name, summary):
    if name == 'ui_wiring':
        actual = dict(db.execute('SELECT source_domain, count(*) FROM persistent_edges GROUP BY 1'))
        counts = dict(db.execute('SELECT source_domain, persistent_event_calls - excluded_event_rows '
                                 'FROM wiring_sources'))
        check(actual == counts == EDGE_COUNTS and summary['persistent_edges_stored'] == sum(actual.values())
              and summary['persistent_event_calls'] - summary['persistent_edges_filtered'] == sum(actual.values()),
              'event inventory')
        return
    scene = name == 'scene_graph'
    total = db.execute('SELECT count(*) FROM ' + ('scenes' if scene else 'base_files WHERE is_binary=1')).fetchone()[0]
    ui = dict(db.execute('SELECT type_name, count(*) FROM ui_nodes GROUP BY 1'))
    actual = (total, db.execute('SELECT count(*) FROM game_objects').fetchone()[0],
              *db.execute('SELECT sum(is_rect=0), sum(is_rect=1) FROM transforms').fetchone(),
              db.execute('SELECT count(*) FROM components').fetchone()[0], *(ui[t] for t in UI_TYPES))
    stated = (summary['scenes' if scene else 'binary_files'], summary['game_objects'],
              summary['transforms'], summary['rect_transforms'], summary['components'],
              *(summary['ui_nodes'][t] for t in UI_TYPES))
    check(actual == stated == INVENTORY[name] and set(ui) == set(UI_TYPES)
          and sum(ui.values()) == summary['ui_nodes']['total'], name + ' inventory')


@contextmanager
def snapshot(out=OUT, catalog=CATALOG_PATH, metadata=METADATA):
    """Hold the validated read transactions across archive construction and execution."""
    recovery = out / 'recovery'
    paths = [out / 'code.json', catalog, metadata]
    for name in DATABASES:
        paths.extend([recovery / (name + '.sqlite3'), recovery / (name + '_summary.json')])
    extra_dbs = (
        ('prefab_graph', 'prefab_graph.sqlite3', 'prefab_graph_summary.json',
         dict(catalog=CATALOG_464, metadata=METADATA_464, version=VERSION,
              prefabs_manifest_sha256=PREFABS_MANIFEST_464)),
        ('prefabs', 'prefabs.sqlite3', 'prefab_summary.json',
         dict(catalog=CATALOG_464, metadata=METADATA_464)),
    )
    for _, db_name, sum_name, _ in extra_dbs:
        paths.extend([recovery / db_name, recovery / sum_name])
    before = {path: digest(path) for path in paths}
    code = json.loads(paths[0].read_bytes())
    check(code['version'] == VERSION and code['dmm_catalog'] == before[catalog] == CATALOG_464
          and code['dmm_metadata_sha256'] == before[metadata] == METADATA_464, 'code pins')
    pins = dict(catalog=before[catalog], metadata=before[metadata], version=VERSION,
                prefabs_manifest_sha256=PREFABS_MANIFEST_464)
    databases = {}
    with ExitStack() as stack:
        for name in DATABASES:
            source = dict(catalog=pins['catalog'], metadata=pins['metadata'], version=VERSION)
            if name in MANIFESTS:
                field, value = MANIFESTS[name]
                pins[field] = source[field] = value
            summary = json.loads((recovery / (name + '_summary.json')).read_bytes())
            check(all(summary.get(k) == v for k, v in source.items())
                  and summary['errors'] == (0 if name == 'scene_graph' else []), name + ' summary')
            db = stack.enter_context(closing(recover_media_and_ui.readonly(recovery / (name + '.sqlite3'))))
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            check(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
                  and db.execute('SELECT ' + ','.join(source) + ' FROM source').fetchall()
                  == [tuple(source.values())], name + ' integrity or source')
            verify_inventory(db, name, summary)
            databases[name] = db
        for name, db_name, sum_name, source in extra_dbs:
            summary = json.loads((recovery / sum_name).read_bytes())
            check(all(summary.get(k) == v for k, v in source.items())
                  and summary['errors'] == [], name + ' summary')
            db = stack.enter_context(closing(recover_media_and_ui.readonly(recovery / db_name)))
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            check(db.execute('PRAGMA quick_check').fetchall() == [('ok',)]
                  and db.execute('SELECT ' + ','.join(source) + ' FROM source').fetchall()
                  == [tuple(source.values())], name + ' integrity or source')
            databases[name] = db
        yield pins, databases
        check(all(digest(path) == value for path, value in before.items()), 'input drift')


class Archive:
    """Counted little-endian rows. Resolve container identities before filtering display text."""
    def __init__(self, stream, usernames=None):
        self.stream = stream
        self.users = local_usernames() if usernames is None else usernames
        self.cache = {}
        self.redactions = Counter()

    def pack(self, fmt, *values):
        self.stream.write(struct.pack('<' + fmt, *values))

    def text(self, field, value):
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
        self.pack('i', len(data))
        self.stream.write(data)

    def container(self, db, domain, idx, label):
        column = 'scene' if domain == 0 else 'file_idx'
        self.pack('Bi', domain, idx)
        self.text('container', label)

        def rows(table, fields):
            sql = f' FROM {table} WHERE {column}=?'
            self.pack('i', db.execute('SELECT count(*)' + sql, (idx,)).fetchone()[0])
            return db.execute('SELECT ' + fields + sql + ' ORDER BY path_id', (idx,))

        for pid, tid, active, count, name in rows(
                'game_objects', 'path_id,transform_id,is_active,component_count,name'):
            self.pack('qqBi', pid, tid, active, count)
            self.text('object_name', name)
        for pid, owner, parent, rect, x, y, sx, sy, *layout in rows(
                'transforms', 'path_id,game_object_id,parent_id,is_rect,pos_x,pos_y,scale_x,scale_y,'
                              'anchor_min_x,anchor_min_y,anchor_max_x,anchor_max_y,anchored_x,anchored_y,'
                              'size_x,size_y,pivot_x,pivot_y'):
            self.pack('qqqB4d', pid, owner, parent, rect, x, y, sx, sy)
            if rect:
                self.pack('10d', *layout)
        for pid, owner, kind, cls in rows('components', 'path_id,game_object_id,type_name,mb_class'):
            self.pack('qq', pid, owner or 0)
            self.text('component_type', kind)
            self.text('component_class', cls)
        for pid, owner, kind, mode, order, override, alpha, interact, blocks, depth, clear, file, path in rows(
                'ui_nodes', 'path_id,game_object_id,type_name,render_mode,sorting_order,override_sorting,'
                            'alpha,interactable,blocks_raycasts,camera_depth,clear_flags,'
                            'controller_file_id,controller_path_id'):
            self.pack('qqB', pid, owner, UI_TYPES.index(kind))
            if kind == 'Canvas':
                self.pack('iiB', mode, order, override)
            elif kind == 'CanvasGroup':
                self.pack('dBB', alpha, interact, blocks)
            elif kind == 'Camera':
                self.pack('di', depth, clear)
            else:
                self.pack('iq', file, path)

    def write(self, databases):
        self.stream.write(b'UIS1')
        containers = [
            databases['scene_graph'].execute('SELECT scene,path FROM scenes ORDER BY scene').fetchall(),
            databases['base_graph'].execute('SELECT file_idx,file FROM base_files WHERE is_binary=1 '
                                            'ORDER BY file_idx').fetchall(),
        ]
        self.pack('i', sum(map(len, containers)))
        indices = [{}, {}, {}]
        for domain, entries in enumerate(containers):
            for idx, label in entries:
                indices[domain][str(idx) if domain == 0 else label] = idx
                self.container(databases[DATABASES[domain]], domain, idx, label)
        wiring = databases['ui_wiring']
        indices[2] = dict(databases['prefab_graph'].execute('SELECT bundle, bundle_idx FROM prefab_bundles'))
        prefab_sources = set(databases['prefabs'].execute('SELECT bundle, id FROM components'))
        self.pack('i', wiring.execute('SELECT count(*) FROM persistent_edges').fetchone()[0])
        for origin, label, src, cls, field, file, target, receiver, method, status in wiring.execute(
                'SELECT source_domain,container,source_id,source_class,event_field,file_id,target_id,'
                'target_class,method,resolution_status FROM persistent_edges ORDER BY rowid'):
            domain = ('scene', 'base', 'prefab').index(origin)
            if domain == 2:
                check(label in indices[2], 'prefab container')
                check((label, src) in prefab_sources, 'prefab source')
                check(file >= 0 and (target != 0 or file == 0), 'prefab target')
            self.pack('Biqiq', domain, indices[domain][label], src, file, target)
            self.text('event_container', label)
            self.text('source_class', cls)
            self.text('event_field', field)
            self.text('target_class', receiver)
            self.text('method', method)
            self.text('resolution_status', status)
        return dict(redacted_strings=sum(self.redactions.values()), redacted_by_field=dict(self.redactions))


RUNTIME = r'''using static Recovered.Ui.Runtime;

namespace Recovered.Ui;

public sealed class ObjectNode
{
    public long Id, TransformId;
    public bool ActiveSelf;
    public int ComponentCount;
    public string Name;
    public Placement Transform;
    public ObjectNode Parent;
    public readonly List<Part> Parts = new();
    public readonly List<UiNode> Ui = new();
    public bool ActiveInHierarchy, EffectiveInteractable, EffectiveBlocksRaycasts, HasCanvas;
    public double EffectiveAlpha;
    public int SortingOrder;
    public Frame Bounds;
    public bool Reachable => ActiveInHierarchy && EffectiveInteractable && EffectiveBlocksRaycasts;
}

public sealed class Placement
{
    public long Id, Owner, ParentId;
    public bool IsRect;
    public double X, Y, ScaleX, ScaleY;
    public double MinX, MinY, MaxX, MaxY, AnchoredX, AnchoredY, SizeX, SizeY, PivotX, PivotY;
}

public sealed class Part
{
    public long Id, Owner;
    public string Kind, Class;
    public ObjectNode Node;
}

public enum UiKind : byte { Canvas, CanvasGroup, Camera, Animator }

public sealed class UiNode
{
    public long Id, Owner, Controller;
    public UiKind Kind;
    public int RenderMode, Order, ClearFlags, ControllerFile;
    public bool OverrideSorting, Interactable, BlocksRaycasts, Root;
    public double Alpha, Depth;
    public ObjectNode Node;
}

public sealed class EventCall
{
    public byte Domain;
    public int Index, File;
    public long Source, Target;
    public string Container, SourceClass, Field, TargetClass, Method, Status;
    public Part Sender, Receiver;
    public ObjectNode TargetObject;
    public bool Reachable;
}

public readonly struct Axis
{
    public readonly double Origin, Length, Scale;
    public double End => Origin + Length * Scale;
    public double Low => Math.Min(Origin, End);
    public double High => Math.Max(Origin, End);
    public bool Finite => double.IsFinite(Origin) && double.IsFinite(Length)
                          && double.IsFinite(Scale) && double.IsFinite(End);

    public Axis(double origin, double length, double scale)
    {
        Origin = origin;
        Length = length;
        Scale = scale;
    }

    public Axis Child(double min, double max, double offset, double delta, double pivot, double scale)
    {
        double span = Length * (max - min);
        double size = span + delta;
        double position = Length * min + pivot * span + offset;
        return new Axis(Origin + Scale * (position - pivot * size * scale), size, Scale * scale);
    }

    public Axis Move(double pos, double scale) => new(Origin + pos * Scale, Length, Scale * scale);
}

public readonly struct Frame
{
    public readonly Axis X, Y;
    public Frame(Axis x, Axis y) { X = x; Y = y; }
    public static Frame Viewport => new(new Axis(0, 1600, 1), new Axis(0, 900, 1));

    public Frame Child(Placement t)
    {
        if (!t.IsRect) return new Frame(X.Move(t.X, t.ScaleX), Y.Move(t.Y, t.ScaleY));
        return new Frame(
            X.Child(t.MinX, t.MaxX, t.AnchoredX, t.SizeX, t.PivotX, t.ScaleX),
            Y.Child(t.MinY, t.MaxY, t.AnchoredY, t.SizeY, t.PivotY, t.ScaleY));
    }
}

public sealed class Metrics
{
    public int containers, scenes, base_binary_files, game_objects, transforms, rect_transforms, components;
    public int ui_nodes_total, canvases, canvas_groups, cameras, animators;
    public int root_canvases, nested_canvases, override_sorting_canvases, nested_override_sorting_canvases;
    public int active_self_count, active_in_hierarchy_count, inactive_by_ancestor_count;
    public int layout_rects_solved, layout_positive_area_rects, layout_zero_or_neg_area_rects, layout_non_finite;
    public int canvas_groups_non_finite_alpha, canvas_groups_blocking, canvas_groups_non_interactable;
    public int stored_event_edges_total, evaluated_event_edges, scene_event_edges, prefab_event_edges, base_event_edges;
    public int bound_local_targets, null_event_targets, external_event_targets, missing_local_targets;
    public int reachable_bound_events, inactive_or_blocked_events, parity_mismatches;
    public int roundtrip_bytes;
    public string[] errors = Array.Empty<string>();

    void Compare(int actual, int expected)
    {
        if (actual != expected) parity_mismatches++;
    }

    internal void Check(Runtime model)
    {
        Compare(containers, model.Containers.Count);
        Compare(containers, scenes + base_binary_files);
        Compare(game_objects, transforms + rect_transforms);
        Compare(active_self_count, active_in_hierarchy_count + inactive_by_ancestor_count);
        Compare(layout_rects_solved, rect_transforms);
        Compare(layout_rects_solved, layout_positive_area_rects + layout_zero_or_neg_area_rects);
        Compare(ui_nodes_total, canvases + canvas_groups + cameras + animators);
        Compare(canvases, root_canvases + nested_canvases);
        Compare(stored_event_edges_total, evaluated_event_edges + prefab_event_edges);
        Compare(evaluated_event_edges, scene_event_edges + base_event_edges);
        Compare(scene_event_edges, model.Events.Count(e => e.Domain == 0));
        Compare(base_event_edges, model.Events.Count(e => e.Domain == 1));
        Compare(prefab_event_edges, model.Events.Count(e => e.Domain == 2));
        Compare(evaluated_event_edges, model.Events.Count(e => e.Sender != null));
        Compare(evaluated_event_edges, bound_local_targets + null_event_targets
                + external_event_targets + missing_local_targets);
        Compare(bound_local_targets, model.Events.Count(e => e.Receiver != null || e.TargetObject != null));
        Compare(bound_local_targets, reachable_bound_events + inactive_or_blocked_events);
        Compare(reachable_bound_events, model.Events.Count(e => e.Reachable));
        Require(parity_mismatches == 0 && layout_non_finite == 0 && canvas_groups_non_finite_alpha == 0);
    }
}

public sealed class Container
{
    public byte Domain;
    public int Index;
    public string Label;
    public readonly List<ObjectNode> Objects = new();
    public readonly List<Placement> Transforms = new();
    public readonly List<Part> Components = new();
    public readonly List<UiNode> Ui = new();
    public readonly List<UiNode> Cameras = new(), Canvases = new(), Animators = new();
    readonly Dictionary<long, ObjectNode> objects = new();
    readonly Dictionary<long, Part> parts = new();
    readonly List<ObjectNode> hierarchy = new();

    internal void Instantiate(Metrics m)
    {
        m.containers++;
        if (Domain == 0) m.scenes++; else m.base_binary_files++;
        m.game_objects += Objects.Count;
        m.components += Components.Count;
        m.ui_nodes_total += Ui.Count;
        foreach (var n in Objects)
            Require(n.Id != 0 && objects.TryAdd(n.Id, n));
        foreach (var part in Components)
        {
            Require(part.Id != 0 && !objects.TryGetValue(part.Id, out _) && parts.TryAdd(part.Id, part));
            if (part.Owner == 0) continue;
            part.Node = objects[part.Owner];
            part.Node.Parts.Add(part);
        }
        var byTransform = new Dictionary<long, ObjectNode>();
        foreach (var t in Transforms)
        {
            var n = objects[t.Owner];
            var part = parts[t.Id];
            Require(n.TransformId == t.Id && part.Node == n && byTransform.TryAdd(t.Id, n));
            Require(part.Kind == "" || part.Kind == (t.IsRect ? "RectTransform" : "Transform"));
            n.Transform = t;
            if (t.IsRect) m.rect_transforms++; else m.transforms++;
        }
        var seen = new Dictionary<long, byte>();
        foreach (var u in Ui)
        {
            var part = parts[u.Id];
            u.Node = objects[u.Owner];
            Require(seen.TryAdd(u.Id, 0) && u.Node == part.Node && u.Id != u.Node.TransformId);
            Require(part.Kind == "" || part.Kind == u.Kind.ToString());
            u.Node.Ui.Add(u);
            switch (u.Kind)
            {
                case UiKind.Canvas: Canvases.Add(u); m.canvases++; break;
                case UiKind.CanvasGroup: m.canvas_groups++; break;
                case UiKind.Camera: Cameras.Add(u); m.cameras++; break;
                case UiKind.Animator: Animators.Add(u); m.animators++; break;
                default: throw new InvalidDataException();
            }
        }
        var children = new Dictionary<long, List<ObjectNode>>();
        foreach (var n in Objects)
        {
            Require(n.Transform != null && n.Parts.Count == n.ComponentCount);
            long parent = n.Transform.ParentId;
            if (parent == 0) hierarchy.Add(n);
            else
            {
                n.Parent = byTransform[parent];
                if (!children.TryGetValue(parent, out var list)) children.Add(parent, list = new());
                list.Add(n);
            }
        }
        for (int i = 0; i < hierarchy.Count; i++)
            if (children.TryGetValue(hierarchy[i].TransformId, out var list)) hierarchy.AddRange(list);
        Require(hierarchy.Count == Objects.Count);
    }

    internal void Propagate(Metrics m)
    {
        foreach (var n in hierarchy)
        {
            n.ActiveInHierarchy = n.ActiveSelf && (n.Parent?.ActiveInHierarchy ?? true);
            if (n.ActiveSelf) m.active_self_count++;
            if (n.ActiveInHierarchy) m.active_in_hierarchy_count++;
            else if (n.ActiveSelf) m.inactive_by_ancestor_count++;
        }
    }

    internal void Solve(Metrics m)
    {
        foreach (var n in hierarchy)
        {
            var t = n.Transform;
            var parent = n.Parent?.Bounds ?? Frame.Viewport;
            bool screenPlaceholder = t.IsRect && t.ScaleX == 0 && t.ScaleY == 0
                && t.SizeX == 0 && t.SizeY == 0 && t.MinX == t.MaxX && t.MinY == t.MaxY
                && n.Ui.Any(u => u.Kind == UiKind.Canvas && u.RenderMode is 0 or 1)
                && (n.Parent == null || !n.Parent.Transform.IsRect);
            var b = n.Bounds = screenPlaceholder ? Frame.Viewport : parent.Child(t);
            if (!b.X.Finite || !b.Y.Finite) m.layout_non_finite++;
            if (!t.IsRect) continue;
            m.layout_rects_solved++;
            if (b.X.Length > 0 && b.Y.Length > 0 && b.X.High > b.X.Low && b.Y.High > b.Y.Low)
                m.layout_positive_area_rects++;
            else m.layout_zero_or_neg_area_rects++;
        }
    }

    internal void ApplyUi(Metrics m)
    {
        foreach (var n in hierarchy)
        {
            var p = n.Parent;
            n.EffectiveAlpha = p?.EffectiveAlpha ?? 1;
            n.EffectiveInteractable = p?.EffectiveInteractable ?? true;
            n.EffectiveBlocksRaycasts = p?.EffectiveBlocksRaycasts ?? true;
            n.HasCanvas = p?.HasCanvas ?? false;
            n.SortingOrder = p?.SortingOrder ?? 0;
            foreach (var u in n.Ui)
            {
                if (u.Kind == UiKind.CanvasGroup)
                {
                    n.EffectiveAlpha *= u.Alpha;
                    n.EffectiveInteractable &= u.Interactable;
                    n.EffectiveBlocksRaycasts &= u.BlocksRaycasts;
                }
                if (u.Kind == UiKind.Canvas)
                {
                    u.Root = !n.HasCanvas;
                    if (u.Root) m.root_canvases++; else m.nested_canvases++;
                    if (u.OverrideSorting) m.override_sorting_canvases++;
                    if (!u.Root && u.OverrideSorting) m.nested_override_sorting_canvases++;
                    if (u.Root || u.OverrideSorting) n.SortingOrder = u.Order;
                    n.HasCanvas = true;
                }
            }
            foreach (var u in n.Ui)
            {
                if (u.Kind != UiKind.CanvasGroup) continue;
                if (!double.IsFinite(n.EffectiveAlpha)) m.canvas_groups_non_finite_alpha++;
                if (n.EffectiveBlocksRaycasts) m.canvas_groups_blocking++;
                if (!n.EffectiveInteractable) m.canvas_groups_non_interactable++;
            }
        }
        Cameras.Sort((a, b) => a.Depth == b.Depth ? a.Id.CompareTo(b.Id) : a.Depth.CompareTo(b.Depth));
        Canvases.Sort((a, b) => a.Node.SortingOrder == b.Node.SortingOrder
            ? a.Id.CompareTo(b.Id) : a.Node.SortingOrder.CompareTo(b.Node.SortingOrder));
    }

    internal void Bind(EventCall e, Metrics m)
    {
        e.Sender = parts[e.Source];
        Require(e.Sender.Node != null);
        if (e.Target == 0) { m.null_event_targets++; return; }
        if (e.File != 0) { m.external_event_targets++; return; }
        if (parts.TryGetValue(e.Target, out e.Receiver)) e.TargetObject = e.Receiver.Node;
        else if (!objects.TryGetValue(e.Target, out e.TargetObject)) { m.missing_local_targets++; return; }
        m.bound_local_targets++;
        e.Reachable = e.Sender.Node.Reachable && (e.TargetObject?.Reachable ?? false);
        if (e.Reachable) m.reachable_bound_events++; else m.inactive_or_blocked_events++;
    }
}

public sealed class Runtime
{
    public readonly List<Container> Containers = new();
    public readonly List<EventCall> Events = new();

    public static void Require(bool ok)
    {
        if (!ok) throw new InvalidDataException();
    }

    public Metrics Run()
    {
        var m = new Metrics { stored_event_edges_total = Events.Count };
        var lookup = new Dictionary<(byte, int), Container>();
        foreach (var c in Containers)
        {
            Require(c.Domain < 2 && c.Index >= 0 && lookup.TryAdd((c.Domain, c.Index), c));
            c.Instantiate(m);
            c.Propagate(m);
            c.Solve(m);
            c.ApplyUi(m);
        }
        foreach (var e in Events)
        {
            Require(e.Domain <= 2 && e.Index >= 0 && e.Source != 0 && e.File >= 0 && (e.Target != 0 || e.File == 0));
            if (e.Domain == 2) { m.prefab_event_edges++; continue; }
            m.evaluated_event_edges++;
            if (e.Domain == 0) m.scene_event_edges++; else m.base_event_edges++;
            lookup[(e.Domain, e.Index)].Bind(e, m);
        }
        m.Check(this);
        return m;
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
    subprocess.run(['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo', '-v:q',
                    f'-p:RestoreSources={stage}', '-p:TreatWarningsAsErrors=true',
                    '-p:UseAppHost=false', '-p:DebugType=None', '-p:Deterministic=true',
                    f'-p:PathMap={stage}=.'], cwd=stage, check=True, env={**os.environ, **ENV})
    for name in (DLL, CONFIG):
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_json(json.loads((stage / CONFIG).read_bytes()))
    validate_dll((stage / DLL).read_bytes())
    return stage / DLL


def run_runtime(dll, archive, inspect=False):
    command = ['dotnet', str(dll), str(archive)]
    if inspect:
        command.append('--inspect')
    proc = subprocess.run(command, capture_output=True, env={**os.environ, **ENV})
    if proc.returncode:
        raise ValueError('Compiled runtime rejected UI archive')
    result = json.loads(proc.stdout)
    validate_json(result)
    report = result['report'] if inspect else result
    check(report['roundtrip_bytes'] == archive.stat().st_size > 0
          and report['errors'] == [] and report['parity_mismatches'] == 0, 'round trip')
    return result


def verify_report(report, databases):
    names = ('containers', 'game_objects', 'transforms', 'rect_transforms', 'components',
             'canvases', 'canvas_groups', 'cameras', 'animators')
    expected = dict(zip(names, map(sum, zip(*INVENTORY.values()))))
    expected.update(scenes=INVENTORY['scene_graph'][0], base_binary_files=INVENTORY['base_graph'][0],
                    ui_nodes_total=sum(expected[k] for k in names[5:]),
                    layout_rects_solved=expected['rect_transforms'], layout_non_finite=0,
                    canvas_groups_non_finite_alpha=0, stored_event_edges_total=sum(EDGE_COUNTS.values()),
                    evaluated_event_edges=EDGE_COUNTS['scene'] + EDGE_COUNTS['base'],
                    parity_mismatches=0)
    expected.update({domain + '_event_edges': count for domain, count in EDGE_COUNTS.items()})
    expected['active_self_count'] = sum(databases[name].execute(
        'SELECT sum(is_active) FROM game_objects').fetchone()[0] for name in MANIFESTS)
    expected['override_sorting_canvases'] = sum(databases[name].execute(
        'SELECT sum(override_sorting) FROM ui_nodes').fetchone()[0] for name in MANIFESTS)
    null, external = databases['ui_wiring'].execute(
        "SELECT sum(target_id=0),sum(target_id<>0 AND file_id<>0) FROM persistent_edges "
        "WHERE source_domain IN ('scene','base')").fetchone()
    expected.update(null_event_targets=null, external_event_targets=external)
    for field, value in expected.items():
        check(type(report[field]) is int and report[field] == value, field)
    check(report['active_self_count'] == report['active_in_hierarchy_count']
          + report['inactive_by_ancestor_count'], 'active propagation')
    check(report['layout_positive_area_rects'] + report['layout_zero_or_neg_area_rects']
          == expected['rect_transforms'], 'layout')
    check(report['stored_event_edges_total'] == report['evaluated_event_edges'] + report['prefab_event_edges']
          and report['bound_local_targets'] + report['missing_local_targets'] + null + external
          == EDGE_COUNTS['scene'] + EDGE_COUNTS['base'] and report['bound_local_targets']
          == report['reachable_bound_events'] + report['inactive_or_blocked_events'], 'event binding')


def publish(stage, recovery, summary):
    check(not (stage / ARCHIVE).exists(), 'archive cleanup')
    validate_json(summary)
    target = recovery / 'ui_scene_runtime'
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
                redactions = Archive(stream).write(databases)
            result = run_runtime(dll, archive)
            archive.unlink()
            verify_report(result, databases)
            summary = dict(**pins, **result, **redactions, dll_sha256=digest(dll))
        publish(stage, recovery, summary)
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
