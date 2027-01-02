"""Verify all four Pass 15 artifacts and isolated bundle-attribution rebuild without UnityPy."""
import csv
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

import recover_bundle_attribution

ROOT = Path(__file__).resolve().parent / '.local/dmm'
RECOVERY = ROOT / 'recovery'

EXPECTED_METADATA = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'
EXPECTED_CATALOG = '24fe3ae0b11ae1f435e12fe3f94c05647c298e87833117d58d08a2ec90d38a99'


def file_sha256(path):
    h = sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def check_db_health(path, checks, label):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)],
                f'{label}: integrity check failed')
        require(not db.execute('PRAGMA foreign_key_check').fetchone(),
                f'{label}: foreign key check failed')
        for query, expected in checks:
            actual = db.execute('SELECT ' + query).fetchall()
            require(actual == [expected], f'{label}: {query} expected {expected}, got {actual[:2]}')
    finally:
        db.close()


def check_no_stray_bins(folder):
    bins = sorted(p.name for p in folder.glob('*.bin'))
    require(not bins, f'Stray transient archive(s) in {folder}: {bins}')


def verify_missing_layouts():
    db_path = RECOVERY / 'missing_layouts.sqlite3'
    summary = json.loads((RECOVERY / 'missing_layouts_summary.json').read_text(encoding='utf-8'))
    require(summary['metadata_sha256'] == EXPECTED_METADATA, 'missing_layouts metadata mismatch')
    require(summary['verified_native_bodies'] == 0, 'missing_layouts verified_native_bodies must be 0')
    require(summary['scenes_rows'] == 566 and summary['base_rows'] == 142
            and summary['total_input_rows'] == 708, 'missing_layouts input counts mismatch')
    require(summary['decoded_rows'] == 403 and summary['unresolved_rows'] == 305,
            'missing_layouts outcome counts mismatch')
    require(summary['decoded_by_method'] == {
        'il2cpp_serializefield_synthesized': 159,
        'stock_ui_verified': 229,
        'verified_empty_layout': 15,
    }, 'missing_layouts method breakdown mismatch')
    check_db_health(db_path, [
        ('metadata_sha256,scenes_rows,base_rows,decoded_rows,unresolved_rows FROM provenance',
         (EXPECTED_METADATA, 566, 142, 403, 305)),
        ('count(*) FROM decoded_components', (403,)),
        ('count(*) FROM unresolved_components', (305,)),
        ('count(*) FROM class_outcomes', (255,)),
    ], 'missing_layouts')
    return file_sha256(db_path)


def verify_bundle_attribution():
    db_path = RECOVERY / 'bundle_attribution.sqlite3'
    csv_path = RECOVERY / 'bundle_attribution.csv'
    summary_path = RECOVERY / 'bundle_attribution_summary.json'
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    db_digest = file_sha256(db_path)
    csv_digest = file_sha256(csv_path)
    sum_digest = file_sha256(summary_path)
    require(summary['catalog'] == EXPECTED_CATALOG and summary['errors'] == [],
            'bundle_attribution catalog/errors mismatch')
    require(summary['total_bundles'] == 57040 and summary['dependency_edges'] == 311125,
            'bundle_attribution totals mismatch')
    require(summary['direct_attributed'] == 29918 and summary['template_new_attributed'] == 5854
            and summary['direct_plus_template'] == 35772 and summary['total_with_dag'] == 52122
            and summary['unattributed_orphans'] == 3098,
            'bundle_attribution tier totals mismatch')
    check_db_health(db_path, [
        ('catalog_sha256,total_bundles,dependency_edges,direct_attributed,template_attributed,'
         'total_with_dag,unattributed_orphans FROM provenance',
         (EXPECTED_CATALOG, 57040, 311125, 29918, 20880, 52122, 3098)),
        ('count(*) FROM bundle_attribution', (57040,)),
        ('count(*),sum(bundle_count) FROM tier_summary', (11, 57040)),
        ('count(*) FROM attribution_edges', (234797,)),
    ], 'bundle_attribution')
    with csv_path.open(encoding='utf-8', newline='') as handle:
        rows = sum(1 for _ in csv.reader(handle)) - 1
        require(rows == 57040, f'bundle_attribution.csv rows: expected 57040, got {rows}')
    with TemporaryDirectory() as tmp:
        out_dir = Path(tmp)
        recover_bundle_attribution.build(out=out_dir)
        require(file_sha256(out_dir / 'bundle_attribution.sqlite3') == db_digest,
                'Isolated bundle_attribution SQLite rebuild differs')
        require(file_sha256(out_dir / 'bundle_attribution.csv') == csv_digest,
                'Isolated bundle_attribution CSV rebuild differs')
        require(file_sha256(out_dir / 'bundle_attribution_summary.json') == sum_digest,
                'Isolated bundle_attribution summary rebuild differs')
    return db_digest


def verify_animation_curves():
    db_path = RECOVERY / 'animation_curves.sqlite3'
    folder = RECOVERY / 'animation_curve_runtime'
    dll_path = folder / 'AnimationCurveRuntime.dll'
    check_no_stray_bins(folder)
    verified = json.loads((folder / 'verified.json').read_text(encoding='utf-8'))
    summary = json.loads((RECOVERY / 'animation_curves_summary.json').read_text(encoding='utf-8'))
    require(verified == summary, 'animation_curves verified.json differs from summary JSON')
    db_digest = file_sha256(db_path)
    dll_digest = file_sha256(dll_path)
    require(summary['sqlite_sha256'] == db_digest and summary['dll_sha256'] == dll_digest,
            'animation_curves digest mismatch')
    require(summary['catalog_sha256'] == EXPECTED_CATALOG
            and summary['metadata_sha256'] == EXPECTED_METADATA,
            'animation_curves pin mismatch')
    require(summary['errors'] == [] and summary['parity_mismatches'] == 0
            and summary['non_finite_evaluations'] == 0 and summary['max_abs_diff'] == 0.0,
            'animation_curves validation mismatch')
    expected = {
        'clips': 924,
        'base_clips': 918,
        'bundle_clips': 6,
        'level_scene_clips': 0,
        'bindings': 16679,
        'total_channels': 22153,
        'channels_match_clips': 924,
        'streamed_frames': 10358,
        'streamed_keys': 66263,
        'const_values': 8046,
        'pptr_mappings': 4978,
        'total_evaluations': 66459,
        'pptr_evaluations': 1692,
        'pptr_in_bounds': 1692,
        'int_evaluations': 6,
        'roundtrip_bytes': 1979394,
    }
    for key, value in expected.items():
        require(summary.get(key) == value, f'animation_curves {key}: expected {value}, got {summary.get(key)}')
    check_db_health(db_path, [
        ('metadata_sha256,catalog_sha256,clip_count FROM provenance',
         (EXPECTED_METADATA, EXPECTED_CATALOG, 924)),
        ('count(*) FROM clips', (924,)),
        ('count(*) FROM bindings', (16679,)),
        ('count(*) FROM streamed_frames', (10358,)),
        ('count(*) FROM streamed_keys', (66263,)),
        ('count(*) FROM const_values', (8046,)),
        ('count(*) FROM pptr_mappings', (4978,)),
    ], 'animation_curves')
    return dll_digest


def verify_texture_runtime():
    folder = RECOVERY / 'texture_runtime'
    dll_path = folder / 'TextureCodecRuntime.dll'
    check_no_stray_bins(folder)
    verified = json.loads((folder / 'verified.json').read_text(encoding='utf-8'))
    summary = json.loads((RECOVERY / 'texture_runtime_summary.json').read_text(encoding='utf-8'))
    require(verified == summary, 'texture_runtime verified.json differs from summary JSON')
    dll_digest = file_sha256(dll_path)
    require(summary['dll_sha256'] == dll_digest, 'TextureCodecRuntime.dll digest mismatch')
    require(summary['catalog'] == EXPECTED_CATALOG and summary['metadata'] == EXPECTED_METADATA,
            'texture_runtime pin mismatch')
    require(summary['errors'] == [] and summary['parity_mismatches'] == 0
            and summary['crn_header_crc_bad'] == 0 and summary['crn_data_crc_bad'] == 0,
            'texture_runtime error or CRC mismatch')
    expected = {
        'total_containers': 40034,
        'total_textures': 41107,
        'uncrunched_decoded': 12763,
        'total_pixels_decoded': 7438062934,
        'crunched_validated': 28342,
        'crn_header_crc_ok': 28342,
        'crn_data_crc_ok': 28342,
        'empty_textures': 2,
    }
    for key, value in expected.items():
        require(summary.get(key) == value, f'texture_runtime {key}: expected {value}, got {summary.get(key)}')
    return dll_digest


def main():
    check_no_stray_bins(RECOVERY)
    ml_digest = verify_missing_layouts()
    ba_digest = verify_bundle_attribution()
    ac_digest = verify_animation_curves()
    tx_digest = verify_texture_runtime()
    require('UnityPy' not in sys.modules, 'Unexpected UnityPy dependency')
    print(f'Verified Pass 15 artifacts and isolated bundle_attribution rebuild '
          f'missing_layouts={ml_digest} bundle_attr={ba_digest} '
          f'anim_curves={ac_digest} texture_codec={tx_digest}')


if __name__ == '__main__':
    main()
