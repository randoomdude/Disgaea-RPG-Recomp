"""Verify all four Pass 14 artifacts and isolated deterministic rebuilds without UnityPy."""
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

import recover_attributes
import recover_native_registration

ROOT = Path(__file__).resolve().parent / '.local/dmm'
RECOVERY = ROOT / 'recovery'

EXPECTED_METADATA = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'
EXPECTED_PE = 'e350d230336fa977fb3fb2d84466b232a63775fa336f97bb32763fbf40a7c35b'
EXPECTED_ELF = '3b20523e2036f7fab2ff3c5f59dcd98532634757800e7acc2d6e20bb16544faf'
EXPECTED_CATALOG = '24fe3ae0b11ae1f435e12fe3f94c05647c298e87833117d58d08a2ec90d38a99'
EXPECTED_DISPATCH = '18a8c300787b04dbcb49202a10c893a92c15233a40fd5dcf8975e8ea0f008a33'
EXPECTED_PREFABS_MANIFEST = '2d779b3d60d08377c47dee3bf272cd31f58384964f9000f73b50cd5c34f2789a'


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


def verify_native_registration():
    db_path = RECOVERY / 'native_registration.sqlite3'
    summary_path = RECOVERY / 'native_registration_summary.json'
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    db_digest = file_sha256(db_path)
    require(summary['sqlite_sha256'] == db_digest, 'native_registration sqlite_sha256 mismatch')
    require(summary['metadata_sha256'] == EXPECTED_METADATA, 'native_registration metadata digest mismatch')
    require(summary['pe_sha256'] == EXPECTED_PE, 'native_registration PE digest mismatch')
    require(summary['elf_sha256'] == EXPECTED_ELF, 'native_registration ELF digest mismatch')
    require(summary['verified_native_bodies'] == 0, 'native_registration verified_native_bodies must be 0')
    check_db_health(db_path, [
        ('metadata_sha256,pe_sha256,elf_sha256,verified_native_bodies FROM provenance',
         (EXPECTED_METADATA, EXPECTED_PE, EXPECTED_ELF, 0)),
        ('count(*) FROM pe_sections', (7,)),
        ('count(*) FROM pe_data_directories', (6,)),
        ('count(*) FROM pe_imports', (2,)),
        ('count(*) FROM pe_exports', (386,)),
        ('count(*) FROM elf_segments', (10,)),
        ('count(*) FROM elf_sections', (4,)),
        ('count(*) FROM anchor_checks', (10,)),
        ('count(*) FROM assemblies', (66,)),
        ('count(*) FROM assembly_refs', (364,)),
        ('count(*) FROM indirect_call_ranges', (2994,)),
        ('count(*) FROM indirect_call_params', (9177,)),
        ('count(*) FROM field_refs', (838,)),
        ('count(*) FROM field_marshaled_sizes', (6636,)),
        ('count(*) FROM nested_types', (9901,)),
        ('count(*) FROM type_interfaces', (9501,)),
        ('count(*) FROM exported_types', (2046,)),
        ('sum(method_count) FROM method_mapping_categories', (82515,)),
    ], 'native_registration')
    with TemporaryDirectory() as tmp:
        rebuilt = recover_native_registration.build(out=Path(tmp))
        rebuilt_digest = file_sha256(Path(tmp) / 'native_registration.sqlite3')
        require(rebuilt_digest == db_digest == rebuilt['sqlite_sha256'],
                'Isolated native_registration rebuild differs')
    return db_digest


def verify_attributes():
    db_path = RECOVERY / 'attributes.sqlite3'
    summary_path = RECOVERY / 'attributes_summary.json'
    sm_csv = RECOVERY / 'state_machines.csv'
    rc_csv = RECOVERY / 'require_components.csv'
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    db_digest = file_sha256(db_path)
    sm_digest = file_sha256(sm_csv)
    rc_digest = file_sha256(rc_csv)
    require(summary['metadata_sha256'] == EXPECTED_METADATA, 'attributes metadata digest mismatch')
    require(summary['total_ranges_all_images'] == summary['exact_byte_ranges'] == 58990,
            'attributes exact byte ranges mismatch')
    require(summary['mismatch_byte_ranges'] == 0 and summary['bad_ctors'] == 0,
            'attributes decode errors present')
    require(summary['ac_ranges'] == 41208 and summary['unmatched_ac_targets'] == 0,
            'attributes Assembly-CSharp token resolution mismatch')
    require(summary['state_machines_total'] == 1571, 'attributes total state machines mismatch')
    check_db_health(db_path, [
        ('metadata_sha256,total_ranges_all_images,exact_byte_ranges,ac_ranges FROM provenance',
         (EXPECTED_METADATA, 58990, 58990, 41208)),
        ('count(*) FROM image_attribute_stats', (66,)),
        ('count(*) FROM ac_attribute_instances', (49329,)),
        ('count(*) FROM state_machines', (1501,)),
        ('count(*) FROM require_components', (29,)),
        ('count(*) FROM serialize_fields', (12622,)),
        ('count(*) FROM custom_api_annotations', (17,)),
    ], 'attributes')
    with TemporaryDirectory() as tmp:
        recover_attributes.build(out=Path(tmp))
        rebuilt_recovery = Path(tmp) / 'recovery'
        require(file_sha256(rebuilt_recovery / 'attributes.sqlite3') == db_digest,
                'Isolated attributes SQLite rebuild differs')
        require(file_sha256(rebuilt_recovery / 'state_machines.csv') == sm_digest,
                'Isolated state_machines.csv rebuild differs')
        require(file_sha256(rebuilt_recovery / 'require_components.csv') == rc_digest,
                'Isolated require_components.csv rebuild differs')
    return db_digest


def verify_prefab_ui_runtime():
    folder = RECOVERY / 'prefab_ui_runtime'
    dll_path = folder / 'PrefabUiRuntime.dll'
    verified_path = folder / 'verified.json'
    summary_path = RECOVERY / 'prefab_ui_runtime_summary.json'
    check_no_stray_bins(folder)
    verified = json.loads(verified_path.read_text(encoding='utf-8'))
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    require(verified == summary, 'prefab_ui_runtime verified.json differs from summary JSON')
    dll_digest = file_sha256(dll_path)
    require(summary['dll_sha256'] == dll_digest, 'PrefabUiRuntime.dll digest mismatch')
    require(summary['catalog'] == EXPECTED_CATALOG and summary['metadata'] == EXPECTED_METADATA
            and summary['prefabs_manifest_sha256'] == EXPECTED_PREFABS_MANIFEST,
            'prefab_ui_runtime pinned digest mismatch')
    require(summary['errors'] == [] and summary['parity_mismatches'] == 0,
            'prefab_ui_runtime reported errors or parity mismatches')
    expected = {
        'bundles': 13893,
        'game_objects': 2866855,
        'transforms': 886167,
        'rect_transforms': 1980688,
        'roots': 13918,
        'max_depth': 343,
        'target_monobehaviours': 161963,
        'ui_nodes_total': 1195029,
        'prefab_event_edges': 59444,
        'missing_senders': 0,
        'bound_local_targets': 55158,
        'null_event_targets': 4214,
        'external_event_targets': 20,
        'unbound_local_other_component_targets': 52,
        'roundtrip_bytes': 222781216,
    }
    for key, value in expected.items():
        require(summary.get(key) == value, f'prefab_ui_runtime {key}: expected {value}, got {summary.get(key)}')
    require(summary['reachable_bound_events'] + summary['inactive_or_blocked_events'] == 55158,
            'prefab_ui_runtime reachability sum mismatch')
    return dll_digest


def verify_type_system_runtime(native_reg_digest, attributes_digest):
    folder = RECOVERY / 'type_system_runtime'
    dll_path = folder / 'TypeSystemRuntime.dll'
    verified_path = folder / 'verified.json'
    summary_path = RECOVERY / 'type_system_runtime_summary.json'
    check_no_stray_bins(folder)
    verified = json.loads(verified_path.read_text(encoding='utf-8'))
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    require(verified == summary, 'type_system_runtime verified.json differs from summary JSON')
    dll_digest = file_sha256(dll_path)
    require(summary['dll_sha256'] == dll_digest, 'TypeSystemRuntime.dll digest mismatch')
    require(summary['metadata_sha256'] == EXPECTED_METADATA
            and summary['pe_sha256'] == EXPECTED_PE
            and summary['elf_sha256'] == EXPECTED_ELF
            and summary['dispatch_sha256'] == EXPECTED_DISPATCH
            and summary['native_registration_sha256'] == native_reg_digest
            and summary['attributes_sha256'] == attributes_digest,
            'type_system_runtime upstream digest mismatch')
    require(summary['errors'] == [] and summary['parity_mismatches'] == 0,
            'type_system_runtime reported errors or parity mismatches')
    expected = {
        'types': 12128,
        'methods': 82515,
        'dispatch_slots': 90108,
        'dispatch_direct': 88757,
        'dispatch_spec': 1060,
        'dispatch_empty': 291,
        'contracts': 22710,
        'overrides': 3837,
        'unresolved_overrides': 389,
        'override_candidates': 69,
        'parents_unresolved': 513,
        'accessors': 23747,
        'generic_parameters': 1033,
        'generic_constraints': 400,
        'ac_attribute_instances': 49329,
        'state_machines': 1501,
        'require_components': 29,
        'serialize_fields': 12622,
        'custom_api_annotations': 17,
        'assemblies': 66,
        'assembly_refs': 364,
        'indirect_call_ranges': 2994,
        'indirect_call_params': 9177,
        'field_refs': 838,
        'field_marshaled_sizes': 6636,
        'method_mapping_total': 82515,
        'verified_native_bodies': 0,
        'roundtrip_bytes': 8235795,
    }
    for key, value in expected.items():
        require(summary.get(key) == value, f'type_system_runtime {key}: expected {value}, got {summary.get(key)}')
    return dll_digest


def main():
    check_no_stray_bins(RECOVERY)
    native_reg_digest = verify_native_registration()
    attributes_digest = verify_attributes()
    prefab_ui_digest = verify_prefab_ui_runtime()
    type_sys_digest = verify_type_system_runtime(native_reg_digest, attributes_digest)
    require('UnityPy' not in sys.modules, 'Unexpected UnityPy dependency')
    print(f'Verified Pass 14 artifacts and isolated rebuilds '
          f'native_reg={native_reg_digest} attributes={attributes_digest} '
          f'prefab_ui={prefab_ui_digest} type_system={type_sys_digest}')


if __name__ == '__main__':
    main()
