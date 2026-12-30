"""Exhaustive read-only images/ audit and full 57,040-bundle semantic manifest."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
import csv
import gc
import json
from multiprocessing import Pool
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time

import UnityPy

from asset_index import DEFAULT_CACHE, DEST, OUT, ROOT
from metadata_extract import EXCLUDED, SENSITIVE
from recover_audio_video import assert_no_private_paths, assert_no_private_paths_obj
from recover_media_and_ui import (
    publish_atomic_set,
    readonly,
    sprite_row,
    verify_catalog,
)
from snapshot import CATALOG, catalog_from, sha
from unity_code import qualified


OUT_DB = DEST / 'images_and_manifest.sqlite3'
OUT_CSV = DEST / 'bundle_manifest.csv'
OUT_SUMMARY = DEST / 'images_manifest_summary.json'
DEFAULT_DISGAEA_DB = Path('.local/database/disgaea.sqlite3')
DEFAULT_STRINGS = OUT / 'extracted' / 'strings_categorized.json'

EXPECTED_VERSION = '4.6.4'
BATCH_SIZE = 200

MANIFEST_CSV_HEADER = (
    'bundle',
    'category',
    'subcategory',
    'size',
    'digest',
    'objects',
    'sprite_count',
    'texture_count',
    'monobehaviour_count',
    'script_count',
    'out_deps',
    'in_deps',
    'code_literal',
    'primary_table',
    'primary_id',
    'link_count',
    'audited_by',
)

SCHEMA = """
CREATE TABLE source(
    catalog TEXT NOT NULL,
    version TEXT NOT NULL
);
CREATE TABLE image_sprites(
    bundle TEXT NOT NULL,
    path_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    rect_x REAL NOT NULL,
    rect_y REAL NOT NULL,
    rect_w REAL NOT NULL,
    rect_h REAL NOT NULL,
    pivot_x REAL NOT NULL,
    pivot_y REAL NOT NULL,
    border_l REAL NOT NULL,
    border_b REAL NOT NULL,
    border_r REAL NOT NULL,
    border_t REAL NOT NULL,
    pixels_to_units REAL NOT NULL,
    texture_file_id INTEGER NOT NULL,
    texture_path_id INTEGER NOT NULL,
    is_polygon INTEGER NOT NULL,
    extrude INTEGER NOT NULL,
    atlas_tag_count INTEGER NOT NULL,
    has_sprite_atlas INTEGER NOT NULL,
    PRIMARY KEY(bundle, path_id)
);
CREATE TABLE image_textures(
    bundle TEXT NOT NULL,
    path_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    format INTEGER NOT NULL,
    PRIMARY KEY(bundle, path_id)
);
CREATE TABLE image_scripts(
    bundle TEXT NOT NULL,
    assembly TEXT NOT NULL,
    class TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY(bundle, assembly, class)
);
CREATE TABLE manifest(
    bundle TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    subcategory TEXT NOT NULL,
    size INTEGER NOT NULL,
    digest TEXT NOT NULL,
    objects INTEGER NOT NULL,
    sprite_count INTEGER NOT NULL,
    texture_count INTEGER NOT NULL,
    monobehaviour_count INTEGER NOT NULL,
    script_count INTEGER NOT NULL,
    out_deps INTEGER NOT NULL,
    in_deps INTEGER NOT NULL,
    code_literal INTEGER NOT NULL,
    primary_table TEXT,
    primary_id TEXT,
    link_count INTEGER NOT NULL,
    audited_by TEXT NOT NULL
);
CREATE TABLE bundle_entities(
    bundle TEXT NOT NULL,
    entity_table TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    match_rule TEXT NOT NULL,
    PRIMARY KEY(bundle, entity_table, entity_id, match_rule)
);
"""

_ATLAS_CHARA_RE = re.compile(r'^(?:front|back)([0-9]+)$')
_COMMAND_PREFAB_RE = re.compile(r'^command([0-9]+)$')
_BGM_SUFFIX_RE = re.compile(r'^(.+)_(?:acb|awb)$')
_DIGIT_RE = re.compile(r'^[0-9]+$')


def validate_text_value(text: str, label: str, *, check_sensitive: bool = False) -> None:
    """Enforce privacy path/username checks plus EXCLUDED (and optional SENSITIVE) filtering."""
    assert_no_private_paths(text, label)
    if EXCLUDED.search(text):
        raise ValueError(f'EXCLUDED token detected in {label}')
    if check_sensitive and SENSITIVE.search(text):
        raise ValueError(f'SENSITIVE token detected in {label}')


def validate_obj_privacy(obj, label: str, *, check_sensitive: bool = False) -> None:
    """Recursively validate all string values inside a JSON-like structure."""
    assert_no_private_paths_obj(obj, label)
    if isinstance(obj, str):
        validate_text_value(obj, label, check_sensitive=check_sensitive)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            validate_obj_privacy(k, label, check_sensitive=check_sensitive)
            validate_obj_privacy(v, label, check_sensitive=check_sensitive)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            validate_obj_privacy(item, label, check_sensitive=check_sensitive)


def safe_bundle_path(name: str, root: Path = ROOT) -> Path:
    """Resolve a bundle path strictly inside root, rejecting traversal and symlinks."""
    if not name or name.startswith(('/', '\\')) or ':' in name:
        raise ValueError(f'Unsafe bundle path: {name}')
    parts = Path(name).parts
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError(f'Path traversal in bundle name: {name}')
    root_resolved = root.resolve()
    cur = root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f'Symlink bundle path rejected: {name}')
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f'Unsafe bundle path outside root: {name}')
    if not resolved.is_file():
        raise FileNotFoundError(f'Missing bundle file: {name}')
    return resolved


def load_verified_bundle(name: str, digest: str, root: Path = ROOT):
    """Verify path containment, UnityFS magic, and SHA-256 digest before UnityPy.load."""
    path = safe_bundle_path(name, root=root)
    raw = path.read_bytes()
    if not raw.startswith(b'UnityFS\0'):
        raise ValueError(f'Not UnityFS: {name}')
    if sha(raw) != digest:
        raise ValueError(f'Bundle digest mismatch: {name}')
    return UnityPy.load(raw)


def image_sprite_row(bundle: str, path_id: int, d: dict) -> tuple:
    """Extract Sprite geometry row matching recover_media_and_ui.sprite_row plus extended fields."""
    base = sprite_row(bundle, path_id, d)
    is_polygon = int(bool(d.get('m_IsPolygon', False)))
    extrude = int(d.get('m_Extrude', 0))
    atlas_tags = d.get('m_AtlasTags') or ()
    sprite_atlas = d.get('m_SpriteAtlas') or {}
    has_sprite_atlas = int(int(sprite_atlas.get('m_PathID', 0)) != 0)
    return (*base, is_polygon, extrude, len(atlas_tags), has_sprite_atlas)


def extract_image_bundle(job: tuple) -> dict:
    """Extract Sprite, Texture2D (header only, no pixel decode), and MonoScript/MonoBehaviour rows."""
    name, digest, expected_counts, root_str = job
    root = Path(root_str)
    sprites = []
    textures = []
    scripts_by_id = {}
    behaviours = Counter()
    seen = Counter()

    env = load_verified_bundle(name, digest, root=root)
    for obj in env.objects:
        kind = obj.type.name
        seen[kind] += 1
        if kind == 'Sprite':
            d = obj.read_typetree(check_read=True)
            sprites.append(image_sprite_row(name, obj.path_id, d))
        elif kind == 'Texture2D':
            # Read header metadata ONLY; NEVER access .image (no pixel decode/export).
            tex = obj.read()
            textures.append((
                name,
                obj.path_id,
                str(tex.m_Name),
                int(tex.m_Width),
                int(tex.m_Height),
                int(tex.m_TextureFormat),
            ))
        elif kind == 'MonoScript':
            d = obj.read_typetree(check_read=True)
            assembly = d['m_AssemblyName'].removesuffix('.dll')
            cls = qualified(d['m_Namespace'], d['m_ClassName'])
            scripts_by_id[obj.path_id] = (assembly, cls)
        elif kind == 'MonoBehaviour':
            ref = obj.parse_monobehaviour_head().m_Script
            behaviours[(ref.m_FileID, ref.m_PathID)] += 1

    script_counts = Counter()
    game_scripts = 0
    unresolved_behaviours = 0
    for (file_id, script_id), count in behaviours.items():
        if file_id == 0 and script_id in scripts_by_id:
            assembly, cls = scripts_by_id[script_id]
            if assembly == 'Assembly-CSharp':
                game_scripts += count
            if EXCLUDED.search(assembly) or EXCLUDED.search(cls):
                continue
            if SENSITIVE.search(assembly) or SENSITIVE.search(cls):
                continue
            script_counts[(assembly, cls)] += count
        else:
            unresolved_behaviours += count

    image_scripts = [
        (name, assembly, cls, count)
        for (assembly, cls), count in sorted(script_counts.items())
    ]

    count_mismatch = None
    if dict(seen) != expected_counts:
        count_mismatch = f'Object counts mismatch for {name}'

    return {
        'bundle': name,
        'sprites': sprites,
        'textures': textures,
        'scripts': image_scripts,
        'game_scripts': game_scripts,
        'monobehaviours': seen.get('MonoBehaviour', 0),
        'unresolved_behaviours': unresolved_behaviours,
        'count_mismatch': count_mismatch,
    }


def _extract_batch(jobs: list[tuple]) -> list[dict]:
    results = []
    for idx, job in enumerate(jobs, 1):
        results.append(extract_image_bundle(job))
        if idx % BATCH_SIZE == 0:
            gc.collect()
    gc.collect()
    return results


def check_texture_parity(
    actual_textures: list[tuple],
    expected_textures: dict[tuple[str, int], tuple[str, int, int, int]],
) -> tuple[int, list[str]]:
    """Verify exact 1:1 parity of (bundle, path_id, name, width, height, format) against assets.sqlite3."""
    actual_map = {}
    errors = []
    mismatches = 0
    for bundle, path_id, name, width, height, fmt in actual_textures:
        key = (bundle, path_id)
        if key in actual_map:
            mismatches += 1
            errors.append(f'Duplicate texture key: {bundle}#{path_id}')
        actual_map[key] = (name, width, height, fmt)

    for key, exp_val in expected_textures.items():
        if key not in actual_map:
            mismatches += 1
            errors.append(f'Missing texture in scan: {key[0]}#{key[1]}')
        elif actual_map[key] != exp_val:
            mismatches += 1
            errors.append(
                f'Texture metadata mismatch for {key[0]}#{key[1]}: '
                f'got {actual_map[key]!r}, expected {exp_val!r}'
            )
    for key in actual_map:
        if key not in expected_textures:
            mismatches += 1
            errors.append(f'Extra texture in scan: {key[0]}#{key[1]}')
    return mismatches, errors


def load_master_lookups(disgaea_db: sqlite3.Connection) -> dict:
    """Load exact lookup sets/maps from read-only disgaea.sqlite3 for deterministic linkage."""
    all_tables = {
        row[0]
        for row in disgaea_db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }

    def id_set(table: str) -> set[int]:
        if table not in all_tables:
            return set()
        return {
            int(row[0])
            for row in disgaea_db.execute(f'SELECT id FROM "{table}" WHERE id IS NOT NULL')
        }

    def col_int_set(table: str, col: str) -> set[int]:
        if table not in all_tables:
            return set()
        return {
            int(row[0])
            for row in disgaea_db.execute(f'SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL')
        }

    def col_str_set(table: str, col: str) -> set[str]:
        if table not in all_tables:
            return set()
        return {
            str(row[0]).strip().lower()
            for row in disgaea_db.execute(
                f'SELECT DISTINCT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL AND "{col}" != ""'
            )
        }

    def resource_to_ids(table: str, col: str) -> dict[str, list[int]]:
        if table not in all_tables:
            return {}
        mapping = defaultdict(list)
        for row_id, val in disgaea_db.execute(
            f'SELECT id, "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL AND "{col}" != ""'
        ):
            key = str(val).strip().lower()
            if key:
                mapping[key].append(int(row_id))
        return {k: sorted(set(v)) for k, v in mapping.items()}

    out_deps = Counter()
    in_deps = Counter()
    if 'dependencies' in all_tables:
        for bundle, dep in disgaea_db.execute('SELECT bundle, dependency FROM dependencies'):
            out_deps[bundle] += 1
            in_deps[dep] += 1

    return {
        'tables': all_tables,
        'out_deps': out_deps,
        'in_deps': in_deps,
        'm_character_ids': id_set('m_character'),
        'm_command_ids': id_set('m_command'),
        'm_command_resource_ids': col_int_set('m_command', 'resource_id') - {0},
        'm_item_icons': col_int_set('m_item', 'icon_no'),
        'm_equipment_icons': col_int_set('m_equipment', 'icon_no'),
        'm_weapon_ids': id_set('m_weapon'),
        'm_weapon_icons': col_int_set('m_weapon', 'icon_no'),
        'm_memory_ids': id_set('m_memory'),
        'm_award_ids': id_set('m_award'),
        'm_award_frames': resource_to_ids('m_award', 'frame_resource'),
        'm_event_ids': id_set('m_event'),
        'm_event_resources': resource_to_ids('m_event', 'resource_name'),
        'm_gacha_ids': id_set('m_gacha'),
        'm_gacha_resources': resource_to_ids('m_gacha', 'resource_name'),
        'm_stage_bg_ids': col_int_set('m_stage', 'bg_id'),
        'm_area_bg_ids': col_int_set('m_area', 'bg_id'),
        'm_tower_bg_ids': col_int_set('m_tower', 'bg_id'),
        'm_storytalk_bg_ids': col_int_set('m_storytalk', 'bg_id'),
        'm_characterstorytalk_bg_ids': col_int_set('m_characterstorytalk', 'bg_id'),
        'm_story_ids': id_set('m_story'),
        'm_stage_bgm': col_str_set('m_stage', 'bgm'),
        'm_stage_boss_bgm': col_str_set('m_stage', 'boss_bgm'),
        'm_tower_bgm': col_str_set('m_tower', 'bgm'),
        'm_tower_boss_bgm': col_str_set('m_tower', 'boss_bgm'),
    }


def load_code_literal_bundles(strings_path: Path, bundle_set: set[str]) -> set[str]:
    """Match normalized asset_paths literals from strings_categorized.json against bundle names."""
    if not strings_path.is_file():
        return set()
    data = json.loads(strings_path.read_text(encoding='utf-8'))
    matched = set()
    suffixes = ('.asset', '.prefab', '.png', '.jpg', '.ab', '.bundle')
    for raw_lit in data.get('asset_paths', ()):
        if not isinstance(raw_lit, str):
            continue
        if EXCLUDED.search(raw_lit) or SENSITIVE.search(raw_lit):
            continue
        norm = raw_lit.strip().lower().replace('\\', '/')
        if norm.startswith('assets/assetbundles/'):
            norm = norm[len('assets/assetbundles/'):]
        elif norm.startswith('assetbundles/'):
            norm = norm[len('assetbundles/'):]
        for suf in suffixes:
            if norm.endswith(suf):
                norm = norm[:-len(suf)]
                break
        if norm in bundle_set:
            matched.add(norm)
    return matched


def link_bundle_entities(bundle: str, lookups: dict) -> list[tuple[str, str, str]]:
    """Return deterministic, verified (entity_table, entity_id, match_rule) links for a bundle."""
    links: list[tuple[str, str, str]] = []
    parts = bundle.split('/')
    if len(parts) < 2:
        return links

    def add(table: str, entity_id: str | int, rule: str) -> None:
        item = (table, str(entity_id), rule)
        if item not in links:
            links.append(item)

    # 1. masters/<name> -> exact m_<name> table
    if parts[0] == 'masters' and len(parts) == 2:
        table_name = f'm_{parts[1]}'
        if table_name in lookups['tables']:
            add(table_name, parts[1], 'master_table')
        return links

    # 2. Character links
    if parts[0] == 'images' and parts[1] == 'chara' and len(parts) >= 3:
        last = parts[-1]
        if _DIGIT_RE.match(last):
            cid = int(last)
            if cid in lookups['m_character_ids']:
                add('m_character', cid, 'images_chara_id')
        return links

    if (
        len(parts) == 5
        and parts[0] == 'atlas'
        and parts[1] == 'chara'
        and parts[2] == 'battle'
    ):
        m = _ATLAS_CHARA_RE.match(parts[4])
        if m:
            cid = int(m.group(1))
            if cid in lookups['m_character_ids']:
                add('m_character', cid, 'atlas_chara_battle_id')
        return links

    if parts[0] == 'prefabs' and parts[1] == 'characters' and len(parts) == 3:
        if _DIGIT_RE.match(parts[2]):
            cid = int(parts[2])
            if cid in lookups['m_character_ids']:
                add('m_character', cid, 'prefabs_characters_id')
        return links

    if (
        len(parts) >= 5
        and parts[0] == 'sounds'
        and parts[1] == 'voice'
        and parts[2] == 'battle'
    ):
        if _DIGIT_RE.match(parts[3]):
            cid = int(parts[3])
            if cid in lookups['m_character_ids']:
                add('m_character', cid, 'sounds_voice_battle_id')
        return links

    # 3. Command prefab links
    if (
        len(parts) == 5
        and parts[0] == 'prefabs'
        and parts[1] == 'effect'
        and parts[2] == 'command'
        and parts[3] in ('front', 'back')
    ):
        m = _COMMAND_PREFAB_RE.match(parts[4])
        if m:
            cmd_id = int(m.group(1))
            if cmd_id in lookups['m_command_ids']:
                add('m_command', cmd_id, 'prefabs_command_id')
            if cmd_id in lookups['m_command_resource_ids']:
                add('m_command', cmd_id, 'prefabs_command_resource_id')
        return links

    # 4. Item icon links
    if parts[0] == 'images' and parts[1] == 'item_icon' and len(parts) >= 3:
        last = parts[-1]
        if _DIGIT_RE.match(last):
            val = int(last)
            if val in lookups['m_item_icons']:
                add('m_item', val, 'item_icon_no')
        return links

    # 5. Equipment icon links
    if parts[0] == 'images' and parts[1] == 'equipment_icon' and len(parts) == 3:
        if _DIGIT_RE.match(parts[2]):
            val = int(parts[2])
            if val in lookups['m_equipment_icons']:
                add('m_equipment', val, 'equipment_icon_no')
            if val in lookups['m_weapon_icons']:
                add('m_weapon', val, 'weapon_icon_no')
        return links

    # 6. Weapon atlas links
    if parts[0] == 'atlas' and parts[1] == 'weapon' and len(parts) == 4:
        if _DIGIT_RE.match(parts[3]):
            val = int(parts[3])
            if val in lookups['m_weapon_ids']:
                add('m_weapon', val, 'atlas_weapon_id')
            elif val in lookups['m_weapon_icons']:
                add('m_weapon', val, 'atlas_weapon_icon_no')
        return links

    # 7. Memory links
    if parts[0] in ('images', 'prefabs') and parts[1] == 'memory' and len(parts) >= 3:
        last = parts[-1]
        if _DIGIT_RE.match(last):
            mid = int(last)
            if mid in lookups['m_memory_ids']:
                add('m_memory', mid, f'{parts[0]}_memory_id')
        return links

    # 8. Award links
    if parts[0] == 'images' and parts[1] == 'award' and len(parts) >= 3:
        if len(parts) == 4 and parts[2] == 'frame':
            key = parts[3].lower()
            if key in lookups['m_award_frames']:
                for aid in lookups['m_award_frames'][key]:
                    add('m_award', aid, 'award_frame_resource')
            elif _DIGIT_RE.match(parts[3]) and int(parts[3]) in lookups['m_award_ids']:
                add('m_award', int(parts[3]), 'award_id')
        elif len(parts) == 3:
            key = parts[2].lower()
            if _DIGIT_RE.match(parts[2]) and int(parts[2]) in lookups['m_award_ids']:
                add('m_award', int(parts[2]), 'award_id')
            elif key in lookups['m_award_frames']:
                for aid in lookups['m_award_frames'][key]:
                    add('m_award', aid, 'award_frame_resource')
        return links

    # 9. Event links
    event_image = parts[0] == 'images' and parts[1] == 'event'
    event_prefab = parts[0] == 'prefabs' and parts[1] in ('story_event', 'raid_event')
    if len(parts) >= 3 and (event_image or event_prefab):
        if event_image and parts[2] == 'banner':
            if len(parts) == 4 and _DIGIT_RE.match(parts[3]):
                eid = int(parts[3])
                if eid in lookups['m_event_ids']:
                    add('m_event', eid, 'event_id')
            return links

        # Numeric resource names identify division battles only in their resource directory.
        for index, seg in enumerate(parts[2:], start=2):
            if seg.isdecimal() and not (
                event_image and parts[2] == 'division_battle' and index == 3 and _DIGIT_RE.match(seg)
            ):
                continue
            for eid in lookups['m_event_resources'].get(seg.lower(), ()):
                add('m_event', eid, f'{parts[1]}_resource_name')
        return links

    # 10. Gacha links
    if parts[0] in ('images', 'prefabs') and parts[1] == 'gacha' and len(parts) >= 3:
        if parts[0] == 'images' and parts[2] in ('keyvisual', 'top_banner'):
            if len(parts) == 4 and _DIGIT_RE.match(parts[3]):
                gid = int(parts[3])
                if gid in lookups['m_gacha_ids']:
                    add('m_gacha', gid, 'images_gacha_id')
            return links
        # Many resource names are six-digit strings. Preserve exact spelling and leading zeros.
        for seg in parts[2:]:
            for gid in lookups['m_gacha_resources'].get(seg.lower(), ()):
                add('m_gacha', gid, f'{parts[0]}_gacha_resource_name')
        return links

    # 11. Background links (images/bg/<id>, images/story_bg/<id>)
    if parts[0] == 'images' and parts[1] in ('bg', 'story_bg') and len(parts) == 3:
        if _DIGIT_RE.match(parts[2]):
            bg_id = int(parts[2])
            if bg_id in lookups['m_stage_bg_ids']:
                add('m_stage', bg_id, 'stage_bg_id')
            if bg_id in lookups['m_area_bg_ids']:
                add('m_area', bg_id, 'area_bg_id')
            if bg_id in lookups['m_tower_bg_ids']:
                add('m_tower', bg_id, 'tower_bg_id')
            if parts[1] == 'story_bg':
                if bg_id in lookups['m_storytalk_bg_ids']:
                    add('m_storytalk', bg_id, 'storytalk_bg_id')
                if bg_id in lookups['m_characterstorytalk_bg_ids']:
                    add('m_characterstorytalk', bg_id, 'characterstorytalk_bg_id')
        return links

    # 12. Story prefab links
    if parts[0] == 'prefabs' and parts[1] == 'story' and len(parts) == 3:
        if _DIGIT_RE.match(parts[2]):
            sid = int(parts[2])
            if sid in lookups['m_story_ids']:
                add('m_story', sid, 'prefabs_story_id')
        return links

    # 13. BGM links (sounds/bgm/<name>_(acb|awb))
    if parts[0] == 'sounds' and parts[1] == 'bgm' and len(parts) == 3:
        m = _BGM_SUFFIX_RE.match(parts[2])
        if m:
            bgm_name = m.group(1).lower()
            if bgm_name in lookups['m_stage_bgm']:
                add('m_stage', bgm_name, 'stage_bgm')
            if bgm_name in lookups['m_stage_boss_bgm']:
                add('m_stage', bgm_name, 'stage_boss_bgm')
            if bgm_name in lookups['m_tower_bgm']:
                add('m_tower', bgm_name, 'tower_bgm')
            if bgm_name in lookups['m_tower_boss_bgm']:
                add('m_tower', bgm_name, 'tower_boss_bgm')
        return links

    return links


def load_audit_coverage(dest_dir: Path) -> dict[str, set[str]]:
    """Read covered bundle sets from sibling recovery databases and verified DataLists."""
    coverage: dict[str, set[str]] = {}
    simple_dbs = (
        ('atlases', 'atlases.sqlite3'),
        ('prefabs', 'prefabs.sqlite3'),
        ('audio_video', 'audio_video.sqlite3'),
        ('static_assets', 'static_assets.sqlite3'),
        ('ui_programs', 'ui_programs.sqlite3'),
    )
    for label, filename in simple_dbs:
        path = dest_dir / filename
        if not path.is_file():
            coverage[label] = set()
            continue
        with closing(readonly(path)) as db:
            coverage[label] = {row[0] for row in db.execute('SELECT bundle FROM bundles')}

    bp_path = dest_dir / 'battle_programs.sqlite3'
    if bp_path.is_file():
        with closing(readonly(bp_path)) as db:
            covered = {row[0] for row in db.execute('SELECT DISTINCT bundle FROM machines')}
            covered.update(row[0] for row in db.execute('SELECT DISTINCT bundle FROM clips'))
            coverage['battle_programs'] = covered
    else:
        coverage['battle_programs'] = set()

    verified_path = dest_dir / 'csharp' / 'verified.json'
    coverage['masters'] = set()
    if verified_path.is_file():
        verified = json.loads(verified_path.read_text(encoding='utf-8'))
        if isinstance(verified.get('tables'), list):
            coverage['masters'] = {row['bundle'] for row in verified['tables']}
    return coverage


def validate_outputs(db_path: Path, csv_path: Path, summary: dict) -> None:
    """Validate every text cell in SQLite, CSV, and summary JSON against privacy & exclusion rules."""
    with closing(readonly(db_path)) as db:
        tables = [
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        for table in tables:
            check_sens = (table == 'image_scripts')
            for row in db.execute(f'SELECT * FROM "{table}"'):
                for val in row:
                    if isinstance(val, str):
                        validate_text_value(val, f'sqlite:{table}', check_sensitive=check_sens)

    with csv_path.open('r', encoding='utf-8', newline='') as fh:
        reader = csv.reader(fh)
        for row_idx, row in enumerate(reader):
            for col_idx, val in enumerate(row):
                validate_text_value(val, f'csv:r{row_idx}c{col_idx}')

    validate_obj_privacy(summary, 'summary_json')


def build(
    workers: int = 5,
    *,
    cache_dir: Path = DEFAULT_CACHE,
    root_dir: Path = ROOT,
    out_dir: Path = OUT,
    dest_dir: Path = DEST,
    disgaea_db_path: Path = DEFAULT_DISGAEA_DB,
    strings_path: Path = DEFAULT_STRINGS,
) -> dict:
    start = time.monotonic()
    code_path = out_dir / 'code.json'
    raw_code = code_path.read_bytes()
    code = json.loads(raw_code)
    version = code.get('version')
    if version != EXPECTED_VERSION:
        raise ValueError(f'Unexpected version in code.json: {version!r} != {EXPECTED_VERSION!r}')

    catalog_path = cache_dir / CATALOG
    raw_catalog_before = catalog_path.read_bytes()

    assets_db_path = dest_dir / 'assets.sqlite3'
    with closing(readonly(assets_db_path)) as assets_db:
        catalog_digest = verify_catalog(raw_catalog_before, code, assets_db)
        catalog = catalog_from(raw_catalog_before)

        # Verify full bundle inventory and exact images/ bundle set parity
        bundle_rows = assets_db.execute(
            'SELECT bundle, size, digest, objects FROM bundles ORDER BY bundle'
        ).fetchall()
        assets_bundles = {row[0]: row for row in bundle_rows}
        if set(assets_bundles.keys()) != set(catalog.keys()):
            raise ValueError('assets.sqlite3 bundle set does not match assetBundleList.txt')
        for bname, (_, bsize, _, _) in assets_bundles.items():
            if catalog[bname]['size'] != bsize:
                raise ValueError(f'Size mismatch for {bname}')

        catalog_images = {n for n in catalog if n.startswith('images/')}
        assets_images = {n for n in assets_bundles if n.startswith('images/')}
        if catalog_images != assets_images:
            raise ValueError('images/ bundle set mismatch between assets.sqlite3 and assetBundleList.txt')

        # Load counts, scripts, and expected image textures from assets.sqlite3
        counts_by_bundle: dict[str, dict[str, int]] = defaultdict(dict)
        for bname, kind, n in assets_db.execute('SELECT bundle, kind, n FROM counts'):
            counts_by_bundle[bname][kind] = n

        script_counts_by_bundle = Counter(
            row[0] for row in assets_db.execute('SELECT bundle FROM scripts')
        )

        expected_image_textures = {
            (b, int(pid)): (str(name), int(w), int(h), int(fmt))
            for b, pid, name, w, h, fmt in assets_db.execute(
                "SELECT bundle, id, name, width, height, format FROM textures WHERE bundle LIKE 'images/%'"
            )
        }

    # Part A: Exhaustive images/ Sprite, Texture2D & Script audit
    image_jobs = [
        (name, assets_bundles[name][2], counts_by_bundle[name], str(root_dir))
        for name in sorted(catalog_images)
    ]

    all_sprites: list[tuple] = []
    all_textures: list[tuple] = []
    all_scripts: list[tuple] = []
    sprite_bundles: set[str] = set()
    texture_bundles: set[str] = set()
    monobehaviour_bundles: set[str] = set()
    total_monobehaviours = 0
    images_game_scripts = 0
    anomalies: list[str] = []
    errors: list[str] = []

    batches = [image_jobs[i:i + BATCH_SIZE] for i in range(0, len(image_jobs), BATCH_SIZE)]
    done = 0
    with Pool(workers) if workers > 1 else nullcontext() as pool:
        results = pool.imap_unordered(_extract_batch, batches) if pool else map(_extract_batch, batches)
        for group_res in results:
            for res in group_res:
                b = res['bundle']
                images_game_scripts += res['game_scripts']
                if res['sprites']:
                    sprite_bundles.add(b)
                    all_sprites.extend(res['sprites'])
                if res['textures']:
                    texture_bundles.add(b)
                    all_textures.extend(res['textures'])
                if res['scripts']:
                    all_scripts.extend(res['scripts'])
                if res['monobehaviours'] > 0:
                    monobehaviour_bundles.add(b)
                    total_monobehaviours += res['monobehaviours']
                if res['unresolved_behaviours'] > 0:
                    anomalies.append(
                        f'Unresolved MonoBehaviours in {b}: {res["unresolved_behaviours"]}'
                    )
                if res['count_mismatch']:
                    errors.append(res['count_mismatch'])
            done += len(group_res)
            if done % 4000 == 0 or done == len(image_jobs):
                print(f'images/ audit: {done} / {len(image_jobs)}', flush=True)

    all_sprites.sort(key=lambda r: (r[0], r[1]))
    all_textures.sort(key=lambda r: (r[0], r[1]))
    all_scripts.sort(key=lambda r: (r[0], r[1], r[2]))

    texture_parity_mismatches, parity_errors = check_texture_parity(
        all_textures, expected_image_textures
    )
    errors.extend(parity_errors)

    if errors or texture_parity_mismatches:
        detail = errors[0] if errors else 'Texture parity mismatch'
        raise ValueError(f'Image audit failed ({texture_parity_mismatches} texture mismatches): {detail}')
    if images_game_scripts:
        raise ValueError(f'Unexpected Assembly-CSharp behaviours in images/: {images_game_scripts}')

    # Part B: Full 57,040-bundle semantic manifest
    with closing(readonly(disgaea_db_path)) as disgaea_db:
        lookups = load_master_lookups(disgaea_db)

    code_literal_bundles = load_code_literal_bundles(strings_path, set(assets_bundles.keys()))
    audit_coverage = load_audit_coverage(dest_dir)
    audit_coverage['images'] = set(catalog_images)

    manifest_rows: list[tuple] = []
    entity_rows: list[tuple] = []
    category_counts = Counter()
    link_table_counts = Counter()
    linked_bundles = 0

    for bname, size, digest, objects in bundle_rows:
        parts = bname.split('/')
        cat = parts[0]
        subcat = parts[1] if len(parts) >= 3 else ''
        category_counts[cat] += 1

        bcounts = counts_by_bundle[bname]
        sprite_cnt = bcounts.get('Sprite', 0)
        tex_cnt = bcounts.get('Texture2D', 0)
        mb_cnt = bcounts.get('MonoBehaviour', 0)
        scr_cnt = script_counts_by_bundle.get(bname, 0)
        out_d = lookups['out_deps'].get(bname, 0)
        in_d = lookups['in_deps'].get(bname, 0)
        code_lit = 1 if bname in code_literal_bundles else 0

        links = link_bundle_entities(bname, lookups)
        if links:
            linked_bundles += 1
            primary_table, primary_id, _ = links[0]
            for entity_table, entity_id, match_rule in links:
                entity_rows.append((bname, entity_table, entity_id, match_rule))
                link_table_counts[entity_table] += 1
        else:
            primary_table, primary_id = None, None

        auditors = []
        for label, covered_set in audit_coverage.items():
            if bname in covered_set:
                auditors.append(label)
        audited_by = ','.join(sorted(auditors))

        manifest_rows.append((
            bname,
            cat,
            subcat,
            size,
            digest,
            objects,
            sprite_cnt,
            tex_cnt,
            mb_cnt,
            scr_cnt,
            out_d,
            in_d,
            code_lit,
            primary_table,
            primary_id,
            len(links),
            audited_by,
        ))

    summary = {
        'version': version,
        'catalog': catalog_digest,
        'images_bundles': len(catalog_images),
        'images_sprite_bundles': len(sprite_bundles),
        'images_sprites': len(all_sprites),
        'images_texture_bundles': len(texture_bundles),
        'images_textures': len(all_textures),
        'texture_parity_mismatches': texture_parity_mismatches,
        'images_monobehaviour_bundles': len(monobehaviour_bundles),
        'images_monobehaviours': total_monobehaviours,
        'images_game_scripts': images_game_scripts,
        'manifest_bundles': len(manifest_rows),
        'manifest_linked_bundles': linked_bundles,
        'manifest_entity_links': len(entity_rows),
        'manifest_code_literal_bundles': len(code_literal_bundles),
        'manifest_categories': dict(sorted(category_counts.items())),
        'manifest_link_tables': dict(sorted(link_table_counts.items())),
        'anomalies': anomalies,
        'errors': errors,
    }

    # Mid-scan drift check right before staging & atomic publish
    raw_catalog_after = catalog_path.read_bytes()
    if sha(raw_catalog_after) != catalog_digest:
        raise ValueError('Mid-scan catalog drift detected in assetBundleList.txt')

    dest_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest_dir) as tmp:
        tmp_path = Path(tmp)
        staged_db = tmp_path / OUT_DB.name
        staged_csv = tmp_path / OUT_CSV.name
        staged_summary = tmp_path / OUT_SUMMARY.name

        with closing(sqlite3.connect(staged_db)) as db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO source VALUES(?, ?)', (catalog_digest, version))
            db.executemany(
                'INSERT INTO image_sprites VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                all_sprites,
            )
            db.executemany(
                'INSERT INTO image_textures VALUES(?,?,?,?,?,?)',
                all_textures,
            )
            db.executemany(
                'INSERT INTO image_scripts VALUES(?,?,?,?)',
                all_scripts,
            )
            db.executemany(
                'INSERT INTO manifest VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                manifest_rows,
            )
            db.executemany(
                'INSERT INTO bundle_entities VALUES(?,?,?,?)',
                entity_rows,
            )
            db.commit()

        with staged_csv.open('w', encoding='utf-8', newline='') as fh:
            writer = csv.writer(fh)
            writer.writerow(MANIFEST_CSV_HEADER)
            for row in manifest_rows:
                writer.writerow(['' if v is None else v for v in row])

        staged_summary.write_text(
            json.dumps(summary, indent=2, sort_keys=True) + '\n',
            encoding='utf-8',
        )

        # Enforce privacy/exclusion/path guards across ALL staged outputs before publishing
        validate_outputs(staged_db, staged_csv, summary)

        # Re-verify both source files right before atomic publish (summary last)
        if sha(catalog_path.read_bytes()) != catalog_digest:
            raise ValueError('Mid-scan catalog drift detected before publish')
        if code_path.read_bytes() != raw_code:
            raise ValueError('Mid-scan code.json drift detected before publish')

        publish_atomic_set([
            (staged_db, dest_dir / OUT_DB.name),
            (staged_csv, dest_dir / OUT_CSV.name),
            (staged_summary, dest_dir / OUT_SUMMARY.name),
        ])

    elapsed = time.monotonic() - start
    print(f'Completed in {elapsed:.1f}s', flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description='Exhaustive read-only images/ audit and 57,040-bundle semantic manifest.'
    )
    parser.add_argument('--workers', type=int, default=5, help='Worker process count')
    args = parser.parse_args()
    summary = build(workers=args.workers)
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
