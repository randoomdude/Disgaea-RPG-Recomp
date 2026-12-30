"""Calculate measured progress on the pinned DMM 4.6.4 snapshot."""
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
import json
from pathlib import Path
import sqlite3

from asset_index import DEST
from compare_dmm import OUT, write_csv
from metadata_extract import DEFAULT_DATA, Metadata
from snapshot import sha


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


def collect():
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
            if evidence_path.is_file() and report.get('evidence_sha256') != sha(evidence_path.read_bytes()):
                raise ValueError(msg)
            schema_path = Path(__file__).with_name('offline_server') / 'schema.sql'
            if report.get('schema_sha256') != sha(schema_path.read_bytes()):
                raise ValueError(msg)
            api_db_path = DEST / 'api_catalog.sqlite3'
            if api_db_path.is_file():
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
                       'total_classes', 'compiler_generated_skipped', 'total_fields',
                       'typed_fields', 'scalar_string_fields', 'dto_ref_fields',
                       'opaque_json_fields', 'sync_define_fields_emitted',
                       'sync_define_redacted_omitted', 'sync_define_filtered_omitted',
                       'roundtrip_verified_classes', 'roundtrip_verified_fields',
                       'roundtrip_verified_dto_refs', 'roundtrip_verified_opaque',
                       'json_property_names_verified')
            pb = {k: _require_nonneg_int(report, k, msg) for k in pb_keys}
            if (pb['api_classes'] + pb['player_state_classes'] + pb['sync_define_classes']
                    != pb['total_classes']
                    or pb['scalar_string_fields'] + pb['dto_ref_fields'] != pb['typed_fields']
                    or pb['typed_fields'] + pb['opaque_json_fields'] != pb['total_fields']
                    or pb['roundtrip_verified_classes'] != pb['total_classes']
                    or pb['roundtrip_verified_fields'] != pb['total_fields']
                    or pb['roundtrip_verified_dto_refs'] != pb['dto_ref_fields']
                    or pb['roundtrip_verified_opaque'] != pb['opaque_json_fields']
                    or pb['json_property_names_verified'] != pb['total_fields']
                    or ('semantics' in out and (
                        pb['sync_define_redacted_omitted']
                        != out['semantics']['sync_define_names_redacted']
                        or pb['sync_define_fields_emitted'] + pb['sync_define_redacted_omitted']
                        + pb['sync_define_filtered_omitted']
                        != out['semantics']['sync_define_fields']))):
                raise ValueError(msg)
            out['protocol_build'] = {**pb, 'dll_sha256': dll_sha}
        return out
    finally:
        db.close()


if __name__ == '__main__':
    results = collect()
    (DEST / 'progress.json').write_text(json.dumps(results, indent=2) + '\n')
    print(json.dumps(results, indent=2))
