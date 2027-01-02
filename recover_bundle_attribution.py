"""Build the deterministic 57,040-bundle DAG attribution and provenance index.

Pure Python + SQLite only (100% UnityPy-free). Reads pinned read-only inputs and
classifies every catalog bundle into exactly one highest-precedence provenance
tier without conflating direct master joins, resource-path templates, DAG
dependency propagation, or static category scans.
"""

import argparse
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, closing
import csv
from functools import lru_cache
import getpass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from ui_trace import _definitions

filters = _definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
recover_media_and_ui = _definitions(
    'recover_media_and_ui', 'publish_atomic_set', 'readonly',
    Path=Path, uuid=__import__('uuid'), sqlite3=sqlite3,
)
publish_atomic_set = recover_media_and_ui.publish_atomic_set
readonly = recover_media_and_ui.readonly

ROOT = Path(__file__).resolve().parent
DEFAULT_CODE_JSON = ROOT / '.local' / 'dmm' / 'code.json'
DEFAULT_RECOVERY = ROOT / '.local' / 'dmm' / 'recovery'
DEFAULT_DISGAEA_DB = ROOT / '.local' / 'database' / 'disgaea.sqlite3'

VERSION = '4.6.4'
CATALOG_464 = '24fe3ae0b11ae1f435e12fe3f94c05647c298e87833117d58d08a2ec90d38a99'
METADATA_464 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'

DB_NAME = 'bundle_attribution.sqlite3'
CSV_NAME = 'bundle_attribution.csv'
SUMMARY_NAME = 'bundle_attribution_summary.json'

EXPECTED_BUNDLES = 57_040
EXPECTED_DIRECT = 29_918
EXPECTED_TEMPLATE_DISTINCT = 20_880
EXPECTED_TEMPLATE_NEW = 5_854
EXPECTED_DEPS = 311_125
EXPECTED_AUDIO_SHEETS = 1_438
EXPECTED_PREFAB_BUNDLES = 11_105

TIERS = (
    'direct_master_join',
    'resource_path_template',
    'dep_of_attributed_unique',
    'dep_of_attributed_same_domain',
    'dep_of_attributed_shared',
    'transitive_dep_of_attributed',
    'depends_on_attributed',
    'audio_sheet_indexed',
    'prefab_script_indexed',
    'static_category_asset',
    'unattributed_orphan',
)
TIER_RANKS = {tier: rank for rank, tier in enumerate(TIERS, start=1)}
STATIC_CATEGORIES = ('fonts', 'shaders', 'animations', 'gametext', 'masters', 'text')
STATIC_CATEGORY_SET = frozenset(STATIC_CATEGORIES)

CSV_COLUMNS = (
    'bundle_id',
    'bundle_label',
    'bundle_redacted',
    'category',
    'subcategory',
    'size',
    'primary_tier',
    'primary_domain',
    'hop_distance',
    'direct_parent_attr_count',
    'direct_child_attr_count',
    'in_deps',
    'out_deps',
)

EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)
WINDOWS_PATH = re.compile(r'(?<![A-Za-z0-9])[A-Za-z]:[\\/]')
UNC_PATH = re.compile(r'(?:\\\\|//)[^\\/\s]+[\\/][^\\/\s]+')
# Match POSIX absolute roots only at string start or after a delimiter, so safe
# relative bundle paths such as 'atlas/home/home' or 'prefabs/home/raid_btn'
# are not false-positived as local filesystem paths.
POSIX_PATH = re.compile(
    r'(?<![\w./\\-])/(?:etc|home|Users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|'
    r'workspace|private|Volumes|System|Applications|Library)(?![\w.-])',
    re.I,
)
LEADING_SLASH = re.compile(r'^/')
FILE_URI = re.compile(r'\bfile:/', re.I)

SCHEMA = """
CREATE TABLE provenance(
    catalog_sha256 TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    total_bundles INTEGER NOT NULL,
    dependency_edges INTEGER NOT NULL,
    direct_attributed INTEGER NOT NULL,
    template_attributed INTEGER NOT NULL,
    total_with_dag INTEGER NOT NULL,
    unattributed_orphans INTEGER NOT NULL,
    summary_json TEXT NOT NULL
);
CREATE TABLE tier_summary(
    tier TEXT PRIMARY KEY,
    rank INTEGER NOT NULL UNIQUE,
    bundle_count INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL
);
CREATE TABLE bundle_attribution(
    bundle_id INTEGER PRIMARY KEY,
    bundle_label TEXT NOT NULL UNIQUE,
    bundle_redacted INTEGER NOT NULL CHECK(bundle_redacted IN (0, 1)),
    category TEXT NOT NULL,
    subcategory TEXT NOT NULL,
    size INTEGER NOT NULL,
    primary_tier TEXT NOT NULL REFERENCES tier_summary(tier),
    primary_domain TEXT NOT NULL,
    hop_distance INTEGER,
    direct_parent_attr_count INTEGER NOT NULL,
    direct_child_attr_count INTEGER NOT NULL,
    in_deps INTEGER NOT NULL,
    out_deps INTEGER NOT NULL
);
CREATE TABLE attribution_edges(
    bundle TEXT NOT NULL REFERENCES bundle_attribution(bundle_label),
    related_bundle TEXT NOT NULL REFERENCES bundle_attribution(bundle_label),
    relation TEXT NOT NULL CHECK(relation IN ('required_by', 'requires')),
    source_tier TEXT NOT NULL REFERENCES tier_summary(tier),
    source_domain TEXT NOT NULL,
    PRIMARY KEY(bundle, related_bundle, relation)
) WITHOUT ROWID;
"""

DOMAIN_RULE = (
    "Tier 1 uses manifest.primary_table; Tier 2 uses 'resource_path'; "
    "Tiers 3-4 inherit the unique/shared raw domain of direct Tier 1-2 parents; "
    "Tier 5 uses 'shared'; Tier 6 uses 'transitive'; "
    "Tier 7 uses the unique direct Tier 1-2 child domain or 'shared'; "
    "Tier 8 uses manifest.subcategory; Tier 9 uses 'prefabs'; "
    "Tiers 10-11 use manifest.category."
)


def require(condition, label):
    if not condition:
        raise ValueError(f'Bundle attribution mismatch ({label})')


def file_sha256(path):
    h = sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def safe_getpass_user():
    try:
        return getpass.getuser()
    except Exception:
        return None


def local_usernames():
    return tuple(sorted({
        name
        for name in (os.getenv('USERNAME'), os.getenv('USER'), safe_getpass_user(), Path.home().name)
        if name
    }))


@lru_cache(maxsize=16)
def short_username_patterns(usernames):
    return tuple(
        re.compile(rf'(?<![^\W_]){re.escape(name)}(?![^\W_])', re.I)
        for name in usernames
        if 0 < len(name) < 3
    )


def privacy_reason(value, usernames):
    if not isinstance(value, str) or not value:
        return None
    if (
        WINDOWS_PATH.search(value)
        or UNC_PATH.search(value)
        or POSIX_PATH.search(value)
        or LEADING_SLASH.search(value)
        or FILE_URI.search(value)
    ):
        return 'unsafe_path'
    folded = value.casefold()
    if any(len(name) >= 3 and name.casefold() in folded for name in usernames) or any(
        pattern.search(value) for pattern in short_username_patterns(usernames)
    ):
        return 'local_username'
    if filters.EXCLUDED.search(value):
        return 'excluded'
    if filters.SENSITIVE.search(value):
        return 'sensitive'
    if EXTRA.search(value):
        return 'extra'
    return None


def require_clean(value, usernames, location):
    reason = privacy_reason(value, usernames)
    if reason is not None:
        raise ValueError(f'Privacy scan rejected {location} ({reason})')


def build_redaction_map(values, prefix, usernames):
    """Build deterministic sorted redaction labels for values matching privacy rules."""
    offending = sorted({v for v in values if isinstance(v, str) and privacy_reason(v, usernames) is not None})
    return {raw: f'<redacted:{prefix}_{idx}>' for idx, raw in enumerate(offending)}


def classify_bundles(
    manifest_rows,
    resource_path_bundles,
    dep_edges,
    audio_sheet_bundles,
    prefab_bundles,
    usernames=None,
):
    """Classify all manifest bundles into exactly one highest-precedence tier.

    Args:
        manifest_rows: iterable of (bundle, category, subcategory, size, primary_table).
        resource_path_bundles: set of bundle names matched in resource_paths.sqlite3.
        dep_edges: iterable of (bundle, dependency) where bundle depends on dependency.
        audio_sheet_bundles: set of bundle names present in audio_video.sqlite3 bundle sheets.
        prefab_bundles: set of bundle names present in prefabs.sqlite3 bundles.
        usernames: optional tuple/iterable of local usernames for redaction.

    Returns:
        (bundle_records, edge_records, tier_rows, stats)
    """
    usernames = local_usernames() if usernames is None else tuple(sorted(set(usernames) - {'', None}))
    manifest = {}
    for bundle, category, subcategory, size, primary_table in manifest_rows:
        if bundle in manifest:
            raise ValueError(f'Duplicate manifest bundle: {bundle}')
        manifest[bundle] = (category, subcategory, int(size), primary_table)

    all_bundles = sorted(manifest)
    all_set = set(all_bundles)
    rp_set = set(resource_path_bundles)
    audio_set = set(audio_sheet_bundles)
    prefab_set = set(prefab_bundles)

    out_edges = defaultdict(list)  # bundle -> dependencies (children)
    in_edges = defaultdict(list)   # dependency -> dependents (parents)
    edge_set = set()
    for bundle, dependency in dep_edges:
        require(bundle in all_set and dependency in all_set, 'dependency endpoint in manifest')
        key = (bundle, dependency)
        if key in edge_set:
            raise ValueError('Duplicate dependency edge')
        edge_set.add(key)
        out_edges[bundle].append(dependency)
        in_edges[dependency].append(bundle)

    for mapping in (out_edges, in_edges):
        for neighbors in mapping.values():
            neighbors.sort()

    tier1 = {b for b in all_bundles if manifest[b][3] is not None}
    tier2 = (rp_set & all_set) - tier1
    attr = tier1 | tier2

    def raw_domain_of_attr(b):
        return manifest[b][3] if b in tier1 else 'resource_path'

    tier_of = {}
    raw_domain_of = {}
    hop_of = {}

    for b in all_bundles:
        if b in tier1:
            tier_of[b] = 'direct_master_join'
            raw_domain_of[b] = manifest[b][3]
            hop_of[b] = 0
        elif b in tier2:
            tier_of[b] = 'resource_path_template'
            raw_domain_of[b] = 'resource_path'
            hop_of[b] = 0

    # Forward BFS from Tier 1-2 along bundle -> dependency with cycle safety.
    dist = {b: 0 for b in sorted(attr)}
    queue = deque(sorted(attr))
    while queue:
        current = queue.popleft()
        next_dist = dist[current] + 1
        for child in out_edges.get(current, ()):
            if child not in dist:
                dist[child] = next_dist
                queue.append(child)

    direct_parent_counts = {}
    direct_child_counts = {}
    raw_edges = []

    for b in all_bundles:
        category, subcategory, _, _ = manifest[b]
        attr_parents = [p for p in in_edges.get(b, ()) if p in attr]
        attr_children = [c for c in out_edges.get(b, ()) if c in attr]
        direct_parent_counts[b] = len(attr_parents)
        direct_child_counts[b] = len(attr_children)

        if b in tier_of:
            continue

        if len(attr_parents) == 1:
            parent = attr_parents[0]
            tier_of[b] = 'dep_of_attributed_unique'
            raw_domain_of[b] = raw_domain_of_attr(parent)
            hop_of[b] = 1
            raw_edges.append((b, parent, 'required_by', tier_of[parent], raw_domain_of_attr(parent)))
        elif len(attr_parents) > 1:
            parent_domains = {raw_domain_of_attr(p) for p in attr_parents}
            if len(parent_domains) == 1:
                tier_of[b] = 'dep_of_attributed_same_domain'
                raw_domain_of[b] = next(iter(parent_domains))
            else:
                tier_of[b] = 'dep_of_attributed_shared'
                raw_domain_of[b] = 'shared'
            hop_of[b] = 1
            for parent in attr_parents:
                raw_edges.append((b, parent, 'required_by', tier_of[parent], raw_domain_of_attr(parent)))
        elif b in dist and dist[b] > 1:
            tier_of[b] = 'transitive_dep_of_attributed'
            raw_domain_of[b] = 'transitive'
            hop_of[b] = dist[b]
        elif attr_children:
            child_domains = {raw_domain_of_attr(c) for c in attr_children}
            tier_of[b] = 'depends_on_attributed'
            raw_domain_of[b] = next(iter(child_domains)) if len(child_domains) == 1 else 'shared'
            hop_of[b] = 1
            for child in attr_children:
                raw_edges.append((b, child, 'requires', tier_of[child], raw_domain_of_attr(child)))
        elif b.startswith('sounds/') and b in audio_set:
            tier_of[b] = 'audio_sheet_indexed'
            raw_domain_of[b] = subcategory
            hop_of[b] = None
        elif b.startswith('prefabs/') and b in prefab_set:
            tier_of[b] = 'prefab_script_indexed'
            raw_domain_of[b] = 'prefabs'
            hop_of[b] = None
        elif category in STATIC_CATEGORY_SET:
            tier_of[b] = 'static_category_asset'
            raw_domain_of[b] = category
            hop_of[b] = None
        else:
            tier_of[b] = 'unattributed_orphan'
            raw_domain_of[b] = category
            hop_of[b] = None

    # Build deterministic redaction maps over all emitted text fields.
    bundle_map = build_redaction_map(all_bundles, 'bundle', usernames)
    cat_map = build_redaction_map((manifest[b][0] for b in all_bundles), 'category', usernames)
    subcat_map = build_redaction_map((manifest[b][1] for b in all_bundles), 'subcategory', usernames)
    all_raw_domains = set(raw_domain_of.values()) | {e[4] for e in raw_edges}
    domain_map = build_redaction_map(all_raw_domains, 'domain', usernames)

    def redact_bundle(name):
        return (bundle_map[name], 1) if name in bundle_map else (name, 0)

    def redact_cat(value):
        return cat_map.get(value, value)

    def redact_subcat(value):
        return subcat_map.get(value, value)

    def redact_domain(value):
        return domain_map.get(value, value)

    tier_counts = Counter()
    tier_bytes = Counter()
    bundle_records = []
    orphan_by_category = Counter()
    redacted_reason_counts = Counter()

    for b in all_bundles:
        reason = privacy_reason(b, usernames)
        if reason is not None:
            redacted_reason_counts[reason] += 1

    for bundle_id, b in enumerate(all_bundles):
        category, subcategory, size, _ = manifest[b]
        label, is_redacted = redact_bundle(b)
        tier = tier_of[b]
        domain = redact_domain(raw_domain_of[b])
        cat_clean = redact_cat(category)
        subcat_clean = redact_subcat(subcategory)
        hop = hop_of[b]
        in_d = len(in_edges.get(b, ()))
        out_d = len(out_edges.get(b, ()))
        bundle_records.append((
            bundle_id,
            label,
            is_redacted,
            cat_clean,
            subcat_clean,
            size,
            tier,
            domain,
            hop,
            direct_parent_counts[b],
            direct_child_counts[b],
            in_d,
            out_d,
        ))
        tier_counts[tier] += 1
        tier_bytes[tier] += size
        if tier == 'unattributed_orphan':
            orphan_by_category[cat_clean] += 1

    edge_records = sorted(
        (
            redact_bundle(bundle)[0],
            redact_bundle(related)[0],
            relation,
            source_tier,
            redact_domain(source_domain),
        )
        for bundle, related, relation, source_tier, source_domain in raw_edges
    )

    tier_rows = [
        (tier, TIER_RANKS[tier], tier_counts[tier], tier_bytes[tier])
        for tier in TIERS
    ]

    dag_tiers = (
        'dep_of_attributed_unique',
        'dep_of_attributed_same_domain',
        'dep_of_attributed_shared',
        'transitive_dep_of_attributed',
        'depends_on_attributed',
    )
    direct_attributed = tier_counts['direct_master_join']
    template_new = tier_counts['resource_path_template']
    dag_attributed = sum(tier_counts[t] for t in dag_tiers)
    total_with_dag = direct_attributed + template_new + dag_attributed
    max_hop = max((h for h in hop_of.values() if h is not None), default=0)

    stats = {
        'total_bundles': len(all_bundles),
        'total_bytes': sum(manifest[b][2] for b in all_bundles),
        'dependency_edges': len(edge_set),
        'attribution_edges': len(edge_records),
        'required_by_edges': sum(1 for e in edge_records if e[2] == 'required_by'),
        'requires_edges': sum(1 for e in edge_records if e[2] == 'requires'),
        'direct_attributed': direct_attributed,
        'template_attributed': len(rp_set & all_set),
        'template_new_attributed': template_new,
        'direct_plus_template': direct_attributed + template_new,
        'dag_attributed': dag_attributed,
        'total_with_dag': total_with_dag,
        'max_hop_distance': max_hop,
        'unattributed_orphans': tier_counts['unattributed_orphan'],
        'orphan_by_category': {k: orphan_by_category[k] for k in sorted(orphan_by_category)},
        'tiers': {
            tier: {
                'rank': TIER_RANKS[tier],
                'bundle_count': tier_counts[tier],
                'total_bytes': tier_bytes[tier],
            }
            for tier in TIERS
        },
        'redactions': {
            'bundles': len(bundle_map),
            'categories': len(cat_map),
            'subcategories': len(subcat_map),
            'domains': len(domain_map),
            'total_distinct': len(bundle_map) + len(cat_map) + len(subcat_map) + len(domain_map),
            'bundle_reasons': {k: redacted_reason_counts[k] for k in sorted(redacted_reason_counts)},
        },
        'domain_rule': DOMAIN_RULE,
    }
    return bundle_records, edge_records, tier_rows, stats


def scan_json_value(value, usernames, location):
    if isinstance(value, dict):
        for key, child in value.items():
            require_clean(key, usernames, f'{location} key')
            scan_json_value(child, usernames, location)
    elif isinstance(value, list):
        for child in value:
            scan_json_value(child, usernames, location)
    elif isinstance(value, str):
        require_clean(value, usernames, location)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError(f'Unexpected JSON type in {location}: {type(value).__name__}')


def scan_privacy(stage, usernames):
    """Validate every SQLite text cell, CSV cell, and JSON key/value before publishing."""
    stage = Path(stage)
    with closing(readonly(stage / DB_NAME)) as db:
        for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
            quoted = '"' + table.replace('"', '""') + '"'
            for row in db.execute(f'SELECT * FROM {quoted}'):
                for cell in row:
                    if isinstance(cell, str):
                        require_clean(cell, usernames, table)
            if table == 'provenance':
                for (summary_text,) in db.execute('SELECT summary_json FROM provenance'):
                    scan_json_value(json.loads(summary_text), usernames, 'provenance.summary_json')

    with (stage / CSV_NAME).open(encoding='utf-8', newline='') as handle:
        for row in csv.reader(handle):
            for cell in row:
                require_clean(cell, usernames, CSV_NAME)

    summary_data = json.loads((stage / SUMMARY_NAME).read_text(encoding='utf-8'))
    scan_json_value(summary_data, usernames, SUMMARY_NAME)


def verify_staged(stage, expected_bundles, expected_edges):
    stage = Path(stage)
    with closing(readonly(stage / DB_NAME)) as db:
        db.execute('PRAGMA foreign_keys = ON')
        require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'integrity_check')
        require(db.execute('PRAGMA foreign_key_check').fetchall() == [], 'foreign_key_check')
        bundle_count, = db.execute('SELECT COUNT(*) FROM bundle_attribution').fetchone()
        tier_sum, = db.execute('SELECT SUM(bundle_count) FROM tier_summary').fetchone()
        edge_count, = db.execute('SELECT COUNT(*) FROM attribution_edges').fetchone()
        prov_rows = db.execute('SELECT total_bundles, dependency_edges FROM provenance').fetchall()
        require(bundle_count == tier_sum == expected_bundles, 'bundle partition count')
        require(edge_count == expected_edges, 'attribution_edges count')
        require(len(prov_rows) == 1 and prov_rows[0][0] == expected_bundles, 'provenance row')

    with (stage / CSV_NAME).open(encoding='utf-8', newline='') as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        require(tuple(header or ()) == CSV_COLUMNS, 'CSV header')
        csv_rows = sum(1 for _ in reader)
        require(csv_rows == expected_bundles, 'CSV row count')


def read_inputs(code_path, recovery_dir, disgaea_db_path, verify_pins=True):
    code_path = Path(code_path)
    recovery_dir = Path(recovery_dir)
    disgaea_db_path = Path(disgaea_db_path)

    code = json.loads(code_path.read_text(encoding='utf-8'))
    catalog = code['dmm_catalog']
    metadata = code['dmm_metadata_sha256']
    version = code['version']
    if verify_pins:
        require(version == VERSION, 'code.json version')
        require(catalog == CATALOG_464, 'code.json dmm_catalog')
        require(metadata == METADATA_464, 'code.json dmm_metadata_sha256')

    with ExitStack() as stack:
        manifest_db = stack.enter_context(closing(readonly(recovery_dir / 'images_and_manifest.sqlite3')))
        rp_db = stack.enter_context(closing(readonly(recovery_dir / 'resource_paths.sqlite3')))
        audio_db = stack.enter_context(closing(readonly(recovery_dir / 'audio_video.sqlite3')))
        prefabs_db = stack.enter_context(closing(readonly(recovery_dir / 'prefabs.sqlite3')))
        static_db = stack.enter_context(closing(readonly(recovery_dir / 'static_assets.sqlite3')))
        disgaea_db = stack.enter_context(closing(readonly(disgaea_db_path)))

        for name, db in (
            ('images_and_manifest', manifest_db),
            ('audio_video', audio_db),
            ('static_assets', static_db),
        ):
            require(
                db.execute('SELECT catalog, version FROM source').fetchall() == [(catalog, version)],
                f'{name} source pin',
            )
        require(
            rp_db.execute('SELECT catalog, metadata, version FROM source').fetchall()
            == [(catalog, metadata, version)],
            'resource_paths source pin',
        )
        require(
            prefabs_db.execute('SELECT catalog, metadata FROM source').fetchall() == [(catalog, metadata)],
            'prefabs source pin',
        )
        disgaea_meta = dict(disgaea_db.execute('SELECT key, value FROM metadata'))
        require(disgaea_meta.get('version') == version, 'disgaea.sqlite3 version pin')

        manifest_rows = manifest_db.execute(
            'SELECT bundle, category, subcategory, size, primary_table FROM manifest ORDER BY bundle'
        ).fetchall()
        resources = {
            path for (path,) in disgaea_db.execute('SELECT path FROM resources ORDER BY path')
        }
        manifest_bundles = {row[0] for row in manifest_rows}
        require(resources == manifest_bundles, 'manifest vs disgaea resources bundle set')

        dep_edges = disgaea_db.execute(
            'SELECT bundle, dependency FROM dependencies ORDER BY bundle, dependency'
        ).fetchall()
        rp_bundles = {
            b for (b,) in rp_db.execute('SELECT DISTINCT bundle FROM bundle_matches ORDER BY bundle')
        }
        audio_sheet_bundles = {
            p
            for acb, awb in audio_db.execute(
                "SELECT acb_path, awb_path FROM sheets WHERE source_kind = 'bundle' ORDER BY sheet_id"
            )
            for p in (acb, awb)
            if p is not None
        }
        audio_sheet_count, = audio_db.execute(
            "SELECT COUNT(*) FROM sheets WHERE source_kind = 'bundle'"
        ).fetchone()
        prefab_bundles = {
            b for (b,) in prefabs_db.execute('SELECT bundle FROM bundles ORDER BY bundle')
        }
        static_indexed_count, = static_db.execute('SELECT COUNT(*) FROM bundles').fetchone()

        if verify_pins:
            require(len(manifest_rows) == EXPECTED_BUNDLES, 'manifest count')
            require(
                sum(1 for row in manifest_rows if row[4] is not None) == EXPECTED_DIRECT,
                'direct_master_join count',
            )
            require(len(rp_bundles) == EXPECTED_TEMPLATE_DISTINCT, 'resource_paths distinct count')
            require(len(dep_edges) == EXPECTED_DEPS, 'dependencies edge count')
            require(audio_sheet_count == EXPECTED_AUDIO_SHEETS, 'audio bundle sheet count')
            require(len(prefab_bundles) == EXPECTED_PREFAB_BUNDLES, 'prefabs bundles count')

    return {
        'catalog': catalog,
        'version': version,
        'manifest_rows': manifest_rows,
        'rp_bundles': rp_bundles,
        'dep_edges': dep_edges,
        'audio_sheet_bundles': audio_sheet_bundles,
        'audio_sheet_count': audio_sheet_count,
        'prefab_bundles': prefab_bundles,
        'static_indexed_count': static_indexed_count,
    }


def write_outputs(stage, catalog, version, bundle_records, edge_records, tier_rows, summary):
    stage = Path(stage)
    summary_compact = json.dumps(summary, sort_keys=True, separators=(',', ':'))
    summary_pretty = json.dumps(summary, sort_keys=True, indent=2) + '\n'

    db_path = stage / DB_NAME
    with closing(sqlite3.connect(db_path)) as db:
        db.execute('PRAGMA page_size = 4096')
        db.execute('PRAGMA journal_mode = DELETE')
        db.execute('PRAGMA foreign_keys = ON')
        db.executescript(SCHEMA)
        db.executemany(
            'INSERT INTO tier_summary(tier, rank, bundle_count, total_bytes) VALUES(?, ?, ?, ?)',
            tier_rows,
        )
        db.executemany(
            'INSERT INTO bundle_attribution('
            'bundle_id, bundle_label, bundle_redacted, category, subcategory, size, '
            'primary_tier, primary_domain, hop_distance, direct_parent_attr_count, '
            'direct_child_attr_count, in_deps, out_deps'
            ') VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            bundle_records,
        )
        db.executemany(
            'INSERT INTO attribution_edges('
            'bundle, related_bundle, relation, source_tier, source_domain'
            ') VALUES(?, ?, ?, ?, ?)',
            edge_records,
        )
        db.execute(
            'INSERT INTO provenance('
            'catalog_sha256, version, total_bundles, dependency_edges, '
            'direct_attributed, template_attributed, total_with_dag, '
            'unattributed_orphans, summary_json'
            ') VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                catalog,
                version,
                summary['total_bundles'],
                summary['dependency_edges'],
                summary['direct_attributed'],
                summary['template_attributed'],
                summary['total_with_dag'],
                summary['unattributed_orphans'],
                summary_compact,
            ),
        )
        db.commit()

    csv_path = stage / CSV_NAME
    with csv_path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle, lineterminator='\n')
        writer.writerow(CSV_COLUMNS)
        for row in bundle_records:
            writer.writerow(['' if value is None else value for value in row])

    (stage / SUMMARY_NAME).write_text(summary_pretty, encoding='utf-8', newline='\n')


def build(
    out=DEFAULT_RECOVERY,
    *,
    code_path=DEFAULT_CODE_JSON,
    recovery_dir=DEFAULT_RECOVERY,
    disgaea_db_path=DEFAULT_DISGAEA_DB,
    usernames=None,
    verify_pins=True,
):
    """Build bundle_attribution.{sqlite3,csv} and summary JSON atomically."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    usernames = local_usernames() if usernames is None else tuple(sorted(set(usernames) - {'', None}))

    data = read_inputs(code_path, recovery_dir, disgaea_db_path, verify_pins=verify_pins)
    bundle_records, edge_records, tier_rows, summary = classify_bundles(
        data['manifest_rows'],
        data['rp_bundles'],
        data['dep_edges'],
        data['audio_sheet_bundles'],
        data['prefab_bundles'],
        usernames=usernames,
    )
    if verify_pins:
        require(summary['template_new_attributed'] == EXPECTED_TEMPLATE_NEW, 'template_new_attributed')
        require(
            summary['total_bundles'] == sum(row[2] for row in tier_rows) == EXPECTED_BUNDLES,
            'tier partition sum',
        )

    summary['catalog'] = data['catalog']
    summary['version'] = data['version']
    summary['audio_bundle_sheets'] = data['audio_sheet_count']
    summary['audio_sheet_bundles'] = len(data['audio_sheet_bundles'])
    summary['prefab_indexed_bundles'] = len(data['prefab_bundles'])
    summary['static_indexed_bundles'] = data['static_indexed_count']
    summary['errors'] = []

    with TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        write_outputs(stage, data['catalog'], data['version'], bundle_records, edge_records, tier_rows, summary)
        verify_staged(stage, summary['total_bundles'], summary['attribution_edges'])
        scan_privacy(stage, usernames)
        staged_pairs = [
            (stage / DB_NAME, out / DB_NAME),
            (stage / CSV_NAME, out / CSV_NAME),
            (stage / SUMMARY_NAME, out / SUMMARY_NAME),
        ]
        publish_atomic_set(staged_pairs)

    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=DEFAULT_RECOVERY)
    args = parser.parse_args()
    summary = build(out=args.out)
    db_path = args.out / DB_NAME
    summary_out = {
        'db': str(db_path.name),
        'db_bytes': db_path.stat().st_size,
        'db_sha256': file_sha256(db_path),
        'csv_sha256': file_sha256(args.out / CSV_NAME),
        'total_bundles': summary['total_bundles'],
        'dependency_edges': summary['dependency_edges'],
        'attribution_edges': summary['attribution_edges'],
        'direct_attributed': summary['direct_attributed'],
        'template_attributed': summary['template_attributed'],
        'template_new_attributed': summary['template_new_attributed'],
        'total_with_dag': summary['total_with_dag'],
        'unattributed_orphans': summary['unattributed_orphans'],
        'redactions': summary['redactions'],
        'tiers': {k: v['bundle_count'] for k, v in summary['tiers'].items()},
    }
    print(json.dumps(summary_out, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
