"""Calculate measured progress on the pinned DMM 4.6.4 snapshot."""
from collections import defaultdict
from contextlib import closing
import csv
from functools import lru_cache
import json
from pathlib import Path
import sqlite3

from asset_index import DEST
from compare_dmm import OUT, write_csv
from metadata_extract import DEFAULT_DATA, Metadata
from snapshot import sha

MASTER_DB = Path(__file__).resolve().parent / '.local/database/disgaea.sqlite3'


def callback_metadata(db, metadata_hash):
    raw = (DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat').read_bytes()
    if sha(raw) != metadata_hash:
        raise ValueError('Callback metadata mismatch')
    meta = Metadata(raw)
    db.execute('ATTACH DATABASE ? AS meta',
               ((OUT / 'extracted/metadata.sqlite3').resolve().as_uri() + '?mode=ro',))
    return meta


def callback_map(db, metadata_hash):
    """Match names only. inherited_calls counts calls without a direct match."""
    meta = callback_metadata(db, metadata_hash)
    ids = defaultdict(list)
    for idx, name in db.execute('SELECT id,full_name FROM meta.types'):
        if not 0 <= idx < len(meta.names) or meta.names[idx] != name:
            raise ValueError(f'Callback type mismatch at index {idx}')
        ids[name].append(idx)

    @lru_cache(maxsize=None)
    def declarations(target, method):
        def count(idx):
            return db.execute('SELECT count(*) FROM meta.methods WHERE type_id=? AND name=?',
                              (idx, method)).fetchone()[0]

        # Preserve the full-name join for direct overloads. Only a unique type
        # identifies a base chain. Never infer a receiver from the method name.
        matches = ids.get(target, ())
        direct = sum(count(idx) for idx in matches)
        inherited = 0
        if len(matches) == 1:
            owner, = matches
            inherited = sum(count(idx) > 0 for idx in meta.chain(owner) if idx != owner)
        return direct, inherited

    rows = []
    for scene, source, field, target, method, calls in db.execute("""
            SELECT s.path, c.class, substr(e.field,1,instr(e.field,'.m_PersistentCalls')-1),
                   e.target_class,e.method,count(*)
            FROM events e JOIN components c ON c.scene=e.scene AND c.id=e.source
            JOIN scenes.scenes s ON s.scene=e.scene
            GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5"""):
        direct, inherited = declarations(target, method)
        rows.append(dict(scene=scene, source=source, event=field, target=target, method=method,
                         calls=calls, direct_declarations=direct, inherited_declarations=inherited))
    write_csv(DEST / 'callbacks.csv', rows)
    direct_calls = sum(r['calls'] for r in rows if r['direct_declarations'])
    inherited_calls = sum(r['calls'] for r in rows
                          if not r['direct_declarations'] and r['inherited_declarations'])
    return dict(direct_calls=direct_calls, inherited_calls=inherited_calls,
                resolved_calls=direct_calls + inherited_calls,
                null_target_calls=sum(r['calls'] for r in rows if r['target'] is None))


def _require_nonneg_int(mapping, key, message):
    if (not isinstance(mapping, dict) or key not in mapping
            or not isinstance(mapping[key], int) or isinstance(mapping[key], bool)
            or mapping[key] < 0):
        raise ValueError(message)
    return mapping[key]


def _strict_json_equal(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_strict_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def _is_sha256(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _require_nonneg_int_dict(mapping, key, message):
    if not isinstance(mapping, dict) or key not in mapping:
        raise ValueError(message)
    sub = mapping[key]
    if (not isinstance(sub, dict)
            or not all(isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
                       for k, v in sub.items())):
        raise ValueError(message)
    return sub


def default_counts(checks):
    # Earlier builds counted numeric defaults only and did not report a total.
    numeric = checks['numeric_defaults']
    strings = checks.get('string_defaults', 0)
    total = checks.get('all_defaults', numeric + strings)
    if total != numeric + strings:
        raise ValueError('Gameplay default count mismatch')
    return dict(numeric_defaults=numeric, string_defaults=strings, all_defaults=total,
                domain_numeric_defaults=checks.get('domain_numeric_defaults'),
                legacy_numeric_defaults=checks.get('legacy_numeric_defaults'))


REQUIRED_SUMMARIES = (
    'ui_trace_summary.json', 'prefab_summary.json', 'base_assets_summary.json',
    'audio_video_summary.json', 'images_manifest_summary.json', 'base_trace_summary.json',
    'api_catalog_summary.json', 'semantics_summary.json', 'ui_wiring_summary.json',
    'scene_graph_summary.json', 'resource_paths_summary.json', 'collections_summary.json',
    'prefab_graph_summary.json', 'audio_runtime_summary.json', 'protocol/verified.json',
    'animator_runtime_summary.json', 'base_graph_summary.json',
    'ui_scene_runtime_summary.json', 'asset_runtime_summary.json',
    'master_runtime_summary.json',
)


def collect(require_all=False):
    if require_all:
        for rel in REQUIRED_SUMMARIES:
            if not (DEST / rel).is_file():
                raise ValueError(f'Missing required recovery summary: {rel}')
    code = json.loads((OUT / 'code.json').read_text())
    models = json.loads((DEST / 'csharp/verified.json').read_text())
    decl = json.loads((DEST / 'declarations.json').read_text())
    if (models['metadata'] != code['dmm_metadata_sha256'] or
            sha((DEST / 'csharp/Recovery.dll').read_bytes()) != models['dll_sha256'] or
            decl.get('metadata') != code['dmm_metadata_sha256'] or
            decl.get('catalog') != code['dmm_catalog'] or
            sha((DEST / 'declarations.txt').read_bytes()) != decl.get('declarations_sha256') or
            decl['methods'] != code['methods'] or decl['fields'] != code['fields']):
        raise ValueError('Build or metadata mismatch')
    db = sqlite3.connect(':memory:', uri=True)
    try:
        for name in ('assets', 'scenes'):
            uri = (DEST / (name + '.sqlite3')).resolve().as_uri() + '?mode=ro'
            db.execute(f'ATTACH DATABASE ? AS {name}', (uri,))
        db.execute('CREATE TABLE listed(class TEXT PRIMARY KEY)')
        with (DEST / 'declarations.txt').open(encoding='utf-8') as stream:
            db.executemany('INSERT OR IGNORE INTO listed VALUES(?)',
                           ((line.split('] ', 1)[1].strip(),) for line in stream if line.startswith('[')))

        def scalar(sql):
            return db.execute('SELECT ' + sql).fetchone()[0]

        if scalar('catalog FROM source') != code['dmm_catalog']:
            raise ValueError('Asset catalog mismatch')
        out = dict(
            version=code['version'],
            bundles=scalar('count(*) FROM bundles'),
            objects=scalar('sum(objects) FROM bundles'),
            textures=scalar('count(*) FROM textures'),
            prefabs=scalar("count(*) FROM bundles WHERE bundle LIKE 'prefabs/%'"),
            layouts=scalar('count(*) FROM layouts'),
            script_bundles=scalar('count(DISTINCT bundle) FROM behaviours'),
            bound_bundles=scalar("""count(*) FROM (SELECT bundle FROM bindings GROUP BY bundle
                HAVING min(coalesce(same_layout,0))=1)"""),
            game_bundles=scalar("""count(DISTINCT bundle) FROM bindings WHERE assembly='Assembly-CSharp'"""),
            listed_bundles=scalar("""count(*) FROM (SELECT bundle FROM bindings b
                LEFT JOIN listed l ON b.class=l.class WHERE b.assembly='Assembly-CSharp'
                GROUP BY bundle HAVING min(coalesce(b.same_layout,0))=1 AND count(l.class)=count(*))"""),
            scenes=scalar('count(*) FROM scenes.scenes'),
            components=scalar('count(*) FROM components'),
            decoded=scalar("count(*) FROM components WHERE status='decoded'"),
            header_only=scalar("count(*) FROM components WHERE status='header only'"),
            missing=scalar("count(*) FROM components WHERE status='missing layout'"),
            game_components=scalar("count(*) FROM components WHERE assembly='Assembly-CSharp'"),
            game_decoded=scalar("""count(*) FROM components
                WHERE assembly='Assembly-CSharp' AND status='decoded'"""),
            links=scalar('count(*) FROM links'),
            event_calls=scalar('count(*) FROM events'),
            **callback_map(db, code['dmm_metadata_sha256']),
            **decl,
            **{k: models[k] for k in ('checked', 'classes', 'enums', 'rows', 'bytes')})
        if (out['components'] != code['dmm_behaviours'] or out['scenes'] != code['scenes']
                or out['bundles'] != 57040 or out['checked'] != 264 or out['rows'] != 1444743):
            raise ValueError('Incomplete or incompatible 4.6.4 inputs')
        gameplay = DEST / 'gameplay/verified.json'
        if gameplay.exists():
            checks = json.loads(gameplay.read_text())
            if (checks['metadata'] != code['dmm_metadata_sha256']
                    or sha((gameplay.parent / 'Gameplay.dll').read_bytes()) != checks['assembly']):
                raise ValueError('Gameplay build mismatch')
            out['reconstructed_accessors'] = checks['methods']
            out['scalar_accessors'] = checks['scalar_methods']
            out['accessor_types'] = checks['types_covered']
            out.update(default_counts(checks))
        media = DEST / 'media_ui_summary.json'
        if media.exists():
            report = json.loads(media.read_text())
            if report['catalog'] != code['dmm_catalog'] or report['errors']:
                raise ValueError('Media/UI catalog mismatch or extraction errors')
            ui = report['counts']['ui_programs']
            out['media_ui'] = {
                **{k: report[k] for k in ('static_bundles', 'atlas_bundles', 'sprites', 'ui_bundles',
                                          'ui_controllers', 'battle_controllers',
                                          'total_controllers_recovered', 'assets_controller_count')},
                'atlas_textures': report['counts']['atlases']['textures'],
                **{'ui_' + k: ui[k] for k in ('clips', 'events', 'states', 'transitions')},
            }
        traces = DEST / 'battle_trace_summary.json'
        if traces.exists():
            report = json.loads(traces.read_text())
            if report['catalog'] != code['dmm_catalog']:
                raise ValueError('Battle program catalog mismatch')
            out['battle_traces'] = report['counts']
        ui_trace = DEST / 'ui_trace_summary.json'
        if ui_trace.exists():
            report = json.loads(ui_trace.read_text())
            if (report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('errors') != []
                    or not isinstance(report.get('unsupported_reasons'), dict)
                    or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                               for v in report['unsupported_reasons'].values())):
                raise ValueError('UI trace catalog/metadata mismatch or errors')
            ui_keys = ('ui_bundles', 'ui_controllers', 'static_overlap_controllers', 'total_events',
                       'non_empty_events', 'distinct_methods', 'bundle_direct_matched_calls',
                       'bundle_inherited_only_calls', 'bundle_matched_calls',
                       'global_csharp_matched_calls', 'unmatched_calls', 'traced_default_entries',
                       'traced_trigger_paths', 'dispatched_calls')
            out['ui_traces'] = {
                **{k: report[k] for k in ui_keys},
                'unsupported_attempts': sum(report['unsupported_reasons'].values()),
            }
        prefabs = DEST / 'prefab_summary.json'
        if prefabs.exists():
            report = json.loads(prefabs.read_text())
            if (report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('errors') != []):
                raise ValueError('Prefab recovery catalog/metadata mismatch or errors')
            prefab_keys = ('bundles', 'target_components', 'decoded', 'header_only', 'missing_layout',
                           'unverified_hash', 'game_components', 'game_decoded', 'ui_event_components',
                           'event_calls', 'direct_calls', 'inherited_calls', 'resolved_calls',
                           'null_target_calls', 'unmatched_non_null_calls')
            out['prefab_recovery'] = {k: report[k] for k in prefab_keys}
        base_assets = DEST / 'base_assets_summary.json'
        if base_assets.exists():
            report = json.loads(base_assets.read_text())
            msg = 'Base assets catalog/metadata mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []):
                raise ValueError(msg)
            base_keys = ('files', 'total_objects', 'monoscripts', 'runtime_init',
                         'scripting_assemblies', 'components', 'decoded', 'header_only',
                         'missing_layout', 'unverified_hash', 'excluded', 'game_components',
                         'game_decoded', 'event_calls', 'direct_calls', 'inherited_calls',
                         'resolved_calls', 'null_target_calls', 'unmatched_non_null_calls',
                         'sprites', 'textures', 'shaders', 'clips', 'animation_events',
                         'controllers', 'parameters', 'states', 'transitions')
            ba = {k: _require_nonneg_int(report, k, msg) for k in base_keys}
            if (ba['decoded'] + ba['header_only'] + ba['missing_layout']
                    + ba['unverified_hash'] + ba['excluded'] != ba['components']
                    or ba['game_decoded'] > ba['game_components']
                    or ba['game_components'] > ba['components']
                    or ba['direct_calls'] + ba['inherited_calls'] != ba['resolved_calls']
                    or ba['resolved_calls'] + ba['null_target_calls']
                    + ba['unmatched_non_null_calls'] != ba['event_calls']):
                raise ValueError(msg)
            out['base_assets'] = ba
        audio_video = DEST / 'audio_video_summary.json'
        if audio_video.exists():
            report = json.loads(audio_video.read_text())
            msg = 'Audio/video catalog mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('version') != code['version']
                    or report.get('errors') != []):
                raise ValueError(msg)
            crosswalk = report.get('crosswalk')
            usm = report.get('usm')
            table_counts = report.get('table_counts')
            if (not isinstance(crosswalk, dict)
                    or not isinstance(usm, dict)
                    or not isinstance(table_counts, dict)):
                raise ValueError(msg)
            av_keys = ('sound_bundles', 'streaming_sound_files', 'acf_tables', 'acf_rows',
                       'sheets', 'bundle_sheets', 'streaming_sheets', 'cues',
                       'unencrypted_hca', 'encrypted_hca', 'other_waveforms', 'anomalies')
            av = {k: _require_nonneg_int(report, k, msg) for k in av_keys}
            waveforms = _require_nonneg_int(table_counts, 'waveforms', msg)
            if 'waveforms' in report and _require_nonneg_int(report, 'waveforms', msg) != waveforms:
                raise ValueError(msg)
            cw_table = _require_nonneg_int(table_counts, 'crosswalk', msg)
            cw_total = _require_nonneg_int(crosswalk, 'total_rows', msg)
            cw_matched = _require_nonneg_int(crosswalk, 'matched', msg)
            cw_missing = _require_nonneg_int(crosswalk, 'missing', msg)
            usm_chunks = _require_nonneg_int(usm, 'chunk_count', msg)
            usm_size = _require_nonneg_int(usm, 'size', msg)
            usm_aligned = _require_nonneg_int(usm, 'aligned', msg)
            usm_status = usm.get('status')
            sound_expected = scalar("count(*) FROM bundles WHERE bundle LIKE 'sounds/%'")
            if (av['sound_bundles'] != sound_expected
                    or av['sheets'] != av['bundle_sheets'] + av['streaming_sheets']
                    or av['unencrypted_hca'] + av['encrypted_hca'] + av['other_waveforms'] != waveforms
                    or cw_matched + cw_missing != cw_total
                    or cw_total != cw_table
                    or usm_aligned not in (0, 1)
                    or usm_status != 'ok'):
                raise ValueError(msg)
            out['audio_video'] = {
                **av,
                'waveforms': waveforms,
                'crosswalk_total': cw_total,
                'crosswalk_matched': cw_matched,
                'crosswalk_missing': cw_missing,
                'usm_chunks': usm_chunks,
                'usm_size': usm_size,
                'usm_aligned': usm_aligned,
                'usm_status': usm_status,
            }
        images_manifest = DEST / 'images_manifest_summary.json'
        if images_manifest.exists():
            report = json.loads(images_manifest.read_text())
            msg = 'Images/manifest catalog mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('version') != code['version']
                    or report.get('errors') != []):
                raise ValueError(msg)
            im_keys = ('images_bundles', 'images_sprite_bundles', 'images_sprites',
                       'images_texture_bundles', 'images_textures', 'texture_parity_mismatches',
                       'images_monobehaviour_bundles', 'images_monobehaviours', 'images_game_scripts',
                       'manifest_bundles', 'manifest_linked_bundles', 'manifest_entity_links',
                       'manifest_code_literal_bundles')
            im = {k: _require_nonneg_int(report, k, msg) for k in im_keys}
            categories = report.get('manifest_categories')
            if (not isinstance(categories, dict)
                    or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                               for v in categories.values())):
                raise ValueError(msg)
            images_expected = scalar("count(*) FROM bundles WHERE bundle LIKE 'images/%'")
            if (im['images_bundles'] != images_expected
                    or im['manifest_bundles'] != out['bundles']
                    or im['texture_parity_mismatches'] != 0
                    or im['images_game_scripts'] != 0
                    or im['manifest_linked_bundles'] > im['manifest_bundles']
                    or im['manifest_linked_bundles'] > im['manifest_entity_links']
                    or im['manifest_code_literal_bundles'] > im['manifest_bundles']
                    or im['images_sprite_bundles'] > im['images_bundles']
                    or im['images_texture_bundles'] > im['images_bundles']
                    or im['images_monobehaviour_bundles'] > im['images_bundles']
                    or categories.get('images') != im['images_bundles']
                    or sum(categories.values()) != im['manifest_bundles']):
                raise ValueError(msg)
            anomalies = report.get('anomalies')
            if not isinstance(anomalies, list):
                raise ValueError(msg)
            out['images_manifest'] = {**im, 'anomalies': len(anomalies)}
        base_trace = DEST / 'base_trace_summary.json'
        if base_trace.exists():
            report = json.loads(base_trace.read_text())
            msg = 'Base trace catalog/metadata mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []):
                raise ValueError(msg)
            reasons = report.get('unsupported_reasons')
            if (not isinstance(reasons, dict)
                    or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                               for v in reasons.values())):
                raise ValueError(msg)
            bt_keys = ('base_files_with_controllers', 'base_controllers', 'total_clips',
                       'total_events', 'non_empty_events', 'distinct_methods',
                       'file_direct_matched_calls', 'file_inherited_only_calls',
                       'file_matched_calls', 'global_csharp_matched_calls', 'unmatched_calls',
                       'traced_default_entries', 'traced_trigger_paths', 'dispatched_calls')
            bt = {k: _require_nonneg_int(report, k, msg) for k in bt_keys}
            if (bt['file_direct_matched_calls'] + bt['file_inherited_only_calls'] != bt['file_matched_calls']
                    or bt['file_matched_calls'] > bt['non_empty_events']
                    or bt['global_csharp_matched_calls'] > bt['non_empty_events']
                    or bt['unmatched_calls'] > bt['non_empty_events']
                    or bt['non_empty_events'] > bt['total_events']
                    or bt['base_files_with_controllers'] > bt['base_controllers']
                    or ('base_assets' in out and (
                        bt['base_controllers'] != out['base_assets']['controllers']
                        or bt['total_clips'] != out['base_assets']['clips']
                        or bt['total_events'] != out['base_assets']['animation_events']))):
                raise ValueError(msg)
            out['base_traces'] = {**bt, 'unsupported_attempts': sum(reasons.values())}
        api_catalog = DEST / 'api_catalog_summary.json'
        if api_catalog.exists():
            report = json.loads(api_catalog.read_text())
            msg = 'API catalog metadata/digest mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('declarations_sha256') != decl.get('declarations_sha256')
                    or report.get('errors') != []):
                raise ValueError(msg)
            ac_keys = ('api_types', 'api_fields_total', 'api_fields_direct',
                       'api_fields_inferred', 'api_fields_unresolved', 'api_fields_typed',
                       'player_state_types', 'player_state_fields_total',
                       'player_state_fields_direct', 'player_state_fields_inferred',
                       'player_state_fields_unresolved', 'player_state_fields_typed',
                       'request_types', 'response_types', 'connection_types', 'paired_stems',
                       'request_response_stems', 'total_endpoint_literals', 'gameplay_endpoints',
                       'linked_gameplay_endpoints', 'linked_dto_endpoints',
                       'linked_connection_endpoints', 'linked_controller_only_endpoints',
                       'literal_only_gameplay_endpoints', 'non_gameplay_literals',
                       'save_t_tables', 'delta_fields_total', 'delta_fields_mapped',
                       'delta_fields_normalized_mapped', 'delta_fields_wrapper',
                       'delta_distinct_fields_total', 'delta_distinct_fields_mapped',
                       'delta_distinct_fields_normalized_mapped')
            ac = {k: _require_nonneg_int(report, k, msg) for k in ac_keys}
            if (ac['api_fields_direct'] + ac['api_fields_inferred'] != ac['api_fields_typed']
                    or ac['api_fields_typed'] + ac['api_fields_unresolved'] != ac['api_fields_total']
                    or ac['player_state_fields_direct'] + ac['player_state_fields_inferred']
                    != ac['player_state_fields_typed']
                    or ac['player_state_fields_typed'] + ac['player_state_fields_unresolved']
                    != ac['player_state_fields_total']
                    or ac['request_response_stems'] > ac['paired_stems']
                    or ac['request_response_stems'] > ac['request_types']
                    or ac['request_response_stems'] > ac['response_types']
                    or ac['paired_stems'] > ac['request_types'] + ac['response_types'] + ac['connection_types']
                    or ac['gameplay_endpoints'] + ac['non_gameplay_literals'] != ac['total_endpoint_literals']
                    or ac['linked_dto_endpoints'] + ac['linked_connection_endpoints']
                    + ac['linked_controller_only_endpoints'] != ac['linked_gameplay_endpoints']
                    or ac['linked_gameplay_endpoints'] + ac['literal_only_gameplay_endpoints']
                    != ac['gameplay_endpoints']
                    or ac['delta_fields_mapped'] > ac['delta_fields_normalized_mapped']
                    or ac['delta_fields_normalized_mapped'] > ac['delta_fields_total']
                    or ac['delta_fields_normalized_mapped'] + ac['delta_fields_wrapper']
                    > ac['delta_fields_total']
                    or ac['delta_distinct_fields_mapped'] > ac['delta_distinct_fields_normalized_mapped']
                    or ac['delta_distinct_fields_normalized_mapped'] > ac['delta_distinct_fields_total']
                    or ac['delta_distinct_fields_total'] > ac['delta_fields_total']
                    or ac['delta_distinct_fields_mapped'] > ac['delta_fields_mapped']
                    or ac['delta_distinct_fields_normalized_mapped']
                    > ac['delta_fields_normalized_mapped']):
                raise ValueError(msg)
            evidence_path = DEST / 'field_evidence.csv'
            if not evidence_path.is_file() or report.get('evidence_sha256') != sha(evidence_path.read_bytes()):
                raise ValueError(msg)
            schema_path = Path(__file__).with_name('offline_server') / 'schema.sql'
            if report.get('schema_sha256') != sha(schema_path.read_bytes()):
                raise ValueError(msg)
            api_db_path = DEST / 'api_catalog.sqlite3'
            if not api_db_path.is_file():
                raise ValueError(msg)
            with closing(sqlite3.connect(api_db_path.resolve().as_uri() + '?mode=ro', uri=True)) as api_db:
                api_db.execute('PRAGMA query_only=ON')
                expected_source = [(code['dmm_catalog'], code['dmm_metadata_sha256'],
                                    code['version'], decl.get('declarations_sha256'))]
                if api_db.execute('SELECT catalog,metadata,version,declarations_sha256 FROM source'
                                  ).fetchall() != expected_source:
                    raise ValueError(msg)
            out['api_catalog'] = ac
        semantics = DEST / 'semantics_summary.json'
        if semantics.exists():
            report = json.loads(semantics.read_text())
            msg = 'Semantics metadata/digest mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('declarations_sha256') != decl.get('declarations_sha256')
                    or report.get('errors') != []):
                raise ValueError(msg)
            sm_keys = ('sync_define_fields', 'sync_define_properties', 'sync_define_methods',
                       'sync_define_typed', 'sync_define_defaults_matched', 'sync_define_families',
                       'sync_define_runtime_known', 'sync_define_names_redacted',
                       'sync_define_families_with_redactions', 'populated_enums', 'enums_audited',
                       'master_tables_scanned', 'master_integer_columns_scanned',
                       'enum_column_matches', 'enum_unique_columns', 'enum_exact_subsets',
                       'enum_extra_db_code_matches', 'enum_disjoint_matches',
                       'relationships_total', 'unresolved_links_total',
                       'unresolved_resolved_alternate_table', 'unresolved_towerenemy_links',
                       'unresolved_orphan_links', 'unresolved_sentinel_links',
                       'gameplay_constants_audited')
            sm = {k: _require_nonneg_int(report, k, msg) for k in sm_keys}
            if (sm['sync_define_runtime_known'] != 0
                    or sm['sync_define_typed'] > sm['sync_define_fields']
                    or sm['sync_define_defaults_matched'] > sm['sync_define_fields']
                    or sm['sync_define_names_redacted'] > sm['sync_define_fields']
                    or sm['sync_define_families_with_redactions'] > sm['sync_define_families']
                    or sm['enums_audited'] > sm['populated_enums']
                    or sm['enum_unique_columns'] > sm['enum_column_matches']
                    or sm['enum_unique_columns'] > sm['master_integer_columns_scanned']
                    or sm['enum_exact_subsets'] + sm['enum_extra_db_code_matches']
                    + sm['enum_disjoint_matches'] != sm['enum_column_matches']
                    or sm['unresolved_towerenemy_links'] > sm['unresolved_resolved_alternate_table']
                    or sm['unresolved_resolved_alternate_table'] + sm['unresolved_orphan_links']
                    + sm['unresolved_sentinel_links'] != sm['unresolved_links_total']
                    or ('all_defaults' in out and sm['gameplay_constants_audited'] != out['all_defaults'])):
                raise ValueError(msg)
            out['semantics'] = sm
        ui_wiring = DEST / 'ui_wiring_summary.json'
        if ui_wiring.exists():
            report = json.loads(ui_wiring.read_text())
            msg = 'UI wiring catalog/metadata mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []):
                raise ValueError(msg)
            uw_keys = ('total_decoded_components', 'scene_decoded_components',
                       'prefab_decoded_components', 'base_decoded_components',
                       'persistent_event_calls', 'persistent_direct_calls',
                       'persistent_inherited_only_calls', 'persistent_resolved_calls',
                       'persistent_null_target_calls', 'persistent_unmatched_non_null_calls',
                       'persistent_edges_stored', 'persistent_edges_filtered',
                       'controller_graph_rows', 'controller_graph_filtered_rows',
                       'controller_graph_filtered_calls', 'distinct_source_classes',
                       'distinct_target_classes', 'total_anim_controllers',
                       'total_anim_events', 'anim_methods_filtered',
                       'gametext_setter_total', 'gametext_setters_stored',
                       'gametext_setters_filtered', 'gametext_setters_filtered_containers',
                       'gametext_setter_with_guid', 'gametext_setter_with_content',
                       'gametext_setter_gt_matches', 'scene_links_total',
                       'shared_classes_total', 'single_domain_classes',
                       'shared_classes_all_three', 'shared_classes_two_or_more')
            uw = {k: _require_nonneg_int(report, k, msg) for k in uw_keys}
            if (uw['scene_decoded_components'] + uw['prefab_decoded_components']
                    + uw['base_decoded_components'] != uw['total_decoded_components']
                    or uw['scene_decoded_components'] != out['decoded']
                    or uw['scene_links_total'] != out['links']
                    or uw['persistent_direct_calls'] + uw['persistent_inherited_only_calls']
                    != uw['persistent_resolved_calls']
                    or uw['persistent_resolved_calls'] + uw['persistent_null_target_calls']
                    + uw['persistent_unmatched_non_null_calls'] != uw['persistent_event_calls']
                    or uw['persistent_edges_stored'] + uw['persistent_edges_filtered']
                    != uw['persistent_event_calls']
                    or uw['gametext_setters_stored'] + uw['gametext_setters_filtered']
                    != uw['gametext_setter_total']
                    or uw['gametext_setters_filtered_containers'] > uw['gametext_setters_filtered']
                    or uw['gametext_setter_with_guid'] > uw['gametext_setter_total']
                    or uw['gametext_setter_with_content'] > uw['gametext_setter_total']
                    or uw['gametext_setter_gt_matches'] > uw['gametext_setter_with_guid']
                    or uw['single_domain_classes'] + uw['shared_classes_two_or_more']
                    != uw['shared_classes_total']
                    or not (uw['shared_classes_all_three'] <= uw['shared_classes_two_or_more']
                            <= uw['shared_classes_total'])
                    or ('prefab_recovery' in out
                        and uw['prefab_decoded_components'] != out['prefab_recovery']['decoded'])
                    or ('base_assets' in out
                        and uw['base_decoded_components'] != out['base_assets']['decoded'])
                    or ('media_ui' in out and 'base_assets' in out
                        and uw['total_anim_controllers']
                        != out['media_ui']['total_controllers_recovered'] + out['base_assets']['controllers'])
                    or ('battle_traces' in out and 'ui_traces' in out and 'base_traces' in out
                        and uw['total_anim_events']
                        != out['battle_traces']['events'] + out['ui_traces']['total_events']
                        + out['base_traces']['total_events'])):
                raise ValueError(msg)
            out['ui_wiring'] = uw
        scene_graph = DEST / 'scene_graph_summary.json'
        if scene_graph.exists():
            report = json.loads(scene_graph.read_text())
            msg = 'Scene graph catalog/metadata mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or isinstance(report.get('errors'), bool)
                    or report.get('errors') != 0):
                raise ValueError(msg)
            ui_nodes = report.get('ui_nodes')
            if not isinstance(ui_nodes, dict):
                raise ValueError(msg)
            ui_canvases = _require_nonneg_int(ui_nodes, 'Canvas', msg)
            ui_groups = _require_nonneg_int(ui_nodes, 'CanvasGroup', msg)
            ui_cameras = _require_nonneg_int(ui_nodes, 'Camera', msg)
            ui_animators = _require_nonneg_int(ui_nodes, 'Animator', msg)
            ui_total = _require_nonneg_int(ui_nodes, 'total', msg)
            if ui_canvases + ui_groups + ui_cameras + ui_animators != ui_total:
                raise ValueError(msg)
            sg_keys = ('scenes', 'total_objects', 'unique_object_types', 'game_objects',
                       'transforms', 'rect_transforms', 'components', 'roots', 'max_depth',
                       'monobehaviours', 'decoded_monobehaviours', 'external_entries',
                       'redacted_game_objects', 'redacted_mb_classes', 'redacted_mb_assemblies',
                       'redacted_scene_paths', 'redacted_external_paths', 'read_errors',
                       'parent_child_mismatches', 'cycles', 'component_backref_mismatches',
                       'monobehaviour_parity_mismatches', 'csharp_roundtrip_bytes',
                       'csharp_verified_scenes', 'csharp_verified_nodes',
                       'csharp_verified_components')
            sg = {k: _require_nonneg_int(report, k, msg) for k in sg_keys}
            dll_sha = report.get('csharp_dll_sha256')
            sg_verified_path = DEST / 'scene_graph/verified.json'
            sg_dll_path = DEST / 'scene_graph/SceneGraph.dll'
            if (not isinstance(dll_sha, str) or not dll_sha
                    or not sg_verified_path.is_file() or not sg_dll_path.is_file()):
                raise ValueError(msg)
            sg_ver = json.loads(sg_verified_path.read_text())
            scene_rows = db.execute('SELECT scene, path, digest FROM scenes.scenes ORDER BY scene').fetchall()
            expected_scenes_sha = sha(json.dumps(
                [[int(s), str(p), str(d)] for s, p, d in scene_rows],
                separators=(',', ':'),
            ).encode('utf-8'))
            if (not isinstance(sg_ver, dict)
                    or report.get('scenes_sha256') != expected_scenes_sha
                    or sg_ver.get('catalog') != code['dmm_catalog']
                    or sg_ver.get('metadata') != code['dmm_metadata_sha256']
                    or sg_ver.get('version') != code['version']
                    or sg_ver.get('dll_sha256') != dll_sha
                    or sha(sg_dll_path.read_bytes()) != dll_sha
                    or _require_nonneg_int(sg_ver, 'roundtrip_bytes', msg) != sg['csharp_roundtrip_bytes']
                    or _require_nonneg_int(sg_ver, 'scenes', msg) != sg['scenes']
                    or _require_nonneg_int(sg_ver, 'game_objects', msg) != sg['game_objects']
                    or _require_nonneg_int(sg_ver, 'transforms', msg) != sg['transforms']
                    or _require_nonneg_int(sg_ver, 'rect_transforms', msg) != sg['rect_transforms']
                    or _require_nonneg_int(sg_ver, 'roots', msg) != sg['roots']
                    or _require_nonneg_int(sg_ver, 'max_depth', msg) != sg['max_depth']
                    or _require_nonneg_int(sg_ver, 'components', msg) != sg['components']
                    or _require_nonneg_int(sg_ver, 'monobehaviours', msg) != sg['monobehaviours']
                    or _require_nonneg_int(sg_ver, 'externals', msg) != sg['external_entries']):
                raise ValueError(msg)
            if (sg['scenes'] != out['scenes']
                    or sg['game_objects'] != sg['transforms'] + sg['rect_transforms']
                    or sg['game_objects'] + sg['components'] != sg['total_objects']
                    or sg['monobehaviours'] != out['components']
                    or sg['decoded_monobehaviours'] != out['decoded']
                    or sg['read_errors'] != 0
                    or sg['parent_child_mismatches'] != 0
                    or sg['cycles'] != 0
                    or sg['component_backref_mismatches'] != 0
                    or sg['monobehaviour_parity_mismatches'] != 0
                    or sg['csharp_verified_scenes'] != sg['scenes']
                    or sg['csharp_verified_nodes'] != sg['game_objects']
                    or sg['csharp_verified_components'] != sg['components']
                    or sg['csharp_roundtrip_bytes'] <= 0):
                raise ValueError(msg)
            out['scene_graph'] = {
                **sg,
                'ui_nodes_total': ui_total,
                'canvases': ui_canvases,
                'canvas_groups': ui_groups,
                'cameras': ui_cameras,
                'animators': ui_animators,
                'csharp_dll_sha256': dll_sha,
            }
        resource_paths = DEST / 'resource_paths_summary.json'
        if resource_paths.exists():
            report = json.loads(resource_paths.read_text())
            msg = 'Resource paths catalog/metadata mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []):
                raise ValueError(msg)
            rp_keys = ('templates_total', 'resource_path_templates', 'other_path_templates',
                       'templates_filtered', 'templates_matched', 'templates_unmatched',
                       'templates_parameterized', 'templates_literal', 'bundles_total',
                       'bundles_matched', 'bundles_already_manifest_linked',
                       'bundles_newly_attributed', 'combined_attributed_bundles',
                       'template_match_rows', 'template_entity_links', 'template_entity_bundles')
            rp = {k: _require_nonneg_int(report, k, msg) for k in rp_keys}
            if (rp['bundles_total'] != out['bundles']
                    or rp['templates_matched'] + rp['templates_unmatched'] != rp['templates_total']
                    or rp['templates_parameterized'] + rp['templates_literal'] != rp['templates_total']
                    or rp['resource_path_templates'] + rp['other_path_templates'] != rp['templates_total']
                    or rp['bundles_already_manifest_linked'] + rp['bundles_newly_attributed']
                    != rp['bundles_matched']
                    or rp['bundles_matched'] > rp['bundles_total']
                    or rp['bundles_matched'] > rp['template_match_rows']
                    or rp['template_entity_bundles'] > rp['template_entity_links']
                    or rp['combined_attributed_bundles'] > rp['bundles_total']
                    or ('images_manifest' in out
                        and rp['combined_attributed_bundles']
                        != out['images_manifest']['manifest_linked_bundles']
                        + rp['bundles_newly_attributed'])):
                raise ValueError(msg)
            constants_path = DEST / 'gameplay/constants.csv'
            if constants_path.is_file() and report.get('constants_sha256') != sha(constants_path.read_bytes()):
                raise ValueError(msg)
            if images_manifest.is_file() and report.get('manifest_summary_sha256') != sha(images_manifest.read_bytes()):
                raise ValueError(msg)
            out['resource_paths'] = rp
        protocol_verified = DEST / 'protocol/verified.json'
        if protocol_verified.exists():
            report = json.loads(protocol_verified.read_text())
            msg = 'Protocol build metadata/digest mismatch or errors'
            pb_dll_path = DEST / 'protocol/Protocol.dll'
            dll_sha = report.get('dll_sha256') if isinstance(report, dict) else None
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('declarations_sha256') != decl.get('declarations_sha256')
                    or report.get('errors') != []
                    or not isinstance(dll_sha, str) or not dll_sha
                    or not pb_dll_path.is_file()
                    or sha(pb_dll_path.read_bytes()) != dll_sha):
                raise ValueError(msg)
            pb_keys = ('api_classes', 'player_state_classes', 'sync_define_classes',
                       'companion_classes', 'companion_enums', 'total_classes',
                       'compiler_generated_skipped', 'total_fields', 'typed_fields',
                       'scalar_string_fields', 'dto_ref_fields', 'typed_array_fields',
                       'enum_fields', 'opaque_json_fields', 'sync_define_fields_emitted',
                       'sync_define_typed_fields', 'sync_define_redacted_omitted',
                       'sync_define_filtered_omitted', 'registered_endpoints',
                       'verified_endpoints', 'registered_delta_channels',
                       'verified_delta_channels', 'roundtrip_verified_classes',
                       'roundtrip_verified_fields', 'roundtrip_verified_dto_refs',
                       'roundtrip_verified_arrays', 'roundtrip_verified_opaque',
                       'roundtrip_verified_enums', 'json_property_names_verified')
            pb = {k: _require_nonneg_int(report, k, msg) for k in pb_keys}
            collections_path = DEST / 'collections_summary.json'
            if (not collections_path.is_file()
                    or report.get('collections_sha256') != sha(collections_path.read_bytes())):
                raise ValueError(msg)
            metadata_db_path = OUT / 'extracted/metadata.sqlite3'
            if (not metadata_db_path.is_file()
                    or report.get('metadata_db_sha256') != sha(metadata_db_path.read_bytes())):
                raise ValueError(msg)
            if (pb['api_classes'] + pb['player_state_classes'] + pb['sync_define_classes']
                    + pb['companion_classes'] != pb['total_classes']
                    or pb['scalar_string_fields'] + pb['dto_ref_fields']
                    + pb['typed_array_fields'] + pb['enum_fields'] != pb['typed_fields']
                    or pb['typed_fields'] + pb['opaque_json_fields'] != pb['total_fields']
                    or pb['roundtrip_verified_classes'] != pb['total_classes']
                    or pb['roundtrip_verified_fields'] != pb['total_fields']
                    or pb['roundtrip_verified_dto_refs'] != pb['dto_ref_fields']
                    or pb['roundtrip_verified_arrays'] != pb['typed_array_fields']
                    or pb['roundtrip_verified_opaque'] != pb['opaque_json_fields']
                    or pb['roundtrip_verified_enums'] != pb['companion_enums']
                    or pb['verified_endpoints'] != pb['registered_endpoints']
                    or pb['verified_delta_channels'] != pb['registered_delta_channels']
                    or pb['json_property_names_verified'] != pb['total_fields']
                    or pb['sync_define_typed_fields'] > pb['sync_define_fields_emitted']
                    or ('api_catalog' in out and (
                        pb['registered_endpoints'] != out['api_catalog']['linked_gameplay_endpoints']
                        or pb['registered_delta_channels']
                        != out['api_catalog']['delta_fields_normalized_mapped']))
                    or ('semantics' in out and (
                        pb['sync_define_redacted_omitted']
                        != out['semantics']['sync_define_names_redacted']
                        or pb['sync_define_fields_emitted'] + pb['sync_define_redacted_omitted']
                        + pb['sync_define_filtered_omitted']
                        != out['semantics']['sync_define_fields']))):
                raise ValueError(msg)
            out['protocol_build'] = {**pb, 'dll_sha256': dll_sha}
        collections = DEST / 'collections_summary.json'
        if collections.exists():
            report = json.loads(collections.read_text())
            msg = 'Collections catalog/metadata mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('declarations_sha256') != decl.get('declarations_sha256')
                    or report.get('errors') != []):
                raise ValueError(msg)
            evidence_path = DEST / 'field_evidence.csv'
            if not evidence_path.is_file() or report.get('evidence_sha256') != sha(evidence_path.read_bytes()):
                raise ValueError(msg)
            col_keys = ('accepted_collection_indices', 'ambiguous_collection_indices',
                        'unmapped_wire_indices', 'skipped_uint8_indices',
                        'filtered_collection_indices', 'layouts_scanned',
                        'game_fields_covered', 'api_fields_covered',
                        'player_state_fields_covered', 'sync_define_fields_covered',
                        'sync_define_total_typed_with_collections', 'field_uses_matched',
                        'field_uses_stored', 'field_uses_filtered')
            col = {k: _require_nonneg_int(report, k, msg) for k in col_keys}
            if (col['ambiguous_collection_indices'] != 0
                    or col['layouts_scanned'] != out['layouts']
                    or col['field_uses_stored'] + col['field_uses_filtered']
                    != col['field_uses_matched']
                    or ('semantics' in out and (
                        col['sync_define_total_typed_with_collections']
                        != out['semantics']['sync_define_typed'] + col['sync_define_fields_covered']
                        or col['sync_define_total_typed_with_collections']
                        > out['semantics']['sync_define_fields']))):
                raise ValueError(msg)
            col_db_path = DEST / 'collections.sqlite3'
            col_csv_path = DEST / 'collection_elements.csv'
            if not col_db_path.is_file() or not col_csv_path.is_file():
                raise ValueError(msg)
            with closing(sqlite3.connect(col_db_path.resolve().as_uri() + '?mode=ro', uri=True)) as col_db:
                col_db.execute('PRAGMA query_only=ON')
                expected_col_src = [(code['dmm_catalog'], code['dmm_metadata_sha256'],
                                     code['version'], decl.get('declarations_sha256'),
                                     report.get('evidence_sha256'))]
                if (col_db.execute('SELECT catalog,metadata,version,declarations_sha256,evidence_sha256 FROM source'
                                   ).fetchall() != expected_col_src
                        or col_db.execute(
                            'SELECT count(*) FROM collection_types WHERE is_accepted NOT IN (0, 1) OR is_accepted IS NULL'
                        ).fetchone()[0] != 0
                        or col_db.execute(
                            "SELECT count(*) FROM collection_types WHERE is_accepted = 1 AND (element_type IS NULL OR trim(element_type) = '')"
                        ).fetchone()[0] != 0):
                    raise ValueError(msg)
                accepted_rows = col_db.execute(
                    'SELECT type_index, element_type FROM collection_types WHERE is_accepted = 1'
                ).fetchall()
                accepted_map = dict(accepted_rows)
                if (len(accepted_rows) != len(accepted_map)
                        or len(accepted_map) != col['accepted_collection_indices']
                        or col_db.execute('SELECT count(*) FROM collection_field_uses').fetchone()[0]
                        != col['field_uses_stored']):
                    raise ValueError(msg)
                scope_counts = dict(col_db.execute(
                    'SELECT scope, count(*) FROM collection_field_uses GROUP BY scope'
                ).fetchall())
                if (scope_counts.get('assembly_csharp', 0) != col['game_fields_covered']
                        or scope_counts.get('api', 0) != col['api_fields_covered']
                        or scope_counts.get('player_state', 0) != col['player_state_fields_covered']
                        or scope_counts.get('sync_define', 0) != col['sync_define_fields_covered']):
                    raise ValueError(msg)
            expected_col_header = ['type_index', 'wire_element_type', 'element_type',
                                   'container_kind', 'witness_count', 'game_fields',
                                   'api_fields', 'player_state_fields', 'sync_define_fields']
            with col_csv_path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.DictReader(stream)
                if reader.fieldnames != expected_col_header:
                    raise ValueError(msg)
                csv_rows = list(reader)
            try:
                csv_pairs = {(int(r['type_index']), r['element_type']) for r in csv_rows}
            except (TypeError, ValueError) as exc:
                raise ValueError(msg) from exc
            if len(csv_rows) != col['accepted_collection_indices'] or csv_pairs != set(accepted_map.items()):
                raise ValueError(msg)
            out['collections'] = col
        pg_manifest_sha = None
        prefab_graph = DEST / 'prefab_graph_summary.json'
        if prefab_graph.exists():
            report = json.loads(prefab_graph.read_text())
            msg = 'Prefab graph catalog/metadata mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []):
                raise ValueError(msg)
            ui_nodes = report.get('ui_nodes')
            if not isinstance(ui_nodes, dict):
                raise ValueError(msg)
            ui_canvases = _require_nonneg_int(ui_nodes, 'Canvas', msg)
            ui_groups = _require_nonneg_int(ui_nodes, 'CanvasGroup', msg)
            ui_cameras = _require_nonneg_int(ui_nodes, 'Camera', msg)
            ui_animators = _require_nonneg_int(ui_nodes, 'Animator', msg)
            ui_total = _require_nonneg_int(ui_nodes, 'total', msg)
            if ui_canvases + ui_groups + ui_cameras + ui_animators != ui_total:
                raise ValueError(msg)
            pg_keys = ('bundles', 'script_bearing_bundles', 'zero_go_bundles', 'total_objects',
                       'unique_object_types', 'game_objects', 'transforms', 'rect_transforms',
                       'components', 'roots', 'max_depth', 'monobehaviours',
                       'target_monobehaviours', 'redacted_game_objects',
                       'empty_named_game_objects', 'redacted_bundle_paths', 'read_errors',
                       'parent_child_mismatches', 'cycles', 'component_backref_mismatches',
                       'target_parity_mismatches', 'csharp_roundtrip_bytes',
                       'csharp_verified_bundles', 'csharp_verified_game_objects',
                       'csharp_verified_monobehaviours')
            pg = {k: _require_nonneg_int(report, k, msg) for k in pg_keys}
            dll_sha = report.get('csharp_dll_sha256')
            pg_verified_path = DEST / 'prefab_graph/verified.json'
            pg_dll_path = DEST / 'prefab_graph/PrefabGraph.dll'
            if (not isinstance(dll_sha, str) or not dll_sha
                    or not pg_verified_path.is_file() or not pg_dll_path.is_file()):
                raise ValueError(msg)
            pg_ver = json.loads(pg_verified_path.read_text())
            if (not isinstance(pg_ver, dict)
                    or pg_ver.get('catalog') != code['dmm_catalog']
                    or pg_ver.get('metadata') != code['dmm_metadata_sha256']
                    or pg_ver.get('version') != code['version']
                    or pg_ver.get('dll_sha256') != dll_sha
                    or sha(pg_dll_path.read_bytes()) != dll_sha
                    or _require_nonneg_int(pg_ver, 'roundtrip_bytes', msg) != pg['csharp_roundtrip_bytes']
                    or _require_nonneg_int(pg_ver, 'bundles', msg) != pg['bundles']
                    or _require_nonneg_int(pg_ver, 'game_objects', msg) != pg['game_objects']
                    or _require_nonneg_int(pg_ver, 'transforms', msg) != pg['transforms']
                    or _require_nonneg_int(pg_ver, 'rect_transforms', msg) != pg['rect_transforms']
                    or _require_nonneg_int(pg_ver, 'roots', msg) != pg['roots']
                    or _require_nonneg_int(pg_ver, 'max_depth', msg) != pg['max_depth']
                    or _require_nonneg_int(pg_ver, 'monobehaviours', msg) != pg['monobehaviours']
                    or _require_nonneg_int(pg_ver, 'target_monobehaviours', msg) != pg['target_monobehaviours']):
                raise ValueError(msg)
            bundle_cols = {r[1] for r in db.execute('PRAGMA assets.table_info(bundles)')}
            if 'digest' not in bundle_cols:
                raise ValueError(msg)
            prefab_rows = db.execute(
                "SELECT bundle, digest FROM assets.bundles WHERE bundle LIKE 'prefabs/%' ORDER BY bundle"
            ).fetchall()
            expected_pm_sha = sha(json.dumps(
                [[i, b, d] for i, (b, d) in enumerate(prefab_rows)],
                separators=(',', ':'),
            ).encode('utf-8'))
            if report.get('prefabs_manifest_sha256') != expected_pm_sha:
                raise ValueError(msg)
            pg_db_path = DEST / 'prefab_graph.sqlite3'
            pg_csv_path = DEST / 'prefab_hierarchy_summary.csv'
            if not pg_db_path.is_file() or not pg_csv_path.is_file():
                raise ValueError(msg)
            with closing(sqlite3.connect(pg_db_path.resolve().as_uri() + '?mode=ro', uri=True)) as pg_db:
                pg_db.execute('PRAGMA query_only=ON')
                expected_pg_src = [(code['dmm_catalog'], code['dmm_metadata_sha256'],
                                    code['version'], report.get('prefabs_manifest_sha256'))]
                if pg_db.execute('SELECT catalog,metadata,version,prefabs_manifest_sha256 FROM source'
                                 ).fetchall() != expected_pg_src:
                    raise ValueError(msg)
                expected_agg = (
                    pg['bundles'], pg['total_objects'], pg['game_objects'], pg['transforms'],
                    pg['rect_transforms'], pg['components'], pg['roots'], pg['max_depth'],
                    pg['monobehaviours'], pg['target_monobehaviours'], ui_canvases, ui_groups,
                    ui_cameras, ui_animators, pg['redacted_game_objects'],
                    pg['redacted_bundle_paths'], pg['script_bearing_bundles'],
                    pg['zero_go_bundles'],
                )
                actual_agg = pg_db.execute("""
                    SELECT count(*), coalesce(sum(total_objects),0), coalesce(sum(game_objects),0),
                           coalesce(sum(transforms),0), coalesce(sum(rect_transforms),0),
                           coalesce(sum(components),0), coalesce(sum(roots),0),
                           coalesce(max(max_depth),0), coalesce(sum(monobehaviours),0),
                           coalesce(sum(target_monobehaviours),0), coalesce(sum(canvases),0),
                           coalesce(sum(canvas_groups),0), coalesce(sum(cameras),0),
                           coalesce(sum(animators),0), coalesce(sum(redacted_game_objects),0),
                           coalesce(sum(bundle_redacted),0),
                           coalesce(sum(CASE WHEN target_monobehaviours > 0 THEN 1 ELSE 0 END),0),
                           coalesce(sum(CASE WHEN game_objects = 0 THEN 1 ELSE 0 END),0)
                    FROM prefab_bundles
                """).fetchone()
                if (actual_agg != expected_agg
                        or pg_db.execute('SELECT count(*) FROM object_counts').fetchone()[0]
                        != pg['unique_object_types']):
                    raise ValueError(msg)
            expected_pg_header = ['bundle_idx', 'bundle', 'total_objects', 'game_objects',
                                  'roots', 'max_depth', 'transforms', 'rect_transforms',
                                  'monobehaviours', 'target_monobehaviours',
                                  'redacted_game_objects']
            with pg_csv_path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.DictReader(stream)
                if reader.fieldnames != expected_pg_header:
                    raise ValueError(msg)
                csv_count = 0
                csv_sums = [0] * 8
                csv_max_depth = 0
                sum_cols = ('total_objects', 'game_objects', 'roots', 'transforms',
                            'rect_transforms', 'monobehaviours', 'target_monobehaviours',
                            'redacted_game_objects')
                try:
                    for row in reader:
                        csv_count += 1
                        for idx, col_name in enumerate(sum_cols):
                            csv_sums[idx] += int(row[col_name])
                        depth = int(row['max_depth'])
                        if depth > csv_max_depth:
                            csv_max_depth = depth
                except (TypeError, ValueError) as exc:
                    raise ValueError(msg) from exc
            if (csv_count != pg['bundles']
                    or csv_max_depth != pg['max_depth']
                    or tuple(csv_sums) != (
                        pg['total_objects'], pg['game_objects'], pg['roots'],
                        pg['transforms'], pg['rect_transforms'], pg['monobehaviours'],
                        pg['target_monobehaviours'], pg['redacted_game_objects'],
                    )):
                raise ValueError(msg)
            if (pg['bundles'] != out['prefabs']
                    or pg['script_bearing_bundles'] > pg['bundles']
                    or pg['zero_go_bundles'] > pg['bundles']
                    or pg['game_objects'] != pg['transforms'] + pg['rect_transforms']
                    or pg['game_objects'] + pg['components'] > pg['total_objects']
                    or pg['target_monobehaviours'] > pg['monobehaviours']
                    or pg['read_errors'] != 0
                    or pg['parent_child_mismatches'] != 0
                    or pg['cycles'] != 0
                    or pg['component_backref_mismatches'] != 0
                    or pg['target_parity_mismatches'] != 0
                    or pg['csharp_verified_bundles'] != pg['bundles']
                    or pg['csharp_verified_game_objects'] != pg['game_objects']
                    or pg['csharp_verified_monobehaviours'] != pg['monobehaviours']
                    or pg['csharp_roundtrip_bytes'] <= 0
                    or ('prefab_recovery' in out and (
                        pg['script_bearing_bundles'] != out['prefab_recovery']['bundles']
                        or pg['target_monobehaviours'] != out['prefab_recovery']['decoded']))):
                raise ValueError(msg)
            pg_manifest_sha = report.get('prefabs_manifest_sha256')
            out['prefab_graph'] = {
                **pg,
                'ui_nodes_total': ui_total,
                'canvases': ui_canvases,
                'canvas_groups': ui_groups,
                'cameras': ui_cameras,
                'animators': ui_animators,
                'csharp_dll_sha256': dll_sha,
            }
        audio_runtime = DEST / 'audio_runtime_summary.json'
        if audio_runtime.exists():
            report = json.loads(audio_runtime.read_text())
            msg = 'Audio runtime catalog/metadata mismatch or errors'
            ar_verified_path = DEST / 'audio_runtime/verified.json'
            ar_dll_path = DEST / 'audio_runtime/AudioVideoRuntime.dll'
            dll_sha = report.get('dll_sha256') if isinstance(report, dict) else None
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []
                    or not isinstance(dll_sha, str) or not dll_sha
                    or not ar_verified_path.is_file() or not ar_dll_path.is_file()
                    or sha(ar_dll_path.read_bytes()) != dll_sha):
                raise ValueError(msg)
            ar_ver = json.loads(ar_verified_path.read_text())
            if not isinstance(ar_ver, dict) or not _strict_json_equal(ar_ver, report):
                raise ValueError(msg)
            ar_keys = ('acf_tables', 'acf_rows', 'streaming_sheets', 'streaming_cues',
                       'streaming_waveforms', 'plain_hca', 'protected_hca',
                       'bundle_files', 'bundle_sheets', 'bundle_cues', 'bundle_waveforms',
                       'bundle_plain_hca', 'bundle_protected_hca', 'bundle_anomalies',
                       'total_sheets', 'total_cues', 'total_waveforms',
                       'hca_header_crc_ok', 'hca_header_crc_bad',
                       'usm_size', 'usm_chunks', 'usm_aligned', 'usm_streams',
                       'usm_chunk_groups', 'usm_hca_ciph', 'usm_hca_frames',
                       'usm_hca_frame_crc_ok', 'usm_hca_frame_crc_bad',
                       'usm_vp9_frames', 'usm_vp9_intra_frames', 'usm_vp9_inter_frames',
                       'usm_vp9_width', 'usm_vp9_height', 'usm_vp9_errors',
                       'pcm_waveforms_decoded', 'pcm_usm_frames_decoded',
                       'pcm_total_frames_decoded', 'pcm_total_samples_decoded',
                       'pcm_non_silent_waveforms', 'pcm_usm_non_silent',
                       'pcm_decode_errors', 'pcm_non_finite_samples',
                       'parity_mismatches')
            ar = {k: _require_nonneg_int(report, k, msg) for k in ar_keys}
            for k in ar_keys:
                _require_nonneg_int(ar_ver, k, msg)
            pcm_digest = report.get('pcm_digest')
            if (not _is_sha256(pcm_digest)
                    or ar['plain_hca'] + ar['protected_hca'] != ar['streaming_waveforms']
                    or ar['protected_hca'] != 0
                    or ar['bundle_plain_hca'] + ar['bundle_protected_hca'] != ar['bundle_waveforms']
                    or ar['bundle_protected_hca'] != 0
                    or ar['streaming_sheets'] + ar['bundle_sheets'] != ar['total_sheets']
                    or ar['streaming_cues'] + ar['bundle_cues'] != ar['total_cues']
                    or ar['streaming_waveforms'] + ar['bundle_waveforms'] != ar['total_waveforms']
                    or ar['hca_header_crc_ok'] != ar['total_waveforms']
                    or ar['hca_header_crc_bad'] != 0
                    or ar['usm_aligned'] not in (0, 1)
                    or ar['usm_hca_ciph'] != 0
                    or ar['usm_hca_frame_crc_ok'] != ar['usm_hca_frames']
                    or ar['usm_hca_frame_crc_bad'] != 0
                    or ar['usm_vp9_intra_frames'] + ar['usm_vp9_inter_frames'] != ar['usm_vp9_frames']
                    or ar['usm_vp9_errors'] != 0
                    or ar['pcm_waveforms_decoded'] != ar['total_waveforms']
                    or ar['pcm_usm_frames_decoded'] != ar['usm_hca_frames']
                    or ar['pcm_total_frames_decoded'] < ar['pcm_usm_frames_decoded']
                    or (ar['pcm_waveforms_decoded'] > 0
                        and ar['pcm_total_frames_decoded'] <= ar['pcm_usm_frames_decoded'])
                    or ar['pcm_total_samples_decoded'] <= 0
                    or ar['pcm_non_silent_waveforms'] == 0
                    or ar['pcm_non_silent_waveforms'] > ar['pcm_waveforms_decoded']
                    or ar['pcm_usm_non_silent'] != 1
                    or ar['pcm_decode_errors'] != 0
                    or ar['pcm_non_finite_samples'] != 0
                    or ar['parity_mismatches'] != 0
                    or 'audio_video' not in out
                    or ar['acf_tables'] != out['audio_video']['acf_tables']
                    or ar['acf_rows'] != out['audio_video']['acf_rows']
                    or ar['streaming_sheets'] != out['audio_video']['streaming_sheets']
                    or ar['bundle_files'] != out['audio_video']['sound_bundles']
                    or ar['bundle_sheets'] != out['audio_video']['bundle_sheets']
                    or ar['total_sheets'] != out['audio_video']['sheets']
                    or ar['total_cues'] != out['audio_video']['cues']
                    or ar['total_waveforms'] != out['audio_video']['waveforms']
                    or ar['bundle_anomalies'] != out['audio_video']['anomalies']
                    or ar['usm_chunks'] != out['audio_video']['usm_chunks']
                    or ar['usm_size'] != out['audio_video']['usm_size']
                    or ar['usm_aligned'] != out['audio_video']['usm_aligned']):
                raise ValueError(msg)
            out['audio_runtime'] = {**ar, 'pcm_digest': pcm_digest, 'dll_sha256': dll_sha}
        animator_runtime = DEST / 'animator_runtime_summary.json'
        if animator_runtime.exists():
            report = json.loads(animator_runtime.read_text())
            msg = 'Animator runtime catalog/metadata mismatch or errors'
            an_verified_path = DEST / 'animator_runtime/verified.json'
            an_dll_path = DEST / 'animator_runtime/AnimatorRuntime.dll'
            dll_sha = report.get('dll_sha256') if isinstance(report, dict) else None
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []
                    or not isinstance(dll_sha, str) or not dll_sha
                    or not an_verified_path.is_file() or not an_dll_path.is_file()
                    or sha(an_dll_path.read_bytes()) != dll_sha):
                raise ValueError(msg)
            an_ver = json.loads(an_verified_path.read_text())
            if not isinstance(an_ver, dict) or not _strict_json_equal(an_ver, report):
                raise ValueError(msg)
            an_keys = ('roundtrip_bytes', 'total_controllers', 'total_clips', 'total_events',
                       'total_dispatched', 'redacted_strings', 'distinct_redactions',
                       'parity_mismatches')
            an = {k: _require_nonneg_int(report, k, msg) for k in an_keys}
            for k in an_keys:
                _require_nonneg_int(an_ver, k, msg)
            domain_specs = (
                ('battle', ('bundles', 'bundles_with_controllers', 'machines', 'clips', 'events',
                            'character_attempts', 'character_executed', 'command_attempts',
                            'command_executed', 'automatic_exits', 'conditional_exits',
                            'callbacks_dispatched')),
                ('ui', ('bundles', 'controllers', 'clips', 'events', 'non_empty_events',
                        'any_state_edges', 'traced_default_entries', 'traced_trigger_paths',
                        'automatic_exits', 'conditional_exits', 'dispatched_calls',
                        'distinct_methods', 'unsupported')),
                ('base', ('bundles', 'controllers', 'clips', 'events', 'non_empty_events',
                          'any_state_edges', 'traced_default_entries', 'traced_trigger_paths',
                          'automatic_exits', 'conditional_exits', 'dispatched_calls',
                          'distinct_methods', 'unsupported')),
            )
            domains = {}
            for dname, dkeys in domain_specs:
                sub = report.get(dname)
                if not isinstance(sub, dict):
                    raise ValueError(msg)
                domains[dname] = {k: _require_nonneg_int(sub, k, msg) for k in dkeys}
            bt, ut, btr = domains['battle'], domains['ui'], domains['base']
            if (an['parity_mismatches'] != 0
                    or an['roundtrip_bytes'] <= 0
                    or bt['machines'] + ut['controllers'] + btr['controllers'] != an['total_controllers']
                    or bt['clips'] + ut['clips'] + btr['clips'] != an['total_clips']
                    or bt['events'] + ut['events'] + btr['events'] != an['total_events']
                    or bt['callbacks_dispatched'] + ut['dispatched_calls'] + btr['dispatched_calls']
                    != an['total_dispatched']
                    or ('battle_traces' in out and (
                        bt['machines'] != out['battle_traces']['machines']
                        or bt['clips'] != out['battle_traces']['clips']
                        or bt['events'] != out['battle_traces']['events']
                        or bt['callbacks_dispatched'] != out['battle_traces']['callbacks_dispatched']))
                    or ('ui_traces' in out and (
                        ut['controllers'] != out['ui_traces']['ui_controllers']
                        or ut['events'] != out['ui_traces']['total_events']
                        or ut['dispatched_calls'] != out['ui_traces']['dispatched_calls']
                        or ut['unsupported'] != out['ui_traces']['unsupported_attempts']))
                    or ('base_traces' in out and (
                        btr['controllers'] != out['base_traces']['base_controllers']
                        or btr['clips'] != out['base_traces']['total_clips']
                        or btr['events'] != out['base_traces']['total_events']
                        or btr['dispatched_calls'] != out['base_traces']['dispatched_calls']
                        or btr['unsupported'] != out['base_traces']['unsupported_attempts']))):
                raise ValueError(msg)
            out['animator_runtime'] = {**an, **domains, 'dll_sha256': dll_sha}
        bg_manifest_sha = None
        base_graph = DEST / 'base_graph_summary.json'
        if base_graph.exists():
            report = json.loads(base_graph.read_text())
            msg = 'Base graph catalog/metadata mismatch or errors'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []):
                raise ValueError(msg)
            ui_nodes = report.get('ui_nodes')
            if not isinstance(ui_nodes, dict):
                raise ValueError(msg)
            ui_canvases = _require_nonneg_int(ui_nodes, 'Canvas', msg)
            ui_groups = _require_nonneg_int(ui_nodes, 'CanvasGroup', msg)
            ui_cameras = _require_nonneg_int(ui_nodes, 'Camera', msg)
            ui_animators = _require_nonneg_int(ui_nodes, 'Animator', msg)
            ui_total = _require_nonneg_int(ui_nodes, 'total', msg)
            if ui_canvases + ui_groups + ui_cameras + ui_animators != ui_total:
                raise ValueError(msg)
            bg_keys = ('allowlisted_files', 'binary_files', 'json_manifests', 'total_objects',
                       'unique_object_types', 'game_objects', 'transforms', 'rect_transforms',
                       'components', 'roots', 'max_depth', 'monobehaviours',
                       'decoded_monobehaviours', 'external_entries', 'redacted_files',
                       'redacted_game_objects', 'redacted_mb_assemblies', 'redacted_mb_classes',
                       'redacted_externals', 'csharp_roundtrip_bytes', 'csharp_verified_files',
                       'csharp_verified_game_objects', 'csharp_verified_monobehaviours',
                       'read_errors', 'parent_child_mismatches', 'cycles',
                       'component_backref_mismatches', 'monobehaviour_parity_mismatches')
            bg = {k: _require_nonneg_int(report, k, msg) for k in bg_keys}
            dll_sha = report.get('csharp_dll_sha256')
            bm_sha = report.get('base_manifest_sha256')
            bg_verified_path = DEST / 'base_graph/verified.json'
            bg_dll_path = DEST / 'base_graph/BaseGraph.dll'
            bg_db_path = DEST / 'base_graph.sqlite3'
            bg_csv_path = DEST / 'base_hierarchy_summary.csv'
            if (not isinstance(dll_sha, str) or not dll_sha
                    or not isinstance(bm_sha, str) or not bm_sha
                    or not bg_verified_path.is_file() or not bg_dll_path.is_file()
                    or not bg_db_path.is_file() or not bg_csv_path.is_file()
                    or sha(bg_dll_path.read_bytes()) != dll_sha):
                raise ValueError(msg)
            bg_ver = json.loads(bg_verified_path.read_text())
            if (not isinstance(bg_ver, dict)
                    or bg_ver.get('catalog') != code['dmm_catalog']
                    or bg_ver.get('metadata') != code['dmm_metadata_sha256']
                    or bg_ver.get('version') != code['version']
                    or bg_ver.get('base_manifest_sha256') != bm_sha
                    or bg_ver.get('dll_sha256') != dll_sha
                    or _require_nonneg_int(bg_ver, 'files', msg) != bg['binary_files']
                    or _require_nonneg_int(bg_ver, 'game_objects', msg) != bg['game_objects']
                    or _require_nonneg_int(bg_ver, 'transforms', msg) != bg['transforms']
                    or _require_nonneg_int(bg_ver, 'rect_transforms', msg) != bg['rect_transforms']
                    or _require_nonneg_int(bg_ver, 'roots', msg) != bg['roots']
                    or _require_nonneg_int(bg_ver, 'max_depth', msg) != bg['max_depth']
                    or _require_nonneg_int(bg_ver, 'components', msg) != bg['components']
                    or _require_nonneg_int(bg_ver, 'monobehaviours', msg) != bg['monobehaviours']
                    or _require_nonneg_int(bg_ver, 'externals', msg) != bg['external_entries']
                    or _require_nonneg_int(bg_ver, 'roundtrip_bytes', msg) != bg['csharp_roundtrip_bytes']):
                raise ValueError(msg)
            if (bg['binary_files'] + bg['json_manifests'] != bg['allowlisted_files']
                    or bg['game_objects'] != bg['transforms'] + bg['rect_transforms']
                    or bg['read_errors'] != 0
                    or bg['parent_child_mismatches'] != 0
                    or bg['cycles'] != 0
                    or bg['component_backref_mismatches'] != 0
                    or bg['monobehaviour_parity_mismatches'] != 0
                    or bg['csharp_roundtrip_bytes'] <= 0
                    or bg['csharp_verified_files'] != bg['binary_files']
                    or bg['csharp_verified_game_objects'] != bg['game_objects']
                    or bg['csharp_verified_monobehaviours'] != bg['monobehaviours']
                    or ('base_assets' in out and (
                        bg['allowlisted_files'] != out['base_assets']['files']
                        or bg['total_objects'] != out['base_assets']['total_objects']
                        or bg['monobehaviours'] != out['base_assets']['components']
                        or bg['decoded_monobehaviours'] != out['base_assets']['decoded']))):
                raise ValueError(msg)
            with closing(sqlite3.connect(bg_db_path.resolve().as_uri() + '?mode=ro', uri=True)) as bg_db:
                bg_db.execute('PRAGMA query_only=ON')
                expected_bg_src = [(code['dmm_catalog'], code['dmm_metadata_sha256'],
                                    code['version'], bm_sha)]
                if bg_db.execute('SELECT catalog,metadata,version,base_manifest_sha256 FROM source'
                                 ).fetchall() != expected_bg_src:
                    raise ValueError(msg)
                bf_rows = bg_db.execute(
                    'SELECT file_idx, file, file_redacted, sha256, is_binary FROM base_files ORDER BY file_idx'
                ).fetchall()
                if (len(bf_rows) != bg['allowlisted_files']
                        or sum(r[4] == 1 for r in bf_rows) != bg['binary_files']):
                    raise ValueError(msg)
                base_assets_db_path = DEST / 'base_assets.sqlite3'
                if not base_assets_db_path.is_file():
                    raise ValueError(msg)
                with closing(sqlite3.connect(base_assets_db_path.resolve().as_uri() + '?mode=ro', uri=True)) as ba_db:
                    ba_db.execute('PRAGMA query_only=ON')
                    ba_files = dict(ba_db.execute('SELECT file, sha256 FROM files').fetchall())
                if len(ba_files) != len(bf_rows):
                    raise ValueError(msg)
                for _, fname, red, digest, _ in bf_rows:
                    if red == 0 and ba_files.get(fname) != digest:
                        raise ValueError(msg)
                if bg['redacted_files'] == 0:
                    expected_bm_sha = sha(json.dumps(
                        [[idx, fname, digest] for idx, fname, _, digest, _ in bf_rows],
                        separators=(',', ':'),
                    ).encode('utf-8'))
                    if expected_bm_sha != bm_sha:
                        raise ValueError(msg)
                expected_bg_agg = (
                    bg['total_objects'], bg['game_objects'], bg['transforms'],
                    bg['rect_transforms'], bg['components'], bg['roots'], bg['max_depth'],
                    bg['monobehaviours'], bg['decoded_monobehaviours'],
                    ui_canvases, ui_groups, ui_cameras, ui_animators, bg['external_entries'],
                )
                actual_bg_agg = bg_db.execute("""
                    SELECT coalesce(sum(total_objects),0), coalesce(sum(game_objects),0),
                           coalesce(sum(transforms),0), coalesce(sum(rect_transforms),0),
                           coalesce(sum(components),0), coalesce(sum(roots),0),
                           coalesce(max(max_depth),0), coalesce(sum(monobehaviours),0),
                           coalesce(sum(decoded_monobehaviours),0), coalesce(sum(canvases),0),
                           coalesce(sum(canvas_groups),0), coalesce(sum(cameras),0),
                           coalesce(sum(animators),0), coalesce(sum(external_count),0)
                    FROM base_files WHERE is_binary = 1
                """).fetchone()
                if (actual_bg_agg != expected_bg_agg
                        or bg_db.execute('SELECT count(DISTINCT type_name) FROM object_counts').fetchone()[0]
                        != bg['unique_object_types']):
                    raise ValueError(msg)
            expected_bg_header = ['file_idx', 'file', 'file_redacted', 'sha256', 'bytes',
                                  'is_binary', 'total_objects', 'game_objects', 'roots',
                                  'max_depth', 'transforms', 'rect_transforms', 'components',
                                  'monobehaviours', 'decoded_monobehaviours', 'canvases',
                                  'canvas_groups', 'cameras', 'animators', 'external_count']
            with bg_csv_path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.DictReader(stream)
                if reader.fieldnames != expected_bg_header:
                    raise ValueError(msg)
                csv_count = 0
                sum_cols = ('total_objects', 'game_objects', 'roots', 'transforms',
                            'rect_transforms', 'components', 'monobehaviours',
                            'decoded_monobehaviours', 'canvases', 'canvas_groups',
                            'cameras', 'animators', 'external_count')
                csv_sums = [0] * len(sum_cols)
                csv_max_depth = 0
                try:
                    for row in reader:
                        csv_count += 1
                        for idx, col_name in enumerate(sum_cols):
                            csv_sums[idx] += int(row[col_name])
                        depth = int(row['max_depth'])
                        if depth > csv_max_depth:
                            csv_max_depth = depth
                except (TypeError, ValueError) as exc:
                    raise ValueError(msg) from exc
            if (csv_count != bg['binary_files']
                    or csv_max_depth != bg['max_depth']
                    or tuple(csv_sums) != (
                        bg['total_objects'], bg['game_objects'], bg['roots'],
                        bg['transforms'], bg['rect_transforms'], bg['components'],
                        bg['monobehaviours'], bg['decoded_monobehaviours'],
                        ui_canvases, ui_groups, ui_cameras, ui_animators,
                        bg['external_entries'],
                    )):
                raise ValueError(msg)
            bg_manifest_sha = bm_sha
            out['base_graph'] = {
                **bg,
                'ui_nodes_total': ui_total,
                'canvases': ui_canvases,
                'canvas_groups': ui_groups,
                'cameras': ui_cameras,
                'animators': ui_animators,
                'csharp_dll_sha256': dll_sha,
            }
        ui_scene_runtime = DEST / 'ui_scene_runtime_summary.json'
        if ui_scene_runtime.exists():
            report = json.loads(ui_scene_runtime.read_text())
            msg = 'UI scene runtime catalog/metadata mismatch or errors'
            us_verified_path = DEST / 'ui_scene_runtime/verified.json'
            us_dll_path = DEST / 'ui_scene_runtime/UiSceneRuntime.dll'
            dll_sha = report.get('dll_sha256') if isinstance(report, dict) else None
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []
                    or not _is_sha256(dll_sha)
                    or not us_verified_path.is_file() or not us_dll_path.is_file()
                    or sha(us_dll_path.read_bytes()) != dll_sha):
                raise ValueError(msg)
            us_ver = json.loads(us_verified_path.read_text())
            if not isinstance(us_ver, dict) or not _strict_json_equal(us_ver, report):
                raise ValueError(msg)
            scene_rows = db.execute('SELECT scene, path, digest FROM scenes.scenes ORDER BY scene').fetchall()
            expected_scenes_sha = sha(json.dumps(
                [[int(s), str(p), str(d)] for s, p, d in scene_rows],
                separators=(',', ':'),
            ).encode('utf-8'))
            if (report.get('scenes_sha256') != expected_scenes_sha
                    or bg_manifest_sha is None
                    or report.get('base_manifest_sha256') != bg_manifest_sha
                    or pg_manifest_sha is None
                    or report.get('prefabs_manifest_sha256') != pg_manifest_sha
                    or 'scene_graph' not in out
                    or 'base_graph' not in out
                    or 'prefab_graph' not in out
                    or 'ui_wiring' not in out):
                raise ValueError(msg)
            us_keys = ('roundtrip_bytes', 'containers', 'scenes', 'base_binary_files',
                       'game_objects', 'transforms', 'rect_transforms', 'components',
                       'ui_nodes_total', 'canvases', 'canvas_groups', 'cameras', 'animators',
                       'root_canvases', 'nested_canvases', 'override_sorting_canvases',
                       'nested_override_sorting_canvases', 'active_self_count',
                       'active_in_hierarchy_count', 'inactive_by_ancestor_count',
                       'layout_rects_solved', 'layout_positive_area_rects',
                       'layout_zero_or_neg_area_rects', 'layout_non_finite',
                       'canvas_groups_non_finite_alpha', 'canvas_groups_blocking',
                       'canvas_groups_non_interactable', 'stored_event_edges_total',
                       'evaluated_event_edges', 'scene_event_edges', 'prefab_event_edges',
                       'base_event_edges', 'bound_local_targets', 'null_event_targets',
                       'external_event_targets', 'missing_local_targets',
                       'reachable_bound_events', 'inactive_or_blocked_events',
                       'redacted_strings', 'parity_mismatches')
            us = {k: _require_nonneg_int(report, k, msg) for k in us_keys}
            for k in us_keys:
                _require_nonneg_int(us_ver, k, msg)
            rbf = _require_nonneg_int_dict(report, 'redacted_by_field', msg)
            sg_ref, bg_ref, uw_ref = out['scene_graph'], out['base_graph'], out['ui_wiring']
            if (sum(rbf.values()) != us['redacted_strings']
                    or us['parity_mismatches'] != 0
                    or us['roundtrip_bytes'] <= 0
                    or us['layout_non_finite'] != 0
                    or us['canvas_groups_non_finite_alpha'] != 0
                    or us['missing_local_targets'] != 0
                    or us['scenes'] + us['base_binary_files'] != us['containers']
                    or us['scenes'] != out['scenes']
                    or us['transforms'] + us['rect_transforms'] != us['game_objects']
                    or us['canvases'] + us['canvas_groups'] + us['cameras'] + us['animators']
                    != us['ui_nodes_total']
                    or us['root_canvases'] + us['nested_canvases'] != us['canvases']
                    or not (us['nested_override_sorting_canvases'] <= us['override_sorting_canvases']
                            <= us['canvases'])
                    or us['nested_override_sorting_canvases'] > us['nested_canvases']
                    or us['active_in_hierarchy_count'] + us['inactive_by_ancestor_count']
                    != us['active_self_count']
                    or us['active_self_count'] > us['game_objects']
                    or us['layout_rects_solved'] != us['rect_transforms']
                    or us['layout_positive_area_rects'] + us['layout_zero_or_neg_area_rects']
                    != us['layout_rects_solved']
                    or us['canvas_groups_blocking'] > us['canvas_groups']
                    or us['canvas_groups_non_interactable'] > us['canvas_groups']
                    or us['evaluated_event_edges'] != us['scene_event_edges'] + us['base_event_edges']
                    or us['evaluated_event_edges'] + us['prefab_event_edges']
                    != us['stored_event_edges_total']
                    or us['bound_local_targets'] + us['null_event_targets']
                    + us['external_event_targets'] + us['missing_local_targets']
                    != us['evaluated_event_edges']
                    or us['reachable_bound_events'] + us['inactive_or_blocked_events']
                    != us['bound_local_targets']
                    or us['scenes'] != sg_ref['scenes']
                    or us['base_binary_files'] != bg_ref['binary_files']
                    or us['game_objects'] != sg_ref['game_objects'] + bg_ref['game_objects']
                    or us['transforms'] != sg_ref['transforms'] + bg_ref['transforms']
                    or us['rect_transforms'] != sg_ref['rect_transforms'] + bg_ref['rect_transforms']
                    or us['components'] != sg_ref['components'] + bg_ref['components']
                    or us['ui_nodes_total'] != sg_ref['ui_nodes_total'] + bg_ref['ui_nodes_total']
                    or us['canvases'] != sg_ref['canvases'] + bg_ref['canvases']
                    or us['canvas_groups'] != sg_ref['canvas_groups'] + bg_ref['canvas_groups']
                    or us['cameras'] != sg_ref['cameras'] + bg_ref['cameras']
                    or us['animators'] != sg_ref['animators'] + bg_ref['animators']
                    or us['stored_event_edges_total'] != uw_ref['persistent_edges_stored']):
                raise ValueError(msg)
            out['ui_scene_runtime'] = {**us, 'redacted_by_field': rbf, 'dll_sha256': dll_sha}
        asset_runtime = DEST / 'asset_runtime_summary.json'
        if asset_runtime.exists():
            report = json.loads(asset_runtime.read_text())
            msg = 'Asset catalog runtime catalog/metadata mismatch or errors'
            asr_verified_path = DEST / 'asset_runtime/verified.json'
            asr_dll_path = DEST / 'asset_runtime/AssetCatalogRuntime.dll'
            dll_sha = report.get('dll_sha256') if isinstance(report, dict) else None
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('errors') != []
                    or not _is_sha256(dll_sha)
                    or not asr_verified_path.is_file() or not asr_dll_path.is_file()
                    or sha(asr_dll_path.read_bytes()) != dll_sha):
                raise ValueError(msg)
            asr_ver = json.loads(asr_verified_path.read_text())
            if not isinstance(asr_ver, dict) or not _strict_json_equal(asr_ver, report):
                raise ValueError(msg)
            constants_path = DEST / 'gameplay/constants.csv'
            dep_catalog = report.get('dependency_catalog')
            dep_snapshot = report.get('dependency_snapshot')
            if (not constants_path.is_file()
                    or report.get('constants_sha256') != sha(constants_path.read_bytes())
                    or not images_manifest.is_file()
                    or report.get('manifest_summary_sha256') != sha(images_manifest.read_bytes())
                    or not _is_sha256(dep_catalog)
                    or not _is_sha256(dep_snapshot)
                    or not MASTER_DB.is_file()):
                raise ValueError(msg)
            with closing(sqlite3.connect(MASTER_DB.resolve().as_uri() + '?mode=ro', uri=True)) as master_db:
                master_db.execute('PRAGMA query_only=ON')
                dep_meta = dict(master_db.execute(
                    "SELECT key, value FROM metadata WHERE key IN ('catalog_sha256','snapshot_sha256','version')"
                ).fetchall())
            if dep_meta != {'catalog_sha256': dep_catalog,
                            'snapshot_sha256': dep_snapshot,
                            'version': code['version']}:
                raise ValueError(msg)
            if ('resource_paths' not in out or 'images_manifest' not in out
                    or 'media_ui' not in out or 'base_assets' not in out):
                raise ValueError(msg)
            asr_keys = ('roundtrip_bytes', 'bundles_total', 'dependency_edges', 'dag_active_nodes',
                        'dag_cycles', 'dag_unordered_nodes', 'duplicate_edges',
                        'missing_dep_sources', 'missing_dep_targets', 'out_dep_mismatches',
                        'in_dep_mismatches', 'max_transitive_deps', 'max_transitive_bytes',
                        'templates_total', 'templates_matched', 'bundles_matched',
                        'template_match_rows', 'source_templates_matched',
                        'source_bundles_matched', 'source_template_match_rows',
                        'redacted_bundle_paths', 'redacted_templates',
                        'redacted_matched_templates', 'redacted_only_matched_templates',
                        'redacted_matched_bundles', 'redacted_template_match_rows',
                        'redacted_asset_labels', 'sprites_total', 'atlas_sprites',
                        'image_sprites', 'static_sprites', 'non_finite_sprites',
                        'invalid_dim_sprites', 'textures_total', 'atlas_textures',
                        'image_textures', 'static_textures', 'empty_legacy_atlas_textures',
                        'invalid_dim_textures', 'fonts_total', 'glyphs_total',
                        'shaders_total', 'static_shaders', 'base_shaders',
                        'shader_properties_total', 'static_shader_properties',
                        'base_shader_properties', 'parity_mismatches')
            asr = {k: _require_nonneg_int(report, k, msg) for k in asr_keys}
            for k in asr_keys:
                _require_nonneg_int(asr_ver, k, msg)
            alr = _require_nonneg_int_dict(report, 'asset_label_redactions', msg)
            rp_ref, im_ref = out['resource_paths'], out['images_manifest']
            mu_ref, ba_ref = out['media_ui'], out['base_assets']
            if (sum(alr.values()) != asr['redacted_asset_labels']
                    or asr['parity_mismatches'] != 0
                    or asr['roundtrip_bytes'] <= 0
                    or asr['bundles_total'] != out['bundles']
                    or asr['dag_cycles'] != 0
                    or asr['dag_unordered_nodes'] != 0
                    or asr['duplicate_edges'] != 0
                    or asr['missing_dep_sources'] != 0
                    or asr['missing_dep_targets'] != 0
                    or asr['out_dep_mismatches'] != 0
                    or asr['in_dep_mismatches'] != 0
                    or asr['dag_active_nodes'] > asr['bundles_total']
                    or asr['max_transitive_deps'] > asr['bundles_total']
                    or asr['templates_matched'] + asr['redacted_only_matched_templates']
                    != asr['source_templates_matched']
                    or asr['source_templates_matched'] > asr['templates_total']
                    or asr['bundles_matched'] + asr['redacted_matched_bundles']
                    != asr['source_bundles_matched']
                    or asr['source_bundles_matched'] > asr['bundles_total']
                    or asr['template_match_rows'] + asr['redacted_template_match_rows']
                    != asr['source_template_match_rows']
                    or asr['bundles_matched'] > asr['template_match_rows']
                    or asr['redacted_only_matched_templates'] > asr['redacted_matched_templates']
                    or asr['atlas_sprites'] + asr['image_sprites'] + asr['static_sprites']
                    != asr['sprites_total']
                    or asr['non_finite_sprites'] != 0
                    or asr['invalid_dim_sprites'] != 0
                    or asr['atlas_textures'] + asr['image_textures'] + asr['static_textures']
                    != asr['textures_total']
                    or asr['invalid_dim_textures'] != 0
                    or asr['empty_legacy_atlas_textures'] > asr['atlas_textures']
                    or asr['static_shaders'] + asr['base_shaders'] != asr['shaders_total']
                    or asr['static_shader_properties'] + asr['base_shader_properties']
                    != asr['shader_properties_total']
                    or asr['templates_total'] != rp_ref['templates_total']
                    or asr['source_templates_matched'] != rp_ref['templates_matched']
                    or asr['source_bundles_matched'] != rp_ref['bundles_matched']
                    or asr['source_template_match_rows'] != rp_ref['template_match_rows']
                    or asr['atlas_sprites'] != mu_ref['sprites']
                    or asr['atlas_textures'] != mu_ref['atlas_textures']
                    or asr['image_sprites'] != im_ref['images_sprites']
                    or asr['image_textures'] != im_ref['images_textures']
                    or asr['base_shaders'] != ba_ref['shaders']):
                raise ValueError(msg)
            out['asset_runtime'] = {**asr, 'asset_label_redactions': alr, 'dll_sha256': dll_sha}
        master_runtime = DEST / 'master_runtime_summary.json'
        if master_runtime.exists():
            report = json.loads(master_runtime.read_text())
            msg = 'Master runtime catalog/metadata mismatch or errors'
            mr_verified_path = DEST / 'master_runtime/verified.json'
            mr_dll_path = DEST / 'master_runtime/MasterRuntime.dll'
            dll_sha = report.get('dll_sha256') if isinstance(report, dict) else None
            schema_path = Path(__file__).with_name('offline_server') / 'schema.sql'
            if (not isinstance(report, dict)
                    or report.get('catalog') != code['dmm_catalog']
                    or report.get('metadata') != code['dmm_metadata_sha256']
                    or report.get('version') != code['version']
                    or report.get('declarations_sha256') != decl.get('declarations_sha256')
                    or report.get('schema_sha256') != sha(schema_path.read_bytes())
                    or report.get('errors') != []
                    or not _is_sha256(dll_sha)
                    or not mr_verified_path.is_file() or not mr_dll_path.is_file()
                    or sha(mr_dll_path.read_bytes()) != dll_sha):
                raise ValueError(msg)
            mr_ver = json.loads(mr_verified_path.read_text())
            if not isinstance(mr_ver, dict) or not _strict_json_equal(mr_ver, report):
                raise ValueError(msg)
            if ('semantics' not in out or 'api_catalog' not in out or 'all_defaults' not in out):
                raise ValueError(msg)
            mr_keys = ('roundtrip_bytes', 'master_tables', 'populated_master_tables',
                       'master_rows', 'master_bundle_lists', 'populated_master_bundle_lists',
                       'empty_master_bundle_lists', 'master_tables_without_lists',
                       'master_bundle_rows', 'relationships', 'historical_relationships',
                       'inferred_relationships', 'towerenemy_relationships', 'rel_checks',
                       'rel_mismatches', 'rel_rows', 'rel_target_tables', 'rel_target_ids',
                       'resolved_links', 'empty_links', 'unresolved_links',
                       'towerenemy_resolved', 'orphan_links', 'sentinel_links',
                       'resolved_with_alternates', 'distinct_resolved_ids', 'enum_checks',
                       'enum_exact_subsets', 'enum_extra_db_codes', 'enum_disjoint',
                       'enum_mismatches', 'save_tables', 'save_columns', 'save_indexes',
                       'delta_channels', 'delta_exact', 'delta_plural', 'delta_id_ref',
                       'delta_save_tables', 'missing_save_tables', 'all_defaults',
                       'numeric_defaults', 'string_defaults', 'redacted_string_defaults',
                       'redacted_strings', 'distinct_redactions', 'parity_mismatches')
            mr = {k: _require_nonneg_int(report, k, msg) for k in mr_keys}
            for k in mr_keys:
                _require_nonneg_int(mr_ver, k, msg)
            rbf = _require_nonneg_int_dict(report, 'redacted_by_field', msg)
            sm_ref, ac_ref = out['semantics'], out['api_catalog']
            if (sum(rbf.values()) != mr['redacted_strings']
                    or mr['parity_mismatches'] != 0
                    or mr['rel_mismatches'] != 0
                    or mr['enum_mismatches'] != 0
                    or mr['missing_save_tables'] != 0
                    or mr['roundtrip_bytes'] <= 0
                    or mr['populated_master_bundle_lists'] + mr['empty_master_bundle_lists']
                    != mr['master_bundle_lists']
                    or mr['master_bundle_lists'] + mr['master_tables_without_lists']
                    != mr['master_tables']
                    or mr['populated_master_tables'] != mr['populated_master_bundle_lists']
                    or mr['master_rows'] != mr['master_bundle_rows']
                    or mr['master_rows'] != out['rows']
                    or mr['master_bundle_lists'] != out['checked']
                    or mr['historical_relationships'] + mr['inferred_relationships']
                    != mr['relationships']
                    or mr['relationships'] != mr['rel_checks']
                    or mr['towerenemy_relationships'] > mr['relationships']
                    or mr['resolved_links'] + mr['empty_links'] + mr['unresolved_links']
                    != mr['rel_rows']
                    or mr['towerenemy_resolved'] + mr['orphan_links'] + mr['sentinel_links']
                    != mr['unresolved_links']
                    or mr['resolved_links'] + mr['towerenemy_resolved']
                    != mr['resolved_with_alternates']
                    or mr['enum_exact_subsets'] + mr['enum_extra_db_codes'] + mr['enum_disjoint']
                    != mr['enum_checks']
                    or mr['delta_exact'] + mr['delta_plural'] + mr['delta_id_ref']
                    != mr['delta_channels']
                    or mr['delta_save_tables'] > mr['save_tables']
                    or mr['numeric_defaults'] + mr['string_defaults'] != mr['all_defaults']
                    or mr['redacted_string_defaults'] > mr['string_defaults']
                    or mr['distinct_redactions'] > mr['redacted_strings']
                    or mr['all_defaults'] != out['all_defaults']
                    or mr['numeric_defaults'] != out['numeric_defaults']
                    or mr['string_defaults'] != out['string_defaults']
                    or mr['relationships'] != sm_ref['relationships_total']
                    or mr['unresolved_links'] != sm_ref['unresolved_links_total']
                    or mr['towerenemy_resolved'] != sm_ref['unresolved_towerenemy_links']
                    or mr['orphan_links'] != sm_ref['unresolved_orphan_links']
                    or mr['sentinel_links'] != sm_ref['unresolved_sentinel_links']
                    or mr['enum_checks'] != sm_ref['enum_column_matches']
                    or mr['enum_exact_subsets'] != sm_ref['enum_exact_subsets']
                    or mr['enum_extra_db_codes'] != sm_ref['enum_extra_db_code_matches']
                    or mr['enum_disjoint'] != sm_ref['enum_disjoint_matches']
                    or mr['all_defaults'] != sm_ref['gameplay_constants_audited']
                    or mr['save_tables'] != ac_ref['save_t_tables']
                    or mr['delta_channels'] != ac_ref['delta_fields_normalized_mapped']
                    or mr['delta_exact'] != ac_ref['delta_fields_mapped']):
                raise ValueError(msg)
            out['master_runtime'] = {**mr, 'redacted_by_field': rbf, 'dll_sha256': dll_sha}
        return out
    finally:
        db.close()


if __name__ == '__main__':
    results = collect(require_all=True)
    (DEST / 'progress.json').write_text(json.dumps(results, indent=2) + '\n')
    print(json.dumps(results, indent=2))
