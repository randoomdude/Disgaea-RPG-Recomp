"""Calculate measured progress on the pinned DMM 4.6.4 snapshot."""
from collections import defaultdict
from functools import lru_cache
import json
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
        return out
    finally:
        db.close()


if __name__ == '__main__':
    results = collect()
    (DEST / 'progress.json').write_text(json.dumps(results, indent=2) + '\n')
    print(json.dumps(results, indent=2))
