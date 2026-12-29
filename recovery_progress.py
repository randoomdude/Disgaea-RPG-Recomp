"""Calculate measured progress on the pinned DMM 4.6.4 snapshot."""
import json
import sqlite3

from asset_index import DEST
from compare_dmm import OUT, write_csv
from snapshot import sha


def callback_map(db):
    """Only report a name match. An overload or successful invocation is not proven."""
    db.execute('ATTACH DATABASE ? AS meta',
               ((OUT / 'extracted/metadata.sqlite3').resolve().as_uri() + '?mode=ro',))
    rows = []
    for scene, source, field, target, method, calls in db.execute("""
            SELECT s.path, c.class, substr(e.field,1,instr(e.field,'.m_PersistentCalls')-1),
                   e.target_class,e.method,count(*)
            FROM events e JOIN components c ON c.scene=e.scene AND c.id=e.source
            JOIN scenes.scenes s ON s.scene=e.scene
            GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5"""):
        n, = db.execute("""SELECT count(*) FROM meta.types t JOIN meta.methods m ON m.type_id=t.id
                           WHERE t.full_name=? AND m.name=?""", (target, method)).fetchone()
        rows.append(dict(scene=scene, source=source, event=field, target=target, method=method,
                         calls=calls, direct_declarations=n))
    write_csv(DEST / 'callbacks.csv', rows)
    return sum(r['calls'] for r in rows if r['direct_declarations'])


def collect():
    code = json.loads((OUT / 'code.json').read_text())
    models = json.loads((DEST / 'csharp/verified.json').read_text())
    decl = json.loads((DEST / 'declarations.json').read_text())
    if (models['metadata'] != code['dmm_metadata_sha256'] or
            sha((DEST / 'csharp/Recovery.dll').read_bytes()) != models['dll_sha256'] or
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
            direct_calls=callback_map(db),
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
            out['numeric_defaults'] = checks['numeric_defaults']
        traces = DEST / 'battle_trace_summary.json'
        if traces.exists():
            report = json.loads(traces.read_text())
            if report['catalog'] != code['dmm_catalog']:
                raise ValueError('Battle program catalog mismatch')
            out['battle_traces'] = report['counts']
        return out
    finally:
        db.close()


if __name__ == '__main__':
    results = collect()
    (DEST / 'progress.json').write_text(json.dumps(results, indent=2) + '\n')
    print(json.dumps(results, indent=2))
