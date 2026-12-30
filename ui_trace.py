"""Trace one serialized UI animation pass or audit all UI entries and callback names.

Class lists are same-bundle script candidates, never proven receivers. An exit
names a destination only. No target clip, game method or native code is run.
"""
import argparse
import ast
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import csv
from hashlib import sha256
from itertools import groupby
import json
import math
from pathlib import Path
import re
import sqlite3
import struct
import tempfile
from types import SimpleNamespace
import uuid
import zlib

from metadata31 import GAME, Metadata31, qualified


def _definitions(module, *names, **dependencies):
    """Reuse selected pure definitions from trusted siblings with eager UnityPy imports.

    Skip all imports and unrelated module initialization. Keep each namespace
    private, without replacing modules or import hooks in the calling process.
    """
    path = Path(__file__).with_name(module + '.py')
    tree = ast.parse(path.read_bytes(), filename=str(path))
    selected = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            selected[node.name] = node
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            selected[node.targets[0].id] = node
    tree.body = [selected[name] for name in names]
    scope = dict(__name__=module, **dependencies)
    exec(compile(tree, str(path), 'exec'), scope)
    return SimpleNamespace(**{name: scope[name] for name in names})


metadata_extract = _definitions('metadata_extract', 'DEFAULT_DATA', 'SENSITIVE', 'Metadata',
                                Path=Path, re=re, GAME=GAME, qualified=qualified, Metadata31=Metadata31)
battle_trace = _definitions('battle_trace', 'Unsupported', 'unpack', 'transitions',
                            'state_name', 'plan', 'execute', math=math)
recover_media_and_ui = _definitions('recover_media_and_ui', 'publish_atomic_set', 'readonly',
                                    Path=Path, uuid=uuid, sqlite3=sqlite3)
snap = _definitions('snapshot', 'CATALOG')
compare = _definitions('compare_dmm', 'DEFAULT_CACHE', 'OUT', 'write_csv', Path=Path, csv=csv)
Unsupported = battle_trace.Unsupported
OUT = compare.OUT
CATALOG_PATH = compare.DEFAULT_CACHE / snap.CATALOG
METADATA = metadata_extract.DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat'
CSV = 'ui_callbacks.csv'
SUMMARY = 'ui_trace_summary.json'
COLUMNS = ('bundle', 'method', 'clips', 'calls', 'bundle_direct_classes',
           'bundle_inherited_classes', 'global_csharp_declarations',
           'sample_int_args', 'sample_text_args')
CATALOG_464 = '24fe3ae0b11ae1f435e12fe3f94c05647c298e87833117d58d08a2ec90d38a99'


@contextmanager
def snapshot():
    code = json.loads((OUT / 'code.json').read_text(encoding='utf-8'))
    if sha256(CATALOG_PATH.read_bytes()).hexdigest() != code['dmm_catalog']:
        raise ValueError('Catalog file digest mismatch')
    raw = METADATA.read_bytes()
    if sha256(raw).hexdigest() != code['dmm_metadata_sha256']:
        raise ValueError('Metadata digest mismatch')
    dest = OUT / 'recovery'
    with closing(recover_media_and_ui.readonly(dest / 'ui_programs.sqlite3')) as db:
        for schema, path in [('assets', dest / 'assets.sqlite3'),
                             ('static', dest / 'static_assets.sqlite3'),
                             ('meta', OUT / 'extracted/metadata.sqlite3')]:
            db.execute(f'ATTACH DATABASE ? AS {schema}', (path.resolve().as_uri() + '?mode=ro',))
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        for schema in ('main', 'assets', 'static'):
            if db.execute(f'SELECT catalog FROM {schema}.source').fetchall() != [(code['dmm_catalog'],)]:
                raise ValueError(f'Catalog digest mismatch in {schema}')
        db.row_factory = sqlite3.Row
        yield db, code, raw


def declarations(db, meta, wanted):
    """Verify the SQLite join keys and declaration multiplicities against v31."""
    ids = defaultdict(list)
    for idx, image, name in db.execute('SELECT id,image,full_name FROM meta.types'):
        if meta.image.get(idx) != image or meta.names[idx] != name:
            raise ValueError(f'Callback type mismatch at index {idx}')
        ids[image, name].append(idx)
    if sum(map(len, ids.values())) != len(meta.image):
        raise ValueError('Incomplete metadata type index')
    counts = Counter((i, name) for i, name in db.execute('SELECT type_id,name FROM meta.methods'))
    if counts != Counter((m[1], meta.string(m[0])) for m in meta.methods):
        raise ValueError('Callback method index mismatch')
    global_counts = Counter()
    methods = defaultdict(set)
    for (idx, name), count in counts.items():
        if name in wanted:
            methods[idx].add(name)
            if meta.image[idx] == 'Assembly-CSharp.dll':
                global_counts[name] += count

    direct, inherited = defaultdict(set), defaultdict(set)
    for bundle, assembly, name in db.execute("""
            SELECT DISTINCT s.bundle,s.assembly,s.class FROM assets.scripts s
            JOIN (SELECT DISTINCT bundle FROM main.events WHERE method<>'') e USING(bundle)"""):
        matches = ids.get((assembly.removesuffix('.dll') + '.dll', name), ())
        for owner in matches:
            for method in methods[owner]:
                direct[bundle, method].add(name)
        # A duplicate identity cannot establish which ancestry to use.
        if len(matches) == 1:
            owner, = matches
            for base in meta.chain(owner):
                if base != owner:
                    for method in methods[base] - methods[owner]:
                        inherited[bundle, method].add(name)
    return direct, inherited, global_counts


def safe_text(value):
    """Only expose short, simple labels. Exclude opaque payloads and sensitive names."""
    return bool(value and re.fullmatch(r'[A-Za-z0-9_ -]{1,32}', value)
                and not re.search(r'[A-Za-z0-9]{16,}|[a-f0-9]{12,}|credential', value, re.I)
                and not metadata_extract.SENSITIVE.search(value))


def callbacks(db, meta):
    wanted = {m for m, in db.execute("SELECT DISTINCT method FROM main.events WHERE method<>''")}
    direct, inherited, global_counts = declarations(db, meta, wanted)
    events = db.execute("""SELECT bundle,method,clip,int_arg,text_arg FROM main.events
                           WHERE method<>'' ORDER BY bundle,method,clip,pos""")
    rows = []
    for (bundle, method), group in groupby(events, lambda row: (row[0], row[1])):
        calls = list(group)
        ints = sorted({r[3] for r in calls if r[3] is not None})
        labels = sorted({r[4] for r in calls if safe_text(r[4])})
        rows.append(dict(bundle=bundle, method=method, calls=len(calls),
                         clips=len({r[2] for r in calls}),
                         bundle_direct_classes=sorted(direct[bundle, method]),
                         bundle_inherited_classes=sorted(inherited[bundle, method]),
                         global_csharp_declarations=global_counts[method],
                         sample_int_args=ints[:5], sample_text_args=labels[:5]))
    total = db.execute('SELECT count(*) FROM main.events').fetchone()[0]
    nonempty = sum(r['calls'] for r in rows)
    local = sum(r['calls'] for r in rows if r['bundle_direct_classes'])
    base = sum(r['calls'] for r in rows if not r['bundle_direct_classes']
               and r['bundle_inherited_classes'])
    global_calls = sum(r['calls'] for r in rows if r['global_csharp_declarations'])
    unmatched = sum(r['calls'] for r in rows if not (r['bundle_direct_classes']
                    or r['bundle_inherited_classes'] or r['global_csharp_declarations']))
    return rows, dict(total_events=total, non_empty_events=nonempty, distinct_methods=len(wanted),
                      bundle_direct_matched_calls=local, bundle_inherited_only_calls=base,
                      bundle_matched_calls=local + base, bundle_unmatched_calls=nonempty - local - base,
                      global_csharp_matched_calls=global_calls, unmatched_calls=unmatched)


def machine_data(program):
    ctrl = program['m_Controller']
    if not ctrl['m_StateMachineArray'] or not ctrl['m_LayerArray']:
        raise Unsupported('empty controller')
    if len(ctrl['m_StateMachineArray']) != 1 or len(ctrl['m_LayerArray']) != 1:
        raise Unsupported('multiple layers')
    return ctrl['m_StateMachineArray'][0]['data']


def parameters(program):
    return {p['m_ID']: p['m_Type'] for p in program['m_Controller']['m_Values']['data']['m_ValueArray']}


def triggers(program, machine):
    """Account for each serialized AnyState edge, including unusable conditions."""
    params = parameters(program)
    names = dict(program['m_TOS'])
    for entry in machine['m_AnyStateTransitionConstantArray']:
        if not entry['data']['m_ConditionConstantArray']:
            yield None, 'unconditional AnyState'
            continue
        try:
            single = dict(m_AnyStateTransitionConstantArray=[entry])
            (trigger, _), = battle_trace.transitions(single, params, names)
            yield trigger, None
        except Unsupported as exc:
            yield None, str(exc)


def entry(program, trigger, at_exit, follow):
    machine = machine_data(program)
    names = dict(program['m_TOS'])
    index = machine['m_DefaultState']
    if trigger is None:
        for selector in battle_trace.unpack(machine.get('m_SelectorStateConstantArray', [])):
            if selector['m_IsEntry']:
                edges = battle_trace.unpack(selector['m_TransitionConstantArray'])
                if len(edges) != 1 or edges[0]['m_ConditionConstantArray'] or edges[0]['m_Destination'] != index:
                    raise Unsupported('ambiguous entry selector')
    else:
        if any(not e['m_ConditionConstantArray']
               for e in battle_trace.unpack(machine['m_AnyStateTransitionConstantArray'])):
            raise Unsupported('competing unconditional AnyState')
        edges = [e for name, e in battle_trace.transitions(machine, parameters(program), names)
                 if name == trigger]
        if len(edges) != 1:
            raise Unsupported('missing or ambiguous trigger')
        if edges[0]['m_HasExitTime'] and edges[0]['m_ExitTime'] != 1:
            raise Unsupported('nonstandard trigger exit time')
        index = edges[0]['m_DestinationState']
    states = battle_trace.unpack(machine['m_StateConstantArray'])
    battle_trace.state_name(states, index, names)
    state = states[index]
    if not math.isfinite(state['m_Speed']):
        raise Unsupported('dynamic clock')
    trees = battle_trace.unpack(state['m_BlendTreeConstantArray'])
    if len(trees) > 1:
        raise Unsupported('blend tree')
    if not trees or not trees[0]['m_NodeArray']:
        raise Unsupported('missing clip')
    nodes = trees[0]['m_NodeArray']
    if len(nodes) != 1 or nodes[0]['data'].get('m_ChildIndices'):
        raise Unsupported('blend tree')
    index = nodes[0]['data']['m_ClipID']
    if not 0 <= index < len(program['m_AnimationClips']) or not program['m_AnimationClips'][index]['m_PathID']:
        raise Unsupported('missing clip')
    exits = battle_trace.unpack(state['m_TransitionConstantArray'])
    if len(exits) == 1:
        edge, = exits
        battle_trace.state_name(states, edge['m_DestinationState'], names)
        conditions = battle_trace.unpack(edge['m_ConditionConstantArray'])
        if len(conditions) == 1:
            key = conditions[0]['m_EventID']
            if key not in names or parameters(program).get(key) != 9 or conditions[0]['m_ConditionMode'] != 1:
                raise Unsupported('non-trigger condition')
    return battle_trace.plan(program, trigger, at_exit, follow)


def run(db, bundle, program, trigger=None, at_exit=False, follow=None):
    action = entry(program, trigger, at_exit, follow)
    clip = db.execute('SELECT start,stop,fps FROM main.clips WHERE bundle=? AND id=?',
                      (bundle, action['clip'])).fetchone()
    if clip is None:
        raise Unsupported('missing clip')
    if not all(v is not None and math.isfinite(v) for v in clip):
        raise Unsupported('unsupported clip range')
    if clip['stop'] <= clip['start']:
        raise Unsupported('zero-length clip')
    events = []
    result = battle_trace.execute(db, bundle, action, events.append)
    for event in events:
        if event['text'] and not safe_text(event['text']):
            event['text'] = None
    return dict(trigger=trigger, **result, events=events)


def trace(db, bundle, trigger=None, machine=None, at_exit=False, follow=None):
    rows = db.execute('SELECT id,name,program FROM main.machines WHERE bundle=?', (bundle,))
    matches = [row for row in rows if machine is None or str(machine) in (str(row[0]), row[1])]
    if len(matches) != 1:
        raise Unsupported('missing or ambiguous controller, select a unique --machine id or name')
    idx, name, blob = matches[0]
    program = json.loads(zlib.decompress(blob))
    return dict(bundle=bundle, machine_id=idx, machine_name=name,
                **run(db, bundle, program, trigger, at_exit, follow))


def audit(db, code, raw):
    """Count one attempt per default and per serialized AnyState edge, including skips."""
    static = {(b, i) for b, i in db.execute('SELECT bundle,id FROM static.machines')}
    controllers = {(b, i) for b, i in db.execute('SELECT bundle,id FROM main.machines')}
    if not static <= controllers:
        raise ValueError('Static controller missing from UI programs')
    rows, report = callbacks(db, metadata_extract.Metadata(raw))
    report.update(catalog=code['dmm_catalog'], metadata=code['dmm_metadata_sha256'],
                  ui_bundles=len({b for b, _ in controllers}), ui_controllers=len(controllers),
                  static_overlap_controllers=len(static), errors=[])
    # An incomplete extraction can still carry the right catalog in its source row.
    if code['dmm_catalog'] == CATALOG_464:
        expected = dict(ui_bundles=3426, ui_controllers=7376, static_overlap_controllers=3,
                        total_events=32119, non_empty_events=32100)
        for key, count in expected.items():
            if report[key] != count:
                raise ValueError(f'Incomplete 4.6.4 UI inventory: {key}')
    counts = dict(traced_default_entries=0, traced_trigger_paths=0, dispatched_calls=0,
                  automatic_exits=0, conditional_exits=0, any_state_edges=0)
    skipped = Counter()
    for bundle, blob in db.execute('SELECT bundle,program FROM main.machines ORDER BY bundle,id'):
        program = json.loads(zlib.decompress(blob))
        machines = battle_trace.unpack(program['m_Controller']['m_StateMachineArray'])
        n = sum(len(m['m_AnyStateTransitionConstantArray']) for m in machines)
        counts['any_state_edges'] += n
        try:
            machine = machine_data(program)
        except Unsupported as exc:
            skipped[str(exc)] += 1 + n
            continue
        for trigger, reason in [(None, None), *triggers(program, machine)]:
            if reason:
                skipped[reason] += 1
                continue
            try:
                result = run(db, bundle, program, trigger, at_exit=True)
                if result['exit_trigger'] is not None:
                    # Validate the local follow-up without dispatching the first clip twice.
                    exit_plan = entry(program, trigger, True, result['exit_trigger'])
                    if result['next_state'] is not None or exit_plan['next_state'] is None:
                        raise ValueError('Incorrect conditional exit')
                    counts['conditional_exits'] += 1
            except Unsupported as exc:
                skipped[str(exc)] += 1
                continue
            counts['traced_default_entries' if trigger is None else 'traced_trigger_paths'] += 1
            counts['automatic_exits'] += result['next_state'] is not None
            counts['dispatched_calls'] += result['calls']
    if (counts['traced_default_entries'] + counts['traced_trigger_paths'] + sum(skipped.values())
            != len(controllers) + counts['any_state_edges']):
        raise ValueError('Incomplete UI entry audit')
    report.update(**counts, unsupported_reasons=dict(skipped))
    return report, rows


def publish(report, rows):
    dest = OUT / 'recovery'
    with tempfile.TemporaryDirectory(dir=dest) as directory:
        tmp = Path(directory)
        encoded = ({k: json.dumps(v) if isinstance(v, list) else v for k, v in row.items()}
                   for row in rows)
        compare.write_csv(tmp / CSV, encoded, COLUMNS)
        (tmp / SUMMARY).write_text(json.dumps(report, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        recover_media_and_ui.publish_atomic_set([(tmp / name, dest / name) for name in (CSV, SUMMARY)])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', nargs='?')
    parser.add_argument('trigger', nargs='?')
    parser.add_argument('--machine', help='Exact controller path ID or unique name within bundle')
    parser.add_argument('--at-exit', action='store_true', help='Start at the preceding exit boundary')
    parser.add_argument('--follow', help='Supply a local exit trigger after one pass')
    parser.add_argument('--audit', action='store_true')
    args = parser.parse_args(argv)
    if args.audit:
        if args.bundle or args.machine or args.at_exit or args.follow:
            parser.error('--audit cannot be combined with a single trace')
    elif not args.bundle:
        parser.error('Pass a bundle and optional trigger, or --audit')
    with snapshot() as (db, code, raw):
        if args.audit:
            result, rows = audit(db, code, raw)
            if (json.loads((OUT / 'code.json').read_text(encoding='utf-8')) != code
                    or sha256(CATALOG_PATH.read_bytes()).hexdigest() != code['dmm_catalog']
                    or METADATA.read_bytes() != raw):
                raise ValueError('Snapshot changed during audit')
            publish(result, rows)
        else:
            try:
                result = trace(db, args.bundle, args.trigger, args.machine, args.at_exit, args.follow)
            except Unsupported as exc:
                parser.error(str(exc))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
