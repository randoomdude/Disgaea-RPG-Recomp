"""Execute a single serialized battle trigger and its timed callbacks as a text trace."""
import argparse
from collections import Counter, defaultdict
import json
import math
import sqlite3
import zlib

from asset_index import DEST
from compare_dmm import OUT, write_csv
from offline import DATABASE


class Unsupported(ValueError):
    pass


def unpack(items):
    return [item['data'] for item in items]


def transitions(machine, parameters, names):
    for edge in unpack(machine['m_AnyStateTransitionConstantArray']):
        conditions = unpack(edge['m_ConditionConstantArray'])
        if len(conditions) != 1:
            raise Unsupported('compound trigger')
        c = conditions[0]
        key = c['m_EventID']
        if c['m_ConditionMode'] != 1 or parameters.get(key) != 9 or key not in names:
            raise Unsupported('non-trigger condition')
        yield names[key], edge


def state_name(states, index, names):
    if not 0 <= index < len(states) or states[index]['m_NameID'] not in names:
        raise Unsupported('external state')
    return names[states[index]['m_NameID']]


def plan(program, trigger=None, at_exit=False, follow=None):
    """Select one entry. A delayed trigger requires an explicit exit boundary."""
    names = dict(program['m_TOS'])
    ctrl = program['m_Controller']
    if len(ctrl['m_StateMachineArray']) != 1 or len(ctrl['m_LayerArray']) != 1:
        raise Unsupported('multiple layers')
    machine = ctrl['m_StateMachineArray'][0]['data']
    states = unpack(machine['m_StateConstantArray'])
    params = {p['m_ID']: p['m_Type'] for p in ctrl['m_Values']['data']['m_ValueArray']}
    index = machine['m_DefaultState']
    if trigger is not None:
        candidates = [e for name, e in transitions(machine, params, names) if name == trigger]
        if len(candidates) != 1:
            raise Unsupported('missing or ambiguous trigger')
        edge, = candidates
        if edge['m_HasExitTime'] and not (at_exit and edge['m_ExitTime'] == 1):
            raise Unsupported('trigger requires an exit boundary')
        if edge['m_TransitionDuration'] or edge['m_TransitionOffset']:
            raise Unsupported('delayed or blended trigger')
        index = edge['m_DestinationState']
    state = state_name(states, index, names)
    src = states[index]
    if (src['m_Speed'] <= 0 or src['m_CycleOffset'] or src['m_TimeParamID']
            or src['m_SpeedParamID'] or src['m_CycleOffsetParamID']):
        raise Unsupported('dynamic clock')
    trees = unpack(src['m_BlendTreeConstantArray'])
    if len(trees) != 1 or len(trees[0]['m_NodeArray']) != 1:
        raise Unsupported('blend tree')
    node = trees[0]['m_NodeArray'][0]['data']
    clip_index = node['m_ClipID']
    if node['m_CycleOffset'] or not 0 <= clip_index < len(program['m_AnimationClips']):
        raise Unsupported('offset or missing clip')
    ref = program['m_AnimationClips'][clip_index]
    if ref['m_FileID'] or not ref['m_PathID']:
        raise Unsupported('nonlocal clip')
    next_state = None
    waiting = None
    blend_seconds = 0
    edges = unpack(src['m_TransitionConstantArray'])
    if edges:
        if len(edges) != 1:
            raise Unsupported('multiple exits')
        edge, = edges
        if edge['m_TransitionOffset'] or not edge['m_HasFixedDuration']:
            raise Unsupported('relative or offset exit')
        conditions = unpack(edge['m_ConditionConstantArray'])
        if conditions:
            if (len(conditions) != 1 or edge['m_HasExitTime'] or conditions[0]['m_ConditionMode'] != 1
                    or params.get(conditions[0]['m_EventID']) != 9):
                raise Unsupported('complex conditional exit')
            waiting = names[conditions[0]['m_EventID']]
        elif not edge['m_HasExitTime'] or edge['m_ExitTime'] != 1:
            raise Unsupported('nonstandard exit time')
        if not waiting or follow == waiting:
            next_state = state_name(states, edge['m_DestinationState'], names)
            blend_seconds = edge['m_TransitionDuration']
    if follow is not None and follow != waiting:
        raise Unsupported('no matching follow-up trigger')
    return dict(state=state, clip=ref['m_PathID'], speed=src['m_Speed'], next_state=next_state,
                exit_trigger=waiting, blend_seconds=blend_seconds)


def execute(db, bundle, action, dispatch):
    """Dispatch once in serialized order, including equal-time events. Never invoke game code."""
    clip = db.execute('SELECT * FROM clips WHERE bundle=? AND id=?', (bundle, action['clip'])).fetchone()
    if not clip or clip['start'] != 0 or clip['fps'] <= 0 or clip['stop'] <= 0:
        raise Unsupported('unsupported clip range')
    events = db.execute('SELECT * FROM events WHERE bundle=? AND clip=? ORDER BY pos',
                        (bundle, action['clip'])).fetchall()
    previous = 0
    output = []
    for row in events:
        t = row['seconds']
        if not math.isfinite(t) or t < previous or t > clip['stop'] + 1e-5:
            raise Unsupported('event outside clip or unsorted')
        previous = t
        if not row['method']:
            continue
        output.append(dict(frame=round(t * clip['fps'], 4), seconds=t / action['speed'],
                           method=row['method'], integer=row['int_arg'], real=row['float_arg'],
                           text=row['text_arg'], reference=[row['ref_file'], row['ref_path']]))
    for event in output:
        dispatch(event)
    return dict(**action, name=clip['name'], fps=clip['fps'], duration=clip['stop'] / action['speed'],
                loop=bool(clip['looping']), calls=len(output))


def trace(db, bundle, trigger=None, at_exit=False, follow=None):
    machines = db.execute('SELECT program FROM machines WHERE bundle=?', (bundle,)).fetchall()
    if len(machines) != 1:
        raise Unsupported('missing or multiple controllers')
    program = json.loads(zlib.decompress(machines[0][0]))
    events = []
    summary = execute(db, bundle, plan(program, trigger, at_exit, follow), events.append)
    return dict(bundle=bundle, trigger=trigger, **summary, events=events)


def audit(db):
    counts, skipped, methods = Counter(), Counter(), Counter()
    for bundle, blobs in db.execute('SELECT bundle,count(*) FROM machines GROUP BY bundle'):
        counts['bundles_with_controllers'] += 1
        if blobs != 1:
            skipped['multiple controllers'] += 1
            continue
        raw, = db.execute('SELECT program FROM machines WHERE bundle=?', (bundle,)).fetchone()
        program = json.loads(zlib.decompress(raw))
        if bundle.startswith('prefabs/characters/'):
            ctrl = program['m_Controller']
            params = {p['m_ID']: p['m_Type'] for p in ctrl['m_Values']['data']['m_ValueArray']}
            try:
                triggers = [k for k, _ in transitions(ctrl['m_StateMachineArray'][0]['data'],
                                                       params, dict(program['m_TOS']))]
            except Unsupported as e:
                skipped[str(e)] += 1
                continue
            kind = 'character'
        else:
            triggers = [None]
            kind = 'command'
        for trigger in triggers:
            counts[kind + '_attempts'] += 1
            try:
                action = plan(program, trigger, at_exit=True)
                events = []
                result = execute(db, bundle, action, events.append)
            except Unsupported as e:
                skipped[str(e)] += 1
                continue
            counts[kind + '_executed'] += 1
            counts['automatic_exits'] += result['next_state'] is not None
            if action['exit_trigger']:
                follow = plan(program, trigger, at_exit=True, follow=action['exit_trigger'])
                if action['next_state'] is not None or not follow['next_state']:
                    raise ValueError('Incorrect conditional exit')
                counts['conditional_exits'] += 1
            methods.update(e['method'] for e in events)
    for table in ('clips', 'events', 'machines'):
        counts[table] = db.execute('SELECT count(*) FROM ' + table).fetchone()[0]
    counts['bundles'] = db.execute('SELECT count(DISTINCT bundle) FROM clips').fetchone()[0]
    counts['callbacks_dispatched'] = sum(methods.values())
    return dict(counts=counts, skipped=skipped, callbacks=methods)


def command_map(db):
    bundles = {r[0] for r in db.execute('SELECT DISTINCT bundle FROM machines')}
    master = sqlite3.connect(DATABASE.resolve().as_uri() + '?mode=ro', uri=True)
    rows = []
    try:
        for cid, resource in master.execute('SELECT id,resource_id FROM m_command ORDER BY id'):
            row = dict(command_id=cid, resource_id=resource)
            for side in ('front', 'back'):
                prefix = 'prefabs/effect/command/' + side + '/command'
                selected = prefix + str(resource or cid)
                alternate = prefix + str(cid)
                row[side] = selected if selected in bundles else ''
                row[side + '_alternate'] = alternate if alternate != selected and alternate in bundles else ''
            rows.append(row)
    finally:
        master.close()
    write_csv(DEST / 'command_candidates.csv', rows)
    return {col: sum(bool(row[col]) for row in rows) for col in ('front', 'back', 'front_alternate', 'back_alternate')}


def callback_map(db):
    metadata = sqlite3.connect((OUT / 'extracted/metadata.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)
    candidates = defaultdict(list)
    try:
        for owner, method, params in metadata.execute("""
                SELECT t.full_name,m.name,m.params_json FROM types t JOIN methods m ON m.type_id=t.id
                WHERE t.image='Assembly-CSharp.dll' AND t.full_name IN
                ('CharacterAnimationController','CommandAnimationController')"""):
            candidates[owner, method].append(json.loads(params))
    finally:
        metadata.close()
    rows = []
    for character, method, count in db.execute("""
            SELECT bundle LIKE 'prefabs/characters/%',method,count(*) FROM events
            GROUP BY 1,2 ORDER BY 1,2"""):
        owner = ('Character' if character else 'Command') + 'AnimationController'
        matches = candidates[owner, method]
        rows.append(dict(expected_class=owner, method=method, calls=count, declarations=len(matches),
                         parameter_candidates=json.dumps(matches)))
    write_csv(DEST / 'battle_callbacks.csv', rows)
    return sum(r['calls'] for r in rows if r['declarations'] == 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', nargs='?')
    parser.add_argument('trigger', nargs='?')
    parser.add_argument('--audit', action='store_true')
    parser.add_argument('--at-exit', action='store_true', help='Start at the prior state exit boundary')
    parser.add_argument('--follow', help='Supply one local trigger after the first pass')
    args = parser.parse_args()
    db = sqlite3.connect((DEST / 'battle_programs.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        if db.execute('SELECT catalog FROM source').fetchone()[0] != json.loads((OUT / 'code.json').read_text())['dmm_catalog']:
            raise ValueError('Catalog mismatch')
        if args.audit:
            report = audit(db)
            report['catalog'] = db.execute('SELECT catalog FROM source').fetchone()[0]
            report['command_candidates'] = command_map(db)
            report['unique_callback_matches'] = callback_map(db)
            (DEST / 'battle_trace_summary.json').write_text(json.dumps(report, indent=2))
            print(report['counts'], report['skipped'])
        elif args.bundle:
            print(json.dumps(trace(db, args.bundle, args.trigger, args.at_exit, args.follow), indent=2))
        else:
            parser.error('Pass a bundle and optional trigger, or --audit')
    finally:
        db.close()


if __name__ == '__main__':
    main()
