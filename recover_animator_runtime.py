"""Project serialized controller data into a temporary archive and verify the .NET interpreter."""
from collections import Counter, defaultdict
from contextlib import closing, ExitStack
from functools import lru_cache
import getpass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import struct
import subprocess
from tempfile import TemporaryDirectory
import zlib

from ui_trace import (CATALOG_464, CATALOG_PATH, METADATA, OUT, _definitions,
                      recover_media_and_ui, safe_text)

filters = _definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
publish_atomic_set = recover_media_and_ui.publish_atomic_set
VERSION = '4.6.4'
METADATA_464 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'
DATABASES = {'battle': 'battle_programs.sqlite3', 'ui': 'ui_programs.sqlite3',
             'base': 'base_assets.sqlite3'}
TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
ARCHIVE = 'animator_runtime.bin'
SUMMARY = 'animator_runtime_summary.json'
SOURCES = ('AnimatorRuntime.cs', 'CheckAnimatorRuntime.cs')
PROJECT = 'AnimatorRuntime.csproj'
DLL = 'AnimatorRuntime.dll'
CONFIG = 'AnimatorRuntime.runtimeconfig.json'
ARTIFACTS = (*SOURCES, PROJECT, DLL, CONFIG, 'verified.json')
ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}
PATH_PATTERN = re.compile(
    r'file:|[a-z]:[/\\]|\\\\|//|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)', re.I)
EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)


def safe_getpass_user():
    try:
        return getpass.getuser()
    except Exception:
        return None


def local_usernames():
    return {Path.home().name, os.getenv('USERNAME'), os.getenv('USER'), safe_getpass_user()}


@lru_cache(maxsize=64)
def username_pattern(name):
    literal = re.escape(name)
    return re.compile(literal if len(name) >= 3 else rf'(?<![^\W_]){literal}(?![^\W_])', re.I)


def validate_text(value, usernames=None):
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if usernames is None:
        usernames = local_usernames()
    if (PATH_PATTERN.search(value) or filters.EXCLUDED.search(value)
            or filters.SENSITIVE.search(value) or EXTRA.search(value)
            or any(name and username_pattern(name).search(value) for name in usernames)):
        raise ValueError('Disallowed animator text')


def validate_json(value, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for name, child in value.items():
            if name != 'dll_sha256':
                validate_text(name, usernames)
            validate_json(child, usernames)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError('Expected JSON value')


def identical(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(identical(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(identical(x, y) for x, y in zip(a, b))
    return a == b


def digest(path):
    with path.open('rb') as stream:
        h = sha256()
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
        return h.hexdigest()


def metrics(domain, trace, clip_count):
    """Only the trace interpreters' metrics, excluding unrelated metadata joins."""
    if domain == 'battle':
        return dict(**trace['counts'], skipped=trace['skipped'], callbacks=trace['callbacks'])
    names = ('any_state_edges', 'traced_default_entries', 'traced_trigger_paths',
             'automatic_exits', 'conditional_exits', 'dispatched_calls',
             'non_empty_events', 'distinct_methods', 'unsupported_reasons')
    counts = {k: trace[k] for k in names}
    if domain == 'ui' and (clip_count != 22754 or not identical(trace.get('total_clips', clip_count), clip_count)):
        raise ValueError('Incomplete UI clips')
    return dict(**counts, controllers=trace[domain + '_controllers'],
                bundles=trace['ui_bundles' if domain == 'ui' else 'base_files_with_controllers'],
                clips=clip_count if domain == 'ui' else trace['total_clips'],
                events=trace['total_events'], unsupported=sum(trace['unsupported_reasons'].values()))


def read_pins(out=OUT, catalog=CATALOG_PATH, metadata=METADATA):
    recovery = out / 'recovery'
    raw = (out / 'code.json').read_bytes()
    code = json.loads(raw)
    pins = dict(code=sha256(raw).hexdigest(), catalog=digest(catalog), metadata=digest(metadata))
    if (code.get('version') != VERSION or pins['catalog'] != code.get('dmm_catalog')
            or pins['metadata'] != code.get('dmm_metadata_sha256')
            or pins['catalog'] != CATALOG_464 or pins['metadata'] != METADATA_464):
        raise ValueError('Animator snapshot pin mismatch')
    expected = {}
    for domain, filename in DATABASES.items():
        db_path = recovery / filename
        pins[filename] = digest(db_path)
        source = {'catalog': pins['catalog']}
        if domain != 'battle':
            source['version'] = VERSION
        if domain == 'base':
            source['metadata'] = pins['metadata']
        with closing(recover_media_and_ui.readonly(db_path)) as db:
            if db.execute('SELECT ' + ','.join(source) + ' FROM source').fetchall() != [tuple(source.values())]:
                raise ValueError(f'{domain} source pin mismatch')
            clip_count = db.execute('SELECT count(*) FROM clips').fetchone()[0]
        raw = (recovery / (domain + '_trace_summary.json')).read_bytes()
        pins[domain] = sha256(raw).hexdigest()
        trace = json.loads(raw)
        required = {'catalog': pins['catalog']}
        if domain != 'battle' or 'metadata' in trace:
            required['metadata'] = pins['metadata']
        if domain != 'battle' or 'errors' in trace:
            required['errors'] = []
        if domain == 'base' or 'version' in trace:
            required['version'] = VERSION
        if any(not identical(trace.get(k), v) for k, v in required.items()):
            raise ValueError(f'{domain} trace pin mismatch')
        expected[domain] = metrics(domain, trace, clip_count)
    validate_json(expected)
    return dict(pins=pins, expected=expected)


class Archive:
    """Little-endian fields, counted arrays and BinaryWriter UTF-8 strings, grouped by file."""

    def __init__(self, stream, usernames=None):
        self.stream = stream
        self.users = local_usernames() if usernames is None else usernames
        self.redactions = Counter()
        self.aliases = {}
        self.domain = ''
        self.encode = lru_cache(maxsize=65536)(self._encode)

    def pack(self, fmt, *values):
        self.stream.write(struct.pack('<' + fmt, *values))

    def _encode(self, value, label):
        try:
            validate_text(value, self.users)
            if label and value and not safe_text(value):
                raise ValueError('Unsafe event label')
        except ValueError:
            # Preserve equality, non-emptiness and distinct names without emitting originals.
            value = self.aliases.setdefault(value, '~' + str(len(self.aliases) + 1))
            validate_text(value, self.users)
            redacted = True
        else:
            if value.startswith('~'):
                value = '~' + value
            redacted = False
        data = value.encode('utf-8')
        size = len(data)
        prefix = bytearray()
        while size >= 128:
            prefix.append(128 | (size & 127))
            size >>= 7
        prefix.append(size)
        return bytes(prefix) + data, redacted

    def text(self, field, value):
        encoded, redacted = self.encode(value, field == 'text' and self.domain != 'battle')
        if redacted:
            self.redactions[field] += 1
        self.stream.write(encoded)

    def array(self, items, write):
        self.pack('i', len(items))
        for item in items:
            write(item['data'])

    def condition(self, c):
        self.pack('II', c['m_ConditionMode'], c['m_EventID'])

    def edge(self, e):
        self.pack('q??ddd', e['m_DestinationState'], e['m_HasExitTime'], e['m_HasFixedDuration'],
                  e['m_ExitTime'], e['m_TransitionDuration'], e['m_TransitionOffset'])
        self.array(e['m_ConditionConstantArray'], self.condition)

    def selector_edge(self, e):
        self.pack('q', e['m_Destination'])
        self.array(e['m_ConditionConstantArray'], self.condition)

    def selector(self, s):
        self.pack('?', s['m_IsEntry'])
        self.array(s['m_TransitionConstantArray'], self.selector_edge)

    def node(self, n):
        self.pack('qdi', n['m_ClipID'], n['m_CycleOffset'], len(n.get('m_ChildIndices', [])))

    def state(self, s):
        self.pack('IddIII', s['m_NameID'], s['m_Speed'], s['m_CycleOffset'],
                  s['m_TimeParamID'], s['m_SpeedParamID'], s['m_CycleOffsetParamID'])
        self.array(s['m_BlendTreeConstantArray'], lambda t: self.array(t['m_NodeArray'], self.node))
        self.array(s['m_TransitionConstantArray'], self.edge)

    def machine(self, m):
        self.pack('q', m['m_DefaultState'])
        self.array(m.get('m_SelectorStateConstantArray', []), self.selector)
        self.array(m['m_AnyStateTransitionConstantArray'], self.edge)
        self.array(m['m_StateConstantArray'], self.state)

    def controller(self, idx, name, program):
        self.pack('q', idx)
        self.text('controller', name)
        ctrl = program['m_Controller']
        self.pack('ii', len(ctrl['m_LayerArray']), len(program['m_TOS']))
        for code, label in program['m_TOS']:
            self.pack('I', code)
            self.text('names', label)
        params = ctrl['m_Values']['data']['m_ValueArray']
        self.pack('i', len(params))
        for p in params:
            self.pack('II', p['m_ID'], p['m_Type'])
        self.pack('i', len(program['m_AnimationClips']))
        for ref in program['m_AnimationClips']:
            self.pack('iq', ref['m_FileID'], ref['m_PathID'])
        self.array(ctrl['m_StateMachineArray'], self.machine)

    def bundle(self, db, group, event_table, name):
        self.text('bundle', name)
        machines = db.execute(f'SELECT id,name,program FROM machines WHERE {group}=? ORDER BY id',
                              (name,)).fetchall()
        self.pack('?i', name.startswith('prefabs/characters/'), len(machines))
        for idx, label, blob in machines:
            self.controller(idx, label, json.loads(zlib.decompress(blob)))
        clips = db.execute(f'SELECT id,name,fps,start,stop,looping FROM clips WHERE {group}=? ORDER BY id',
                           (name,)).fetchall()
        events = defaultdict(list)
        for row in db.execute(f'''SELECT clip,pos,seconds,method,int_arg,float_arg,text_arg,
                                         ref_file,ref_path,options FROM {event_table}
                                  WHERE {group}=? ORDER BY clip,pos''', (name,)):
            events[row[0]].append(row[1:])
        self.pack('i', len(clips))
        for idx, label, fps, start, stop, loop in clips:
            self.pack('q', idx)
            self.text('clip', label)
            rows = events.pop(idx, ())
            # SQLite stores non-finite NaN values as NULL. Restore an invalid clock
            # for the interpreter to classify instead of losing the entire file.
            clock = [float('nan') if v is None else v for v in (fps, start, stop)]
            self.pack('ddd?i', *clock, loop, len(rows))
            for pos, seconds, method, integer, real, text, file, path, options in rows:
                self.pack('id', pos, float('nan') if seconds is None else seconds)
                self.text('method', method)
                self.pack('id', integer, real)
                self.text('text', text)
                self.pack('iqi', file, path, options)
        if events:
            raise ValueError('Orphaned animation events')

    def write(self, databases):
        self.stream.write(b'ANIM\x01')
        for number, domain in enumerate(DATABASES):
            db = databases[domain]
            self.domain = domain
            group, table = ('file', 'animation_events') if domain == 'base' else ('bundle', 'events')
            names = db.execute(f'''SELECT {group} FROM machines UNION SELECT {group} FROM clips
                                   UNION SELECT {group} FROM {table} ORDER BY 1''').fetchall()
            self.pack('Bi', number, len(names))
            for name, in names:
                self.bundle(db, group, table, name)
        return dict(self.redactions)


RUNTIME = r'''using System.Globalization;

namespace Recovered.AnimatorRuntime;

public enum Domain { Battle, Ui, Base }
public sealed record Condition(uint Mode, uint Id);
public sealed record Edge(long Destination, bool Timed, bool Fixed, double ExitTime,
                          double Duration, double Offset, Condition[] Conditions);
public sealed record Route(long Destination, Condition[] Conditions);
public sealed record Selector(bool Entry, Route[] Routes);
public sealed record Node(long Clip, double Offset, int Children);
public sealed record State(uint Name, double Speed, double Offset, uint TimeId, uint SpeedId,
                           uint OffsetId, Node[][] Trees, Edge[] Exits);
public sealed record Machine(long Default, Selector[] Selectors, Edge[] Any, State[] States);
public sealed record Label(uint Id, string Text);
public sealed record Parameter(uint Id, uint Kind);
public sealed record Reference(int File, long Path);
public sealed record Controller(long Id, string Name, int Layers, Label[] Labels,
                                Parameter[] Parameters, Reference[] References, Machine[] Machines);
public sealed record Cue(int Position, double Seconds, string Method, int Integer, double Real,
                         string Text, Reference Target, int Options);
public sealed record Clip(long Id, string Name, double Fps, double Start, double Stop,
                          bool Loop, Cue[] Events);
public sealed record Bundle(string Name, bool Character, Controller[] Controllers, Clip[] Clips);
public sealed record Plan(string State, long Clip, double Speed, string Next, string Waiting, double Blend);
public sealed record Call(double Frame, double Seconds, Cue Data);
public sealed record Pass(Plan Action, string Name, double Fps, double Duration, bool Loop, int Calls);

public sealed class Unsupported : Exception
{
    public Unsupported(string reason) : base(reason) { }
}

public sealed class Interpreter
{
    readonly Domain domain;
    readonly Controller controller;
    readonly Dictionary<uint, string> names = new();
    readonly Dictionary<uint, uint> parameters = new();
    bool Strict => domain != Domain.Battle;

    public Interpreter(Domain domain, Controller controller)
    {
        this.domain = domain;
        this.controller = controller;
        foreach (var label in controller.Labels) names[label.Id] = label.Text;
        foreach (var param in controller.Parameters) parameters[param.Id] = param.Kind;
    }

    public Machine Single()
    {
        if (Strict && (controller.Layers == 0 || controller.Machines.Length == 0))
            throw new Unsupported("empty controller");
        if (controller.Layers != 1 || controller.Machines.Length != 1)
            throw new Unsupported("multiple layers");
        return controller.Machines[0];
    }

    bool IsTrigger(Condition c) => c.Mode == 1 && parameters.GetValueOrDefault(c.Id) == 9;

    string Trigger(Condition c)
    {
        if (!IsTrigger(c) || !names.TryGetValue(c.Id, out var name))
            throw new Unsupported("non-trigger condition");
        return name;
    }

    public string Trigger(Edge edge)
    {
        if (edge.Conditions.Length != 1) throw new Unsupported("compound trigger");
        return Trigger(edge.Conditions[0]);
    }

    string StateName(Machine m, long index)
    {
        if (index < 0 || index >= m.States.Length ||
            !names.TryGetValue(m.States[index].Name, out var name))
            throw new Unsupported("external state");
        return name;
    }

    Edge Select(Machine m, string trigger)
    {
        if (trigger == null)
        {
            if (Strict)
                foreach (var s in m.Selectors)
                    if (s.Entry && (s.Routes.Length != 1 || s.Routes[0].Conditions.Length != 0 ||
                                    s.Routes[0].Destination != m.Default))
                        throw new Unsupported("ambiguous entry selector");
            return null;
        }
        if (Strict && m.Any.Any(e => e.Conditions.Length == 0))
            throw new Unsupported("competing unconditional AnyState");
        var choices = m.Any.Where(e => Trigger(e) == trigger).ToArray();
        if (choices.Length != 1) throw new Unsupported("missing or ambiguous trigger");
        var edge = choices[0];
        if (Strict && edge.Timed && edge.ExitTime != 1)
            throw new Unsupported("nonstandard trigger exit time");
        return edge;
    }

    void Inspect(Machine m, State s)
    {
        if (!double.IsFinite(s.Speed)) throw new Unsupported("dynamic clock");
        if (s.Trees.Length > 1) throw new Unsupported("blend tree");
        if (s.Trees.Length == 0 || s.Trees[0].Length == 0) throw new Unsupported("missing clip");
        if (s.Trees[0].Length != 1 || s.Trees[0][0].Children != 0) throw new Unsupported("blend tree");
        var index = s.Trees[0][0].Clip;
        if (index < 0 || index >= controller.References.Length) throw new Unsupported("missing clip");
        var clip = controller.References[index];
        if (domain == Domain.Base && clip.File != 0) throw new Unsupported("nonlocal clip");
        if (clip.Path == 0) throw new Unsupported("missing clip");
        if (s.Exits.Length == 1)
        {
            var edge = s.Exits[0];
            StateName(m, edge.Destination);
            if (edge.Conditions.Length == 1) Trigger(edge.Conditions[0]);
        }
    }

    public Plan Entry(string trigger = null, bool atExit = false, string follow = null)
    {
        var m = Single();
        var edge = Select(m, trigger);
        long index = edge?.Destination ?? m.Default;
        if (Strict)
        {
            StateName(m, index);
            Inspect(m, m.States[index]);
        }
        if (edge != null)
        {
            if (edge.Timed && !(atExit && edge.ExitTime == 1))
                throw new Unsupported("trigger requires an exit boundary");
            if (edge.Duration != 0 || edge.Offset != 0)
                throw new Unsupported("delayed or blended trigger");
        }
        string name = StateName(m, index);
        var s = m.States[index];
        if (s.Speed <= 0 || s.Offset != 0 || s.TimeId != 0 || s.SpeedId != 0 || s.OffsetId != 0)
            throw new Unsupported("dynamic clock");
        if (s.Trees.Length != 1 || s.Trees[0].Length != 1) throw new Unsupported("blend tree");
        var node = s.Trees[0][0];
        if (node.Offset != 0 || node.Clip < 0 || node.Clip >= controller.References.Length)
            throw new Unsupported("offset or missing clip");
        var clip = controller.References[node.Clip];
        if (clip.File != 0 || clip.Path == 0) throw new Unsupported("nonlocal clip");
        string next = null, waiting = null;
        double blend = 0;
        if (s.Exits.Length > 1) throw new Unsupported("multiple exits");
        if (s.Exits.Length == 1)
        {
            var e = s.Exits[0];
            if (e.Offset != 0 || !e.Fixed) throw new Unsupported("relative or offset exit");
            if (e.Conditions.Length != 0)
            {
                if (e.Conditions.Length != 1 || e.Timed || !IsTrigger(e.Conditions[0]))
                    throw new Unsupported("complex conditional exit");
                waiting = names[e.Conditions[0].Id];
            }
            else if (!e.Timed || e.ExitTime != 1)
                throw new Unsupported("nonstandard exit time");
            if (string.IsNullOrEmpty(waiting) || waiting == follow)
            {
                next = StateName(m, e.Destination);
                blend = e.Duration;
            }
        }
        if (follow != null && follow != waiting) throw new Unsupported("no matching follow-up trigger");
        return new Plan(name, clip.Path, s.Speed, next, waiting, blend);
    }

    public Pass Execute(Plan action, IReadOnlyDictionary<long, Clip> clips, Action<Call> dispatch)
    {
        if (!clips.TryGetValue(action.Clip, out var clip))
            throw new Unsupported(Strict ? "missing clip" : "unsupported clip range");
        if (Strict)
        {
            if (!double.IsFinite(clip.Fps) || !double.IsFinite(clip.Start) || !double.IsFinite(clip.Stop))
                throw new Unsupported("unsupported clip range");
            if (clip.Stop <= clip.Start) throw new Unsupported("zero-length clip");
        }
        if (clip.Start != 0 || clip.Fps <= 0 || clip.Stop <= 0)
            throw new Unsupported("unsupported clip range");
        double previous = 0;
        var calls = new List<Call>();
        foreach (var cue in clip.Events)
        {
            double t = cue.Seconds;
            if (!double.IsFinite(t) || t < previous || t > clip.Stop + 1e-5)
                throw new Unsupported("event outside clip or unsorted");
            previous = t;
            if (cue.Method.Length == 0) continue;
            var data = Strict && (cue.Text.Length == 0 || cue.Text.StartsWith('~'))
                ? cue with { Text = null } : cue;
            var culture = CultureInfo.InvariantCulture;
            double frame = double.Parse((t * clip.Fps).ToString("F4", culture), culture);
            calls.Add(new Call(frame, t / action.Speed, data));
        }
        foreach (var call in calls) dispatch(call);
        return new Pass(action, clip.Name, clip.Fps, clip.Stop / action.Speed, clip.Loop, calls.Count);
    }
}
'''


def compile_runtime(stage):
    stage = stage.resolve()
    (stage / SOURCES[0]).write_text(RUNTIME, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_bytes((TEMPLATES / 'CheckAnimatorRuntime.cs.in').read_bytes())
    (stage / PROJECT).write_bytes((TEMPLATES / 'Recovery.csproj.in').read_bytes())
    for name in SOURCES:
        validate_text((stage / name).read_text('utf-8'))
    subprocess.run(['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo', '-v:q',
                    f'-p:RestoreSources={stage}', '-p:TreatWarningsAsErrors=true',
                    '-p:UseAppHost=false', '-p:DebugType=None', '-p:Deterministic=true',
                    f'-p:PathMap={stage}=.'], cwd=stage, check=True, env={**os.environ, **ENV})
    for name in (DLL, CONFIG):
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_json(json.loads((stage / CONFIG).read_bytes()))
    return stage / DLL


def run_runtime(dll, archive, expected=None):
    command = ['dotnet', str(dll), str(archive)]
    if expected is not None:
        command.append('--verify')
    proc = subprocess.run(command, input=json.dumps(expected).encode(), capture_output=True,
                          env={**os.environ, **ENV})
    if proc.returncode == 2 or not proc.stdout:
        raise ValueError('Compiled runtime rejected animator archive')
    result = json.loads(proc.stdout)
    validate_json(result)
    if (proc.returncode or not identical(result['parity_mismatches'], 0) or result['errors'] != []
            or not identical(result['roundtrip_bytes'], archive.stat().st_size)
            or result['roundtrip_bytes'] <= 0):
        raise ValueError('Animator round-trip or trace parity mismatch')
    if expected is not None and not identical({d: result[d] for d in DATABASES}, expected):
        raise ValueError('Animator domain mismatch')
    return result


def write_archive(path, recovery):
    with ExitStack() as stack:
        databases = {}
        for domain, filename in DATABASES.items():
            db = stack.enter_context(closing(recover_media_and_ui.readonly(recovery / filename)))
            db.execute('BEGIN')
            databases[domain] = db
        with path.open('wb') as stream:
            archive = Archive(stream)
            counts = archive.write(databases)
            return dict(redacted_strings=sum(counts.values()), redacted_by_field=counts,
                        distinct_redactions=len(archive.aliases))


def publish(stage, recovery, summary):
    if (stage / ARCHIVE).exists():
        raise ValueError('Temporary archive still present')
    validate_json(summary)
    target = recovery / 'animator_runtime'
    payload = json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n'
    pairs = [(stage / name, target / name) for name in ARTIFACTS]
    pairs.append((stage / SUMMARY, recovery / SUMMARY))
    for path, _ in pairs:
        if path.name in (SUMMARY, 'verified.json'):
            path.write_text(payload, encoding='utf-8', newline='\n')
            if not identical(json.loads(path.read_bytes()), summary):
                raise ValueError('Animator summary mismatch')
        if path.suffix == '.json':
            validate_json(json.loads(path.read_bytes()))
        if path.suffix == '.cs':
            validate_text(path.read_text('utf-8'))
    if digest(stage / DLL) != summary['dll_sha256']:
        raise ValueError('Animator binary changed')
    target.mkdir(exist_ok=True)
    publish_atomic_set(pairs)


def build(out=OUT, catalog=CATALOG_PATH, metadata=METADATA):
    recovery = out / 'recovery'
    snapshot = read_pins(out, catalog, metadata)
    pins = snapshot['pins']
    with TemporaryDirectory(dir=recovery) as directory:
        stage = Path(directory).resolve()
        dll = compile_runtime(stage)
        archive = stage / ARCHIVE
        redactions = write_archive(archive, recovery)
        result = run_runtime(dll, archive, snapshot['expected'])
        archive.unlink()
        if not identical([result['total_controllers'], result['total_clips'],
                          result['total_events'], result['total_dispatched']],
                         [14430, 64959, 428882, 402341]):
            raise ValueError('Incomplete animator inventory')
        summary = dict(**result, **redactions, version=VERSION, catalog=pins['catalog'],
                       metadata=pins['metadata'], dll_sha256=digest(dll))
        if not identical(read_pins(out, catalog, metadata), snapshot):
            raise ValueError('Animator inputs changed during verification')
        publish(stage, recovery, summary)
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
