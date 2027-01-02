"""Pass 15 Track 1: Exact missing-layout recovery for scenes and base player files.

Strictly read-only against local DMM 4.6.4 player files and pinned recovery
artifacts. Never guesses or accepts partial byte reads, never decodes
EXCLUDED/SENSITIVE/EXTRA classes, and validates every text cell and JSON value
before atomic deterministic publish.
"""
from collections import Counter, defaultdict
from contextlib import closing
import csv
from functools import lru_cache
import gc
import getpass
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
from tempfile import TemporaryDirectory
import uuid

import UnityPy

from metadata_extract import DEFAULT_DATA, EXCLUDED, Metadata, SENSITIVE
import ui_trace

publish_atomic_set = ui_trace._definitions(
    'recover_media_and_ui', 'publish_atomic_set', Path=Path, uuid=uuid,
).publish_atomic_set

ROOT = Path(__file__).resolve().parent
DEFAULT_DMM = ROOT / '.local/dmm'
DEFAULT_RECOVERY = DEFAULT_DMM / 'recovery'
VERSION = '4.6.4'
METADATA_SHA256 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'

DB_NAME = 'missing_layouts.sqlite3'
SUMMARY_NAME = 'missing_layouts_summary.json'

EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)
PATH_PATTERN = re.compile(
    r'file:|[a-z]:[/\\]|\\\\|//|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)',
    re.I,
)
EXEMPT_JSON_KEYS = frozenset((
    'metadata_sha256',
    'scenes_db_sha256',
    'base_assets_db_sha256',
    'missing_layouts_sha256',
    'sha256',
))
EXEMPT_SCHEMA_KEYS = frozenset((
    # Official UnityEngine.EventSystems.StandaloneInputModule field name;
    # substring "dPoint" false-positives on SENSITIVE "dpoint" rule.
    'm_SendPointerHoverToParent',
))
HEX64_RE = re.compile(r'^[0-9a-f]{64}$')

STOCK_UI_CANVAS_SCALER = 'UnityEngine.UI.CanvasScaler'
STOCK_UI_EVENT_SYSTEM = 'UnityEngine.EventSystems.EventSystem'
STOCK_UI_STANDALONE_INPUT = 'UnityEngine.EventSystems.StandaloneInputModule'
STOCK_UI_BUTTON = 'UnityEngine.UI.Button'

MAX_ARRAY_COUNT = 1_000_000
MAX_STRING_BYTES = 1_000_000
MAX_NESTED_DEPTH = 4

SCHEMA = """
CREATE TABLE decoded_components(
    domain TEXT NOT NULL,
    container TEXT NOT NULL,
    id INTEGER NOT NULL,
    game_object INTEGER NOT NULL,
    enabled INTEGER NOT NULL,
    assembly TEXT NOT NULL,
    class TEXT NOT NULL,
    size INTEGER NOT NULL,
    original_status TEXT NOT NULL,
    recovery_method TEXT NOT NULL,
    fields_json TEXT NOT NULL,
    redacted_strings INTEGER NOT NULL,
    PRIMARY KEY(domain, container, id)
);
CREATE TABLE unresolved_components(
    domain TEXT NOT NULL,
    container TEXT NOT NULL,
    id INTEGER NOT NULL,
    assembly TEXT NOT NULL,
    class TEXT NOT NULL,
    size INTEGER NOT NULL,
    original_status TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY(domain, container, id)
);
CREATE TABLE class_outcomes(
    assembly TEXT NOT NULL,
    class TEXT NOT NULL,
    original_status TEXT NOT NULL,
    outcome TEXT NOT NULL,
    instance_count INTEGER NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY(assembly, class, original_status, outcome)
);
CREATE TABLE provenance(
    metadata_sha256 TEXT NOT NULL,
    scenes_rows INTEGER NOT NULL,
    base_rows INTEGER NOT NULL,
    decoded_rows INTEGER NOT NULL,
    unresolved_rows INTEGER NOT NULL,
    summary_json TEXT NOT NULL
);
CREATE INDEX decoded_by_method ON decoded_components(recovery_method);
CREATE INDEX unresolved_by_reason ON unresolved_components(reason);
"""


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


def is_disallowed_text(value, usernames=None):
    if not isinstance(value, str):
        return False
    if usernames is None:
        usernames = local_usernames()
    return bool(
        PATH_PATTERN.search(value)
        or EXCLUDED.search(value)
        or SENSITIVE.search(value)
        or EXTRA.search(value)
        or any(n and username_pattern(n).search(value) for n in usernames)
    )


def validate_text(value, usernames=None):
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if is_disallowed_text(value, usernames):
        raise ValueError(f'Disallowed text detected (len={len(value)})')


def validate_json(value, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for k, v in value.items():
            if k in EXEMPT_JSON_KEYS and isinstance(v, str) and HEX64_RE.fullmatch(v):
                continue
            if k not in EXEMPT_SCHEMA_KEYS:
                validate_text(k, usernames)
            validate_json(v, usernames)
    elif isinstance(value, list):
        for item in value:
            validate_json(item, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError(f'Unexpected JSON value type: {type(value).__name__}')
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError('Non-finite float in JSON')


def redact_string(value, usernames=None):
    if is_disallowed_text(value, usernames):
        return '[REDACTED]', 1
    return value, 0


def redact_payload(value, usernames=None):
    """Recursively redact sensitive/path/username strings in decoded fields."""
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, str):
        return redact_string(value, usernames)
    if isinstance(value, list):
        out = []
        total = 0
        for item in value:
            rv, cnt = redact_payload(item, usernames)
            out.append(rv)
            total += cnt
        return out, total
    if isinstance(value, dict):
        out = {}
        total = 0
        for k, v in value.items():
            rk = k
            if rk not in EXEMPT_SCHEMA_KEYS and is_disallowed_text(rk, usernames):
                raise ValueError(f'Disallowed field name in decoded payload: {rk!r}')
            rv, cnt = redact_payload(v, usernames)
            out[rk] = rv
            total += cnt
        return out, total
    return value, 0


def file_sha256(path):
    h = sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


class LayoutError(ValueError):
    """Raised when a binary layout fails exact-byte or value validation."""


class BinaryReader:
    """Strict little-endian Unity binary reader with exact bounds and value checks."""

    def __init__(self, buf, pos=0, max_file_id=None):
        self.buf = buf
        self.pos = pos
        self.end = len(buf)
        self.max_file_id = max_file_id

    def remaining(self):
        return self.end - self.pos

    def need(self, n):
        if n < 0 or self.pos + n > self.end:
            raise LayoutError(f'Buffer underrun: need {n}, have {self.remaining()}')

    def align4(self):
        rem = self.pos & 3
        if rem:
            pad = 4 - rem
            self.need(pad)
            self.pos += pad

    def unpack(self, fmt):
        sz = struct.calcsize(fmt)
        self.need(sz)
        vals = struct.unpack_from(fmt, self.buf, self.pos)
        self.pos += sz
        return vals

    def read_bool(self, align=True):
        (v,) = self.unpack('<B')
        if v not in (0, 1):
            raise LayoutError(f'Invalid bool byte: {v}')
        if align:
            self.align4()
        return bool(v)

    def read_u8(self, align=True):
        (v,) = self.unpack('<B')
        if align:
            self.align4()
        return v

    def read_i8(self, align=True):
        (v,) = self.unpack('<b')
        if align:
            self.align4()
        return v

    def read_i16(self, align=True):
        (v,) = self.unpack('<h')
        if align:
            self.align4()
        return v

    def read_u16(self, align=True):
        (v,) = self.unpack('<H')
        if align:
            self.align4()
        return v

    def read_i32(self):
        return self.unpack('<i')[0]

    def read_u32(self):
        return self.unpack('<I')[0]

    def read_i64(self):
        return self.unpack('<q')[0]

    def read_u64(self):
        return self.unpack('<Q')[0]

    def read_f32(self):
        (v,) = self.unpack('<f')
        if not math.isfinite(v):
            raise LayoutError(f'Non-finite float32: {v}')
        return v

    def read_f64(self):
        (v,) = self.unpack('<d')
        if not math.isfinite(v):
            raise LayoutError(f'Non-finite float64: {v}')
        return v

    def read_string(self):
        n = self.read_i32()
        if n < 0 or n > MAX_STRING_BYTES or n > self.remaining():
            raise LayoutError(f'Invalid string length: {n}')
        raw = self.buf[self.pos:self.pos + n]
        self.pos += n
        self.align4()
        try:
            return raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise LayoutError(f'Invalid UTF-8 string: {exc}') from exc

    def read_pptr(self):
        fid, pid = self.unpack('<iq')
        if fid < 0:
            raise LayoutError(f'Negative PPtr m_FileID: {fid}')
        if self.max_file_id is not None and fid > self.max_file_id:
            raise LayoutError(f'PPtr m_FileID {fid} exceeds externals ({self.max_file_id})')
        return {'m_FileID': fid, 'm_PathID': pid}

    def read_vec2(self):
        return {'x': self.read_f32(), 'y': self.read_f32()}

    def read_vec3(self):
        return {'x': self.read_f32(), 'y': self.read_f32(), 'z': self.read_f32()}

    def read_vec4(self):
        return {'x': self.read_f32(), 'y': self.read_f32(), 'z': self.read_f32(), 'w': self.read_f32()}

    def read_color(self):
        return {'r': self.read_f32(), 'g': self.read_f32(), 'b': self.read_f32(), 'a': self.read_f32()}

    def read_rect(self):
        return {'x': self.read_f32(), 'y': self.read_f32(), 'width': self.read_f32(), 'height': self.read_f32()}

    def read_bounds(self):
        return {'m_Center': self.read_vec3(), 'm_Extent': self.read_vec3()}

    def read_vec2i(self):
        return {'x': self.read_i32(), 'y': self.read_i32()}

    def read_vec3i(self):
        return {'x': self.read_i32(), 'y': self.read_i32(), 'z': self.read_i32()}

    def read_color32(self):
        r, g, b, a = self.unpack('<BBBB')
        return {'r': r, 'g': g, 'b': b, 'a': a}

    def read_matrix4x4(self):
        vals = [self.read_f32() for _ in range(16)]
        return vals

    def read_unity_event(self):
        count = self.read_i32()
        if count < 0 or count > MAX_ARRAY_COUNT:
            raise LayoutError(f'Invalid UnityEvent call count: {count}')
        calls = []
        for _ in range(count):
            target = self.read_pptr()
            target_asm = self.read_string()
            method_name = self.read_string()
            mode = self.read_i32()
            arg_obj = self.read_pptr()
            arg_asm = self.read_string()
            arg_int = self.read_i32()
            arg_float = self.read_f32()
            arg_str = self.read_string()
            arg_bool = self.read_bool(align=True)
            call_state = self.read_i32()
            calls.append({
                'm_Target': target,
                'm_TargetAssemblyTypeName': target_asm,
                'm_MethodName': method_name,
                'm_Mode': mode,
                'm_Arguments': {
                    'm_ObjectArgument': arg_obj,
                    'm_ObjectArgumentAssemblyTypeName': arg_asm,
                    'm_IntArgument': arg_int,
                    'm_FloatArgument': arg_float,
                    'm_StringArgument': arg_str,
                    'm_BoolArgument': arg_bool,
                },
                'm_CallState': call_state,
            })
        return {'m_PersistentCalls': {'m_Calls': calls}}

    def expect_end(self):
        if self.pos != self.end:
            raise LayoutError(f'Trailing bytes: pos={self.pos}, end={self.end}')


def parse_monobehaviour_header(raw, expected_size=None, max_file_id=None):
    """Parse and strictly validate the standard Unity MonoBehaviour header."""
    if expected_size is not None and len(raw) != expected_size:
        raise LayoutError(f'Size mismatch: len(raw)={len(raw)}, expected={expected_size}')
    if len(raw) < 32:
        raise LayoutError(f'Raw buffer too short for header: {len(raw)}')
    r = BinaryReader(raw, 0, max_file_id=max_file_id)
    go = r.read_pptr()
    enabled = r.read_u8(align=True)
    if enabled not in (0, 1):
        raise LayoutError(f'Invalid m_Enabled: {enabled}')
    script = r.read_pptr()
    name = r.read_string()
    name_len = struct.unpack_from('<i', raw, 28)[0]
    expected_hdr_end = 32 + ((name_len + 3) & ~3)
    if r.pos != expected_hdr_end:
        raise LayoutError(f'Header end mismatch: pos={r.pos}, expected={expected_hdr_end}')
    return {
        'm_GameObject': go,
        'm_Enabled': enabled,
        'm_Script': script,
        'm_Name': name,
    }, r.pos


def decode_canvas_scaler(raw, hdr_end, max_file_id=None):
    r = BinaryReader(raw, hdr_end, max_file_id=max_file_id)
    if r.remaining() != 48:
        raise LayoutError(f'CanvasScaler payload must be 48 bytes, got {r.remaining()}')
    ui_scale_mode = r.read_i32()
    ref_ppu = r.read_f32()
    scale_factor = r.read_f32()
    ref_res = r.read_vec2()
    screen_match_mode = r.read_i32()
    match_woh = r.read_f32()
    phys_unit = r.read_i32()
    fallback_dpi = r.read_f32()
    default_sprite_dpi = r.read_f32()
    dyn_ppu = r.read_f32()
    preset_is_world = r.read_bool(align=True)
    r.expect_end()
    return {
        'm_UiScaleMode': ui_scale_mode,
        'm_ReferencePixelsPerUnit': ref_ppu,
        'm_ScaleFactor': scale_factor,
        'm_ReferenceResolution': ref_res,
        'm_ScreenMatchMode': screen_match_mode,
        'm_MatchWidthOrHeight': match_woh,
        'm_PhysicalUnit': phys_unit,
        'm_FallbackScreenDPI': fallback_dpi,
        'm_DefaultSpriteDPI': default_sprite_dpi,
        'm_DynamicPixelsPerUnit': dyn_ppu,
        'm_PresetInfoIsWorld': preset_is_world,
    }


def decode_event_system(raw, hdr_end, max_file_id=None):
    r = BinaryReader(raw, hdr_end, max_file_id=max_file_id)
    if r.remaining() != 20:
        raise LayoutError(f'EventSystem payload must be 20 bytes, got {r.remaining()}')
    first_selected = r.read_pptr()
    send_nav = r.read_bool(align=True)
    drag_threshold = r.read_i32()
    r.expect_end()
    return {
        'm_FirstSelected': first_selected,
        'm_sendNavigationEvents': send_nav,
        'm_DragThreshold': drag_threshold,
    }


def decode_standalone_input_module(raw, hdr_end, max_file_id=None):
    r = BinaryReader(raw, hdr_end, max_file_id=max_file_id)
    if r.remaining() < 28:
        raise LayoutError(f'StandaloneInputModule payload too short: {r.remaining()}')
    send_hover = r.read_bool(align=True)
    horiz = r.read_string()
    vert = r.read_string()
    submit = r.read_string()
    cancel = r.read_string()
    actions_per_sec = r.read_f32()
    repeat_delay = r.read_f32()
    force_active = r.read_bool(align=True)
    r.expect_end()
    return {
        'm_SendPointerHoverToParent': send_hover,
        'm_HorizontalAxis': horiz,
        'm_VerticalAxis': vert,
        'm_SubmitButton': submit,
        'm_CancelButton': cancel,
        'm_InputActionsPerSecond': actions_per_sec,
        'm_RepeatDelay': repeat_delay,
        'm_ForceModuleActive': force_active,
    }


def decode_button(raw, hdr_end, max_file_id=None):
    r = BinaryReader(raw, hdr_end, max_file_id=max_file_id)
    nav_mode = r.read_i32()
    wrap_around = r.read_bool(align=True)
    sel_up = r.read_pptr()
    sel_down = r.read_pptr()
    sel_left = r.read_pptr()
    sel_right = r.read_pptr()
    transition = r.read_i32()
    normal_col = r.read_color()
    highlighted_col = r.read_color()
    pressed_col = r.read_color()
    selected_col = r.read_color()
    disabled_col = r.read_color()
    color_mult = r.read_f32()
    fade_dur = r.read_f32()
    spr_hi = r.read_pptr()
    spr_pr = r.read_pptr()
    spr_sel = r.read_pptr()
    spr_dis = r.read_pptr()
    trig_norm = r.read_string()
    trig_hi = r.read_string()
    trig_pr = r.read_string()
    trig_sel = r.read_string()
    trig_dis = r.read_string()
    interactable = r.read_bool(align=True)
    target_graphic = r.read_pptr()
    on_click = r.read_unity_event()
    r.expect_end()
    return {
        'm_Navigation': {
            'm_Mode': nav_mode,
            'm_WrapAround': wrap_around,
            'm_SelectOnUp': sel_up,
            'm_SelectOnDown': sel_down,
            'm_SelectOnLeft': sel_left,
            'm_SelectOnRight': sel_right,
        },
        'm_Transition': transition,
        'm_Colors': {
            'm_NormalColor': normal_col,
            'm_HighlightedColor': highlighted_col,
            'm_PressedColor': pressed_col,
            'm_SelectedColor': selected_col,
            'm_DisabledColor': disabled_col,
            'm_ColorMultiplier': color_mult,
            'm_FadeDuration': fade_dur,
        },
        'm_SpriteState': {
            'm_HighlightedSprite': spr_hi,
            'm_PressedSprite': spr_pr,
            'm_SelectedSprite': spr_sel,
            'm_DisabledSprite': spr_dis,
        },
        'm_AnimationTriggers': {
            'm_NormalTrigger': trig_norm,
            'm_HighlightedTrigger': trig_hi,
            'm_PressedTrigger': trig_pr,
            'm_SelectedTrigger': trig_sel,
            'm_DisabledTrigger': trig_dis,
        },
        'm_Interactable': interactable,
        'm_TargetGraphic': target_graphic,
        'm_OnClick': on_click,
    }


STOCK_UI_DECODERS = {
    ('UnityEngine.UI', STOCK_UI_CANVAS_SCALER): decode_canvas_scaler,
    ('UnityEngine.UI', STOCK_UI_EVENT_SYSTEM): decode_event_system,
    ('UnityEngine.UI', STOCK_UI_STANDALONE_INPUT): decode_standalone_input_module,
    ('UnityEngine.UI', STOCK_UI_BUTTON): decode_button,
}


def load_metadata_context(data_dir, recovery_dir):
    meta_path = data_dir / 'il2cpp_data/Metadata/global-metadata.dat'
    meta_raw = meta_path.read_bytes()
    meta_sha = sha256(meta_raw).hexdigest()
    if meta_sha != METADATA_SHA256:
        raise ValueError(f'Metadata SHA-256 mismatch: {meta_sha}')
    meta = Metadata(meta_raw)

    by_name = defaultdict(list)
    for i, name in enumerate(meta.names):
        by_name[name].append(i)

    field_evidence = {}
    with (recovery_dir / 'field_evidence.csv').open('r', encoding='utf-8-sig', newline='') as f:
        for row in csv.DictReader(f):
            if row['accepted'] == 'True':
                field_evidence[int(row['index'])] = row['candidate']

    with closing(sqlite3.connect(recovery_dir / 'collections.sqlite3')) as con:
        collection_types = {
            ti: (wire, elem, kind, accepted)
            for ti, wire, elem, kind, wc, accepted in con.execute(
                'SELECT type_index, wire_element_type, element_type, container_kind, witness_count, is_accepted '
                'FROM collection_types'
            )
        }

    with closing(sqlite3.connect(recovery_dir / 'attributes.sqlite3')) as con:
        serialize_fields = defaultdict(set)
        for owner_id, fname in con.execute('SELECT owner_type_id, field_name FROM serialize_fields'):
            serialize_fields[owner_id].add(fname)

    return meta, meta_sha, by_name, field_evidence, collection_types, serialize_fields


def find_type_id(meta, by_name, assembly, cls):
    if not assembly or not cls:
        return None
    target_img = f'{assembly}.dll'
    matches = [i for i in by_name.get(cls, ()) if meta.image.get(i) == target_img]
    return matches[0] if len(matches) == 1 else None


def resolve_base_chain(meta, tid):
    """Return (chain_leaf_to_root, tail_unresolved_name)."""
    chain = list(meta.chain(tid))
    tail = meta.resolve(meta.types[chain[-1]][4])
    return chain, tail


def inherits_from(meta, tid, target_name):
    cur = tid
    seen = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        if meta.names[cur] == target_name:
            return True
        cur = meta.byval.get(meta.types[cur][4])
    return False


def classify_header_only(meta, by_name, serialize_fields, assembly, cls):
    """Honestly classify a 32-byte zero-payload component from Metadata31 + attributes.

    Note: IL2CPP v31 global-metadata.dat stores field (nameIndex, typeIndex, token)
    without CLR FieldAttributes flags (public/static/readonly/NonSerialized), which
    reside in GameAssembly.dll. We therefore only mark a class verified_empty_layout
    when its full base chain resolves to UnityEngine.MonoBehaviour, it has zero
    [SerializeField] attributes, and zero non-const declared fields across all
    non-Unity base classes.
    """
    if is_disallowed_text(assembly) or is_disallowed_text(cls):
        return False, 'excluded_or_sensitive_class'
    tid = find_type_id(meta, by_name, assembly, cls)
    if tid is None:
        return False, 'empty_payload_unverified_metadata:type_not_found'
    chain, tail = resolve_base_chain(meta, tid)
    if tail is not None:
        return False, 'empty_payload_unverified_metadata:unresolved_base_chain'
    if not any(meta.names[j] == 'UnityEngine.MonoBehaviour' for j in chain):
        return False, 'empty_payload_unverified_metadata:base_chain_not_monobehaviour'

    sf_count = 0
    non_const_fields = 0
    for j in chain:
        tname = meta.names[j]
        if tname.startswith('UnityEngine.') or tname == 'System.Object':
            continue
        t = meta.types[j]
        for f_idx, f in enumerate(meta.span(meta.fields, t[8], t[18]), t[8]):
            fname = meta.string(f[0])
            if fname in serialize_fields[j]:
                sf_count += 1
            if f_idx not in meta.defaults:
                non_const_fields += 1

    if sf_count > 0:
        return False, 'empty_payload_unverified_metadata:unexpected_serialize_fields'
    if non_const_fields > 0:
        return False, 'empty_payload_unverified_metadata:field_flags_unavailable'
    return True, 'metadata_verified_zero_serializable_fields'


def resolve_field_kind(meta, by_name, field_evidence, collection_types, f_type_idx, type_name=None, depth=0):
    """Map a field type index or name to a strict Unity 2022.3 binary descriptor."""
    if depth > MAX_NESTED_DEPTH:
        return None
    if type_name is None:
        if f_type_idx in field_evidence:
            type_name = field_evidence[f_type_idx]
        elif f_type_idx in collection_types:
            wire, elem, kind, accepted = collection_types[f_type_idx]
            if accepted != 1 or not elem:
                return None
            elem_desc = resolve_field_kind(
                meta, by_name, field_evidence, collection_types, -1, type_name=elem, depth=depth + 1
            )
            if elem_desc is None:
                return None
            return ('array', elem_desc)
        else:
            type_name = meta.resolve(f_type_idx)
    if not type_name or type_name.startswith('Type#'):
        return None

    primitives = {
        'System.Boolean': ('bool',),
        'System.Byte': ('u8',),
        'System.SByte': ('i8',),
        'System.Int16': ('i16',),
        'System.UInt16': ('u16',),
        'System.Char': ('u16',),
        'System.Int32': ('i32',),
        'System.UInt32': ('u32',),
        'System.Single': ('f32',),
        'System.Int64': ('i64',),
        'System.UInt64': ('u64',),
        'System.Double': ('f64',),
        'System.String': ('string',),
        'UnityEngine.Vector2': ('vec2',),
        'UnityEngine.Vector3': ('vec3',),
        'UnityEngine.Vector4': ('vec4',),
        'UnityEngine.Color': ('color',),
        'UnityEngine.Quaternion': ('vec4',),
        'UnityEngine.Rect': ('rect',),
        'UnityEngine.Bounds': ('bounds',),
        'UnityEngine.Vector2Int': ('vec2i',),
        'UnityEngine.Vector3Int': ('vec3i',),
        'UnityEngine.Color32': ('color32',),
        'UnityEngine.Matrix4x4': ('matrix4x4',),
        'UnityEngine.Events.UnityEvent': ('unity_event',),
    }
    if type_name in primitives:
        return primitives[type_name]

    cands = by_name.get(type_name, ())
    if len(cands) != 1:
        return None
    tid = cands[0]
    if meta.types[tid][24] & 2:  # Enum
        ut = meta.resolve(meta.types[tid][5])
        if ut in ('System.Int64', 'System.UInt64'):
            return ('i64',) if ut == 'System.Int64' else ('u64',)
        if ut in ('System.Byte', 'System.SByte'):
            return ('u8',) if ut == 'System.Byte' else ('i8',)
        if ut in ('System.Int16', 'System.UInt16'):
            return ('i16',) if ut == 'System.Int16' else ('u16',)
        if ut == 'System.UInt32':
            return ('u32',)
        return ('i32',)
    if inherits_from(meta, tid, 'UnityEngine.Object'):
        return ('pptr',)
    return None


def read_descriptor(reader, desc, in_array=False):
    kind = desc[0]
    align = not in_array
    if kind == 'bool':
        return reader.read_bool(align=align)
    if kind == 'u8':
        return reader.read_u8(align=align)
    if kind == 'i8':
        return reader.read_i8(align=align)
    if kind == 'i16':
        return reader.read_i16(align=align)
    if kind == 'u16':
        return reader.read_u16(align=align)
    if kind == 'i32':
        return reader.read_i32()
    if kind == 'u32':
        return reader.read_u32()
    if kind == 'i64':
        return reader.read_i64()
    if kind == 'u64':
        return reader.read_u64()
    if kind == 'f32':
        return reader.read_f32()
    if kind == 'f64':
        return reader.read_f64()
    if kind == 'string':
        return reader.read_string()
    if kind == 'pptr':
        return reader.read_pptr()
    if kind == 'vec2':
        return reader.read_vec2()
    if kind == 'vec3':
        return reader.read_vec3()
    if kind == 'vec4':
        return reader.read_vec4()
    if kind == 'color':
        return reader.read_color()
    if kind == 'rect':
        return reader.read_rect()
    if kind == 'bounds':
        return reader.read_bounds()
    if kind == 'vec2i':
        return reader.read_vec2i()
    if kind == 'vec3i':
        return reader.read_vec3i()
    if kind == 'color32':
        return reader.read_color32()
    if kind == 'matrix4x4':
        return reader.read_matrix4x4()
    if kind == 'unity_event':
        return reader.read_unity_event()
    if kind == 'array':
        elem_desc = desc[1]
        count = reader.read_i32()
        if count < 0 or count > MAX_ARRAY_COUNT:
            raise LayoutError(f'Invalid array count: {count}')
        if elem_desc[0] in ('bool', 'u8', 'i8'):
            if count > reader.remaining():
                raise LayoutError(f'Array underrun: count={count}, rem={reader.remaining()}')
            items = [read_descriptor(reader, elem_desc, in_array=True) for _ in range(count)]
            reader.align4()
            return items
        if elem_desc[0] in ('i16', 'u16'):
            if count * 2 > reader.remaining():
                raise LayoutError(f'Array underrun: count={count}, rem={reader.remaining()}')
            items = [read_descriptor(reader, elem_desc, in_array=True) for _ in range(count)]
            reader.align4()
            return items
        return [read_descriptor(reader, elem_desc, in_array=False) for _ in range(count)]
    raise LayoutError(f'Unsupported descriptor kind: {kind}')


def build_synthesized_layout(meta, by_name, field_evidence, collection_types, serialize_fields, assembly, cls):
    """Build ordered [SerializeField] descriptor list or return (None, reason)."""
    if is_disallowed_text(assembly) or is_disallowed_text(cls):
        return None, 'excluded_or_sensitive_class'
    tid = find_type_id(meta, by_name, assembly, cls)
    if tid is None:
        return None, 'type_not_found'
    chain, tail = resolve_base_chain(meta, tid)
    if tail is not None:
        return None, 'unresolved_base_chain'
    if not any(meta.names[j] == 'UnityEngine.MonoBehaviour' for j in chain):
        return None, 'base_chain_not_monobehaviour'

    fields = []
    for j in reversed(chain):
        tname = meta.names[j]
        if tname.startswith('UnityEngine.') or tname == 'System.Object':
            continue
        t = meta.types[j]
        for f in meta.span(meta.fields, t[8], t[18]):
            fname = meta.string(f[0])
            if fname not in serialize_fields[j]:
                continue
            desc = resolve_field_kind(meta, by_name, field_evidence, collection_types, f[1])
            if desc is None:
                return None, 'unsupported_field_type'
            fields.append((fname, desc))

    if not fields:
        return None, 'no_serialize_fields_found'
    return fields, 'ok'


def decode_synthesized(raw, hdr_end, field_plan, max_file_id=None):
    r = BinaryReader(raw, hdr_end, max_file_id=max_file_id)
    out = {}
    for fname, desc in field_plan:
        out[fname] = read_descriptor(r, desc, in_array=False)
    r.expect_end()
    return out


def load_target_rows(recovery_dir):
    with closing(sqlite3.connect(recovery_dir / 'scenes.sqlite3')) as con:
        scene_rows = [
            ('scene', f'level{scene}', oid, go, enabled, asm or '', cls or '', size, status)
            for scene, oid, go, enabled, asm, cls, size, status in con.execute(
                "SELECT scene, id, game_object, enabled, assembly, class, size, status "
                "FROM components WHERE status != 'decoded' "
                "ORDER BY scene, id"
            )
        ]
    with closing(sqlite3.connect(recovery_dir / 'base_assets.sqlite3')) as con:
        base_rows = [
            ('base', fname, oid, go, enabled, asm or '', cls or '', size, status)
            for fname, oid, go, enabled, asm, cls, size, status in con.execute(
                "SELECT file, id, game_object, enabled, assembly, class, size, status "
                "FROM components WHERE status NOT IN ('decoded', 'excluded') "
                "ORDER BY file, id"
            )
        ]
    return scene_rows, base_rows


def read_raw_components(data_dir, target_rows):
    """Read raw bytes + external count for all target rows, opening each file once."""
    needed = defaultdict(dict)
    for row in target_rows:
        domain, container, oid, go, enabled, asm, cls, size, status = row
        needed[container][oid] = size

    raw_map = {}
    for container in sorted(needed):
        file_bytes = (data_dir / container).read_bytes()
        env = UnityPy.load(file_bytes)
        max_fid = len(env.file.externals)
        want = needed[container]
        found = 0
        for obj in env.objects:
            if obj.path_id in want:
                raw = obj.get_raw_data()
                expected = want[obj.path_id]
                if len(raw) != expected:
                    raise LayoutError(f'Raw size mismatch in {container} #{obj.path_id}: {len(raw)} != {expected}')
                raw_map[(container, obj.path_id)] = (raw, max_fid)
                found += 1
                if found == len(want):
                    break
        if found != len(want):
            raise LayoutError(f'Missing objects in {container}: found {found}/{len(want)}')
        del env, file_bytes
        gc.collect()
    return raw_map


def validate_all_db_text(con, usernames):
    for tbl, col in (
        ('decoded_components', 'domain'),
        ('decoded_components', 'container'),
        ('decoded_components', 'assembly'),
        ('decoded_components', 'class'),
        ('decoded_components', 'original_status'),
        ('decoded_components', 'recovery_method'),
        ('unresolved_components', 'domain'),
        ('unresolved_components', 'container'),
        ('unresolved_components', 'assembly'),
        ('unresolved_components', 'class'),
        ('unresolved_components', 'original_status'),
        ('unresolved_components', 'reason'),
        ('class_outcomes', 'assembly'),
        ('class_outcomes', 'class'),
        ('class_outcomes', 'original_status'),
        ('class_outcomes', 'outcome'),
        ('class_outcomes', 'reason'),
    ):
        for (val,) in con.execute(f'SELECT {col} FROM {tbl}'):
            if col == 'original_status' and val == 'unverified hash':
                continue
            validate_text(val, usernames)
    for (fj,) in con.execute('SELECT fields_json FROM decoded_components'):
        validate_json(json.loads(fj), usernames)
    for (msha, sj) in con.execute('SELECT metadata_sha256, summary_json FROM provenance'):
        if not HEX64_RE.fullmatch(msha):
            raise ValueError('Invalid metadata_sha256 in provenance')
        validate_json(json.loads(sj), usernames)


def recover_rows(all_rows, raw_map, meta, by_name, field_evidence, collection_types, serialize_fields, usernames=None):
    """Apply the three strict exact-byte recovery tiers and return rows + stats."""
    if usernames is None:
        usernames = local_usernames()

    decoded_rows = []
    unresolved_rows = []
    redacted_strings_total = 0
    redacted_class_names = 0
    seen_redacted_classes = set()

    def safe_asm_cls(asm, cls):
        nonlocal redacted_class_names
        out_asm, out_cls = asm, cls
        if is_disallowed_text(asm, usernames):
            out_asm = '[REDACTED]'
        if is_disallowed_text(cls, usernames):
            if (asm, cls) not in seen_redacted_classes:
                seen_redacted_classes.add((asm, cls))
                redacted_class_names += 1
            out_cls = '[REDACTED]'
        return out_asm, out_cls

    # Group Assembly-CSharp missing layout rows by class for strict all-instances gate.
    ac_missing_by_class = defaultdict(list)
    other_rows = []
    for row in all_rows:
        domain, container, oid, go, enabled, asm, cls, size, status = row
        if status == 'missing layout' and asm == 'Assembly-CSharp':
            ac_missing_by_class[(asm, cls)].append(row)
        else:
            other_rows.append(row)

    # Process non-AC-missing rows (stock UI, header-only, unverified hash, non-AC missing).
    header_cache = {}
    for row in other_rows:
        domain, container, oid, go, enabled, asm, cls, size, status = row
        if status == 'unverified hash':
            s_asm, s_cls = safe_asm_cls(asm, cls)
            unresolved_rows.append((domain, container, oid, s_asm, s_cls, size, status, 'unverified_type_digest'))
            continue

        raw, max_fid = raw_map[(container, oid)]
        hdr, hdr_end = parse_monobehaviour_header(raw, expected_size=size, max_file_id=max_fid)
        if hdr['m_GameObject']['m_PathID'] != go:
            raise LayoutError(f'Header m_GameObject mismatch for {container} #{oid}')
        if hdr['m_Enabled'] != enabled:
            raise LayoutError(f'Header m_Enabled mismatch for {container} #{oid}')

        if status == 'missing layout' and (asm, cls) in STOCK_UI_DECODERS:
            if is_disallowed_text(asm, usernames) or is_disallowed_text(cls, usernames):
                s_asm, s_cls = safe_asm_cls(asm, cls)
                unresolved_rows.append((domain, container, oid, s_asm, s_cls, size, status, 'excluded_or_sensitive_class'))
                continue
            decoder = STOCK_UI_DECODERS[(asm, cls)]
            try:
                fields = decoder(raw, hdr_end, max_file_id=max_fid)
            except LayoutError:
                s_asm, s_cls = safe_asm_cls(asm, cls)
                unresolved_rows.append((domain, container, oid, s_asm, s_cls, size, status, 'exact_byte_or_value_validation_failed'))
                continue
            redacted_fields, rcnt = redact_payload(fields, usernames)
            redacted_strings_total += rcnt
            fields_json = json.dumps(redacted_fields, separators=(',', ':'), sort_keys=True)
            decoded_rows.append((
                domain, container, oid, go, enabled, asm, cls, size, status,
                'stock_ui_verified', fields_json, rcnt,
            ))
            continue

        if status == 'header only':
            if size != 32 or hdr['m_Name'] != '' or raw[28:32] != b'\x00\x00\x00\x00':
                s_asm, s_cls = safe_asm_cls(asm, cls)
                unresolved_rows.append((domain, container, oid, s_asm, s_cls, size, status, 'empty_payload_unverified_metadata:non_empty_header'))
                continue
            if (asm, cls) not in header_cache:
                header_cache[(asm, cls)] = classify_header_only(meta, by_name, serialize_fields, asm, cls)
            ok, reason = header_cache[(asm, cls)]
            if ok:
                decoded_rows.append((
                    domain, container, oid, go, enabled, asm, cls, size, status,
                    'verified_empty_layout', '{}', 0,
                ))
            else:
                s_asm, s_cls = safe_asm_cls(asm, cls)
                unresolved_rows.append((domain, container, oid, s_asm, s_cls, size, status, reason))
            continue

        # Non-Assembly-CSharp missing layout (e.g., CriWare, TMPro, LevelPlay)
        s_asm, s_cls = safe_asm_cls(asm, cls)
        unresolved_rows.append((domain, container, oid, s_asm, s_cls, size, status, 'non_ac_missing_layout'))

    # Tier 3: Assembly-CSharp missing layout with strict all-instances class gate.
    for (asm, cls) in sorted(ac_missing_by_class):
        rows = ac_missing_by_class[(asm, cls)]
        plan, reason = build_synthesized_layout(
            meta, by_name, field_evidence, collection_types, serialize_fields, asm, cls
        )
        if plan is None:
            s_asm, s_cls = safe_asm_cls(asm, cls)
            for domain, container, oid, go, enabled, _, _, size, status in rows:
                unresolved_rows.append((domain, container, oid, s_asm, s_cls, size, status, reason))
            continue

        parsed_batch = []
        failed = False
        for domain, container, oid, go, enabled, _, _, size, status in rows:
            raw, max_fid = raw_map[(container, oid)]
            try:
                hdr, hdr_end = parse_monobehaviour_header(raw, expected_size=size, max_file_id=max_fid)
                if hdr['m_GameObject']['m_PathID'] != go or hdr['m_Enabled'] != enabled:
                    raise LayoutError('Header mismatch')
                fields = decode_synthesized(raw, hdr_end, plan, max_file_id=max_fid)
                redacted_fields, rcnt = redact_payload(fields, usernames)
                fields_json = json.dumps(redacted_fields, separators=(',', ':'), sort_keys=True)
            except (LayoutError, ValueError):
                failed = True
                break
            parsed_batch.append((
                domain, container, oid, go, enabled, asm, cls, size, status,
                'il2cpp_serializefield_synthesized', fields_json, rcnt,
            ))

        if failed:
            s_asm, s_cls = safe_asm_cls(asm, cls)
            for domain, container, oid, go, enabled, _, _, size, status in rows:
                unresolved_rows.append((
                    domain, container, oid, s_asm, s_cls, size, status, 'exact_byte_or_value_validation_failed'
                ))
        else:
            for item in parsed_batch:
                redacted_strings_total += item[11]
                decoded_rows.append(item)

    decoded_rows.sort(key=lambda r: (r[0], r[1], r[2]))
    unresolved_rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return decoded_rows, unresolved_rows, redacted_strings_total, redacted_class_names


def build(recovery_dir=DEFAULT_RECOVERY, dmm_dir=DEFAULT_DMM, data_dir=DEFAULT_DATA, out_dir=None):
    recovery_dir = Path(recovery_dir)
    dmm_dir = Path(dmm_dir)
    data_dir = Path(data_dir)
    publish_dir = Path(out_dir) if out_dir is not None else recovery_dir

    code = json.loads((dmm_dir / 'code.json').read_bytes())
    if code.get('version') != VERSION or code.get('dmm_metadata_sha256') != METADATA_SHA256:
        raise ValueError('Pinned code.json version or metadata hash mismatch')

    scenes_db_sha = file_sha256(recovery_dir / 'scenes.sqlite3')
    base_db_sha = file_sha256(recovery_dir / 'base_assets.sqlite3')

    meta, meta_sha, by_name, field_evidence, collection_types, serialize_fields = load_metadata_context(
        data_dir, recovery_dir
    )
    scene_rows, base_rows = load_target_rows(recovery_dir)
    all_rows = scene_rows + base_rows
    raw_map = read_raw_components(data_dir, all_rows)

    usernames = local_usernames()
    decoded_rows, unresolved_rows, redacted_strings_total, redacted_class_names = recover_rows(
        all_rows, raw_map, meta, by_name, field_evidence, collection_types, serialize_fields, usernames
    )

    if len(decoded_rows) + len(unresolved_rows) != len(all_rows):
        raise ValueError(
            f'Row accounting mismatch: {len(decoded_rows)} + {len(unresolved_rows)} != {len(all_rows)}'
        )

    # Aggregate class_outcomes deterministically
    class_counts = Counter()
    class_reasons = {}
    for row in decoded_rows:
        key = (row[5], row[6], row[8], row[9])
        class_counts[key] += 1
        class_reasons[key] = 'exact_byte_verified'
    for row in unresolved_rows:
        key = (row[3], row[4], row[6], 'unresolved')
        class_counts[key] += 1
        class_reasons[key] = row[7]
    class_outcome_rows = [
        (asm, cls, orig, outcome, count, class_reasons[(asm, cls, orig, outcome)])
        for (asm, cls, orig, outcome), count in sorted(class_counts.items())
    ]

    by_method = Counter(r[9] for r in decoded_rows)
    by_domain_method = Counter((r[0], r[9]) for r in decoded_rows)
    by_domain_unresolved = Counter(r[0] for r in unresolved_rows)
    unresolved_reasons = Counter(r[7] for r in unresolved_rows)

    summary = {
        'version': VERSION,
        'metadata_sha256': meta_sha,
        'scenes_db_sha256': scenes_db_sha,
        'base_assets_db_sha256': base_db_sha,
        'verified_native_bodies': 0,
        'scenes_rows': len(scene_rows),
        'base_rows': len(base_rows),
        'total_input_rows': len(all_rows),
        'decoded_rows': len(decoded_rows),
        'unresolved_rows': len(unresolved_rows),
        'decoded_by_method': dict(sorted(by_method.items())),
        'decoded_by_domain_method': {
            f'{dom}:{meth}': cnt for (dom, meth), cnt in sorted(by_domain_method.items())
        },
        'unresolved_by_domain': dict(sorted(by_domain_unresolved.items())),
        'unresolved_by_reason': dict(sorted(unresolved_reasons.items())),
        'class_outcome_groups': len(class_outcome_rows),
        'redacted_strings': redacted_strings_total,
        'redacted_class_names': redacted_class_names,
    }
    validate_json(summary, usernames)
    summary_json = json.dumps(summary, separators=(',', ':'), sort_keys=True)

    publish_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=publish_dir) as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / DB_NAME
        json_path = tmp_path / SUMMARY_NAME
        with closing(sqlite3.connect(db_path)) as con:
            con.execute('PRAGMA foreign_keys = ON')
            con.executescript(SCHEMA)
            con.executemany(
                'INSERT INTO decoded_components VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                decoded_rows,
            )
            con.executemany(
                'INSERT INTO unresolved_components VALUES(?,?,?,?,?,?,?,?)',
                unresolved_rows,
            )
            con.executemany(
                'INSERT INTO class_outcomes VALUES(?,?,?,?,?,?)',
                class_outcome_rows,
            )
            con.execute(
                'INSERT INTO provenance VALUES(?,?,?,?,?,?)',
                (meta_sha, len(scene_rows), len(base_rows), len(decoded_rows), len(unresolved_rows), summary_json),
            )
            validate_all_db_text(con, usernames)
            con.commit()
        json_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        publish_atomic_set([
            (db_path, publish_dir / DB_NAME),
            (json_path, publish_dir / SUMMARY_NAME),
        ])

    return summary, file_sha256(publish_dir / DB_NAME)


if __name__ == '__main__':
    summary, digest = build()
    print(json.dumps({**summary, 'missing_layouts_sha256': digest}, indent=2, sort_keys=True))
