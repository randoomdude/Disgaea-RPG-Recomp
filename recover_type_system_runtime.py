"""Project the pinned dispatch, attribute and native registration DBs into a pure .NET 6 runtime."""
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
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

from ui_trace import METADATA, OUT, _definitions, recover_media_and_ui

filters = _definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
publish_atomic_set = recover_media_and_ui.publish_atomic_set
VERSION = '4.6.4'
METADATA_464 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'

EXPECTED_DISPATCH = {
    'types': 12128,
    'methods': 82515,
    'parents_resolved': 11405,
    'parents_unresolved': 513,
    'parents_absent': 210,
    'dispatch_slots': 90108,
    'dispatch_direct': 88757,
    'dispatch_spec': 1060,
    'dispatch_empty': 291,
    'contracts': 22710,
    'contracts_direct': 22417,
    'contracts_spec': 293,
    'overrides': 3837,
    'unresolved_overrides': 389,
    'override_candidates': 69,
    'override_candidates_distinct_methods': 38,
    'accessors': 23747,
    'generic_owners': 912,
    'generic_types': 379,
    'generic_methods': 533,
    'generic_parameters': 1033,
    'generic_constraints': 400,
}

EXPECTED_ATTRIBUTES = {
    'ac_attribute_instances': 49329,
    'state_machines': 1501,
    'state_machines_iterator': 1494,
    'state_machines_async': 7,
    'require_components': 29,
    'serialize_fields': 12622,
    'custom_api_annotations': 17,
}

EXPECTED_NATIVE = {
    'assemblies': 66,
    'assembly_refs': 364,
    'assembly_csharp_refs': 32,
    'indirect_call_ranges': 2994,
    'indirect_call_params': 9177,
    'indirect_call_params_resolved': 7810,
    'field_refs': 838,
    'field_marshaled_sizes': 6636,
    'method_mapping_total': 82515,
    'verified_native_bodies': 0,
}

SLOT_KINDS = {'direct': 0, 'spec': 1, 'empty': 2}
ACCESSOR_ROLES = {'get': 0, 'set': 1, 'add': 2, 'remove': 3}
TARGET_KINDS = {
    'assembly': 0, 'event': 1, 'field': 2, 'method': 3,
    'param': 4, 'property': 5, 'return_param': 6, 'type': 7,
}
STATE_MACHINE_KINDS = {'iterator': 0, 'async': 1}

TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
ARCHIVE = 'type_system_runtime.bin'
SUMMARY = 'type_system_runtime_summary.json'
SOURCES = ('TypeSystemRuntime.cs', 'CheckTypeSystemRuntime.cs')
PROJECT = 'TypeSystemRuntime.csproj'
DLL = 'TypeSystemRuntime.dll'
CONFIG = 'TypeSystemRuntime.runtimeconfig.json'
ARTIFACTS = (*SOURCES, PROJECT, DLL, CONFIG, 'verified.json')
ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}
PATH_PATTERN = re.compile(
    r'file:|[a-z]:[/\\]|\\\\|//|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)', re.I)
EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)
EXEMPT_JSON_KEYS = frozenset({
    'dll_sha256', 'metadata_sha256', 'pe_sha256', 'elf_sha256',
    'dispatch_sha256', 'attributes_sha256', 'native_registration_sha256',
})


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
            or any(n and username_pattern(n).search(value) for n in usernames)):
        raise ValueError('Disallowed type-system text')


def validate_json(value, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for name, child in value.items():
            if name not in EXEMPT_JSON_KEYS:
                validate_text(name, usernames)
            validate_json(child, usernames)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError('Expected JSON value')


def validate_dll(data, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    for name in filter(None, usernames):
        for encoding in ('utf-8', 'utf-16le'):
            literal = re.escape(name.encode(encoding))
            if len(name) < 3:
                sep = rb'[/\\]' if encoding == 'utf-8' else rb'[/\\]\x00'
                literal = sep + literal + rb'(?:' + sep + rb'|$)'
            if re.search(literal, data, re.I):
                raise ValueError('Local user in type-system binary')


def digest(path):
    h = sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def check(ok, label):
    if not ok:
        raise ValueError('Type-system runtime mismatch in ' + label)


def verify_dispatch_db(db):
    rows = db.execute('SELECT metadata_sha256, summary FROM provenance').fetchall()
    check(len(rows) == 1 and rows[0][0] == METADATA_464, 'dispatch provenance')
    prov = json.loads(rows[0][1])
    check(
        prov.get('types') == EXPECTED_DISPATCH['types']
        and prov.get('methods') == EXPECTED_DISPATCH['methods']
        and prov.get('parents_resolved') == EXPECTED_DISPATCH['parents_resolved']
        and prov.get('parents_unresolved') == EXPECTED_DISPATCH['parents_unresolved']
        and prov.get('parents_absent') == EXPECTED_DISPATCH['parents_absent']
        and prov.get('direct') == EXPECTED_DISPATCH['dispatch_direct']
        and prov.get('spec') == EXPECTED_DISPATCH['dispatch_spec']
        and prov.get('empty') == EXPECTED_DISPATCH['dispatch_empty']
        and prov.get('contracts_direct') == EXPECTED_DISPATCH['contracts_direct']
        and prov.get('contracts_spec') == EXPECTED_DISPATCH['contracts_spec']
        and prov.get('overrides') == EXPECTED_DISPATCH['overrides']
        and prov.get('overrides_unresolved') == EXPECTED_DISPATCH['unresolved_overrides']
        and prov.get('override_candidate_pairs') == EXPECTED_DISPATCH['override_candidates']
        and prov.get('generic_parameters') == EXPECTED_DISPATCH['generic_parameters']
        and prov.get('constraints_resolved', 0) + prov.get('constraints_unresolved', 0)
        == EXPECTED_DISPATCH['generic_constraints']
        and sum(prov.get(r, 0) for r in ('get', 'set', 'add', 'remove')) == EXPECTED_DISPATCH['accessors'],
        'dispatch summary',
    )
    check(
        db.execute('SELECT count(*) FROM inheritance').fetchone()[0] == EXPECTED_DISPATCH['types']
        and db.execute('SELECT count(*) FROM methods').fetchone()[0] == EXPECTED_DISPATCH['methods']
        and db.execute('SELECT count(*) FROM dispatch').fetchone()[0] == EXPECTED_DISPATCH['dispatch_slots']
        and db.execute('SELECT count(*) FROM contracts').fetchone()[0] == EXPECTED_DISPATCH['contracts']
        and db.execute('SELECT count(*) FROM overrides').fetchone()[0] == EXPECTED_DISPATCH['overrides']
        and db.execute('SELECT count(*) FROM unresolved_overrides').fetchone()[0]
        == EXPECTED_DISPATCH['unresolved_overrides']
        and db.execute('SELECT count(*) FROM override_candidates').fetchone()[0]
        == EXPECTED_DISPATCH['override_candidates']
        and db.execute('SELECT count(*) FROM accessors').fetchone()[0] == EXPECTED_DISPATCH['accessors']
        and db.execute('SELECT count(*) FROM generic_owners').fetchone()[0] == EXPECTED_DISPATCH['generic_owners']
        and db.execute('SELECT count(*) FROM generic_parameters').fetchone()[0]
        == EXPECTED_DISPATCH['generic_parameters']
        and db.execute('SELECT count(*) FROM generic_constraints').fetchone()[0]
        == EXPECTED_DISPATCH['generic_constraints'],
        'dispatch inventory',
    )


def verify_attributes_db(db, summary):
    check(
        summary.get('metadata_sha256') == METADATA_464
        and summary.get('bad_ctors') == 0
        and summary.get('mismatch_byte_ranges') == 0
        and summary.get('unmatched_ac_targets') == 0
        and summary.get('retained_instances') == EXPECTED_ATTRIBUTES['ac_attribute_instances']
        and summary.get('state_machines_retained') == EXPECTED_ATTRIBUTES['state_machines']
        and summary.get('state_machines_iterator_retained') == EXPECTED_ATTRIBUTES['state_machines_iterator']
        and summary.get('state_machines_async_retained') == EXPECTED_ATTRIBUTES['state_machines_async']
        and summary.get('state_machines_excluded') == 70
        and summary.get('require_components_retained') == EXPECTED_ATTRIBUTES['require_components']
        and summary.get('serialize_fields_retained') == EXPECTED_ATTRIBUTES['serialize_fields']
        and summary.get('custom_api_annotations_retained') == EXPECTED_ATTRIBUTES['custom_api_annotations'],
        'attributes summary',
    )
    rows = db.execute('SELECT metadata_sha256 FROM provenance').fetchall()
    check(rows == [(METADATA_464,)], 'attributes provenance')
    check(
        db.execute('SELECT count(*) FROM ac_attribute_instances').fetchone()[0]
        == EXPECTED_ATTRIBUTES['ac_attribute_instances']
        and db.execute('SELECT count(*) FROM state_machines').fetchone()[0] == EXPECTED_ATTRIBUTES['state_machines']
        and db.execute('SELECT count(*) FROM require_components').fetchone()[0]
        == EXPECTED_ATTRIBUTES['require_components']
        and db.execute('SELECT count(*) FROM serialize_fields').fetchone()[0]
        == EXPECTED_ATTRIBUTES['serialize_fields']
        and db.execute('SELECT count(*) FROM custom_api_annotations').fetchone()[0]
        == EXPECTED_ATTRIBUTES['custom_api_annotations'],
        'attributes inventory',
    )


def verify_native_db(db, summary, db_sha256):
    meta = summary.get('metadata', {})
    cats = meta.get('method_mapping_categories', {})
    check(
        summary.get('version') == VERSION
        and summary.get('metadata_sha256') == METADATA_464
        and summary.get('sqlite_sha256') == db_sha256
        and summary.get('verified_native_bodies') == 0
        and meta.get('assemblies') == EXPECTED_NATIVE['assemblies']
        and meta.get('assembly_refs') == EXPECTED_NATIVE['assembly_refs']
        and meta.get('assembly_csharp_refs') == EXPECTED_NATIVE['assembly_csharp_refs']
        and meta.get('indirect_call_ranges') == EXPECTED_NATIVE['indirect_call_ranges']
        and meta.get('indirect_call_params') == EXPECTED_NATIVE['indirect_call_params']
        and meta.get('indirect_call_params_resolved') == EXPECTED_NATIVE['indirect_call_params_resolved']
        and meta.get('field_refs') == EXPECTED_NATIVE['field_refs']
        and meta.get('field_marshaled_sizes') == EXPECTED_NATIVE['field_marshaled_sizes']
        and sum(cats.values()) == EXPECTED_NATIVE['method_mapping_total'],
        'native_registration summary',
    )
    rows = db.execute('SELECT metadata_sha256, pe_sha256, elf_sha256, verified_native_bodies FROM provenance').fetchall()
    check(
        rows == [(METADATA_464, summary.get('pe_sha256'), summary.get('elf_sha256'), 0)],
        'native_registration provenance',
    )
    check(
        db.execute('SELECT count(*) FROM assemblies').fetchone()[0] == EXPECTED_NATIVE['assemblies']
        and db.execute('SELECT count(*) FROM assembly_refs').fetchone()[0] == EXPECTED_NATIVE['assembly_refs']
        and db.execute('SELECT count(*) FROM indirect_call_ranges').fetchone()[0]
        == EXPECTED_NATIVE['indirect_call_ranges']
        and db.execute('SELECT count(*) FROM indirect_call_params').fetchone()[0]
        == EXPECTED_NATIVE['indirect_call_params']
        and db.execute('SELECT count(*) FROM field_refs').fetchone()[0] == EXPECTED_NATIVE['field_refs']
        and db.execute('SELECT count(*) FROM field_marshaled_sizes').fetchone()[0]
        == EXPECTED_NATIVE['field_marshaled_sizes']
        and db.execute('SELECT sum(method_count) FROM method_mapping_categories').fetchone()[0]
        == EXPECTED_NATIVE['method_mapping_total'],
        'native_registration inventory',
    )


@contextmanager
def snapshot(out=OUT, metadata=METADATA):
    """Hold validated read transactions across archive construction and verification."""
    recovery = out / 'recovery'
    code_path = out / 'code.json'
    dispatch_db_path = recovery / 'dispatch.sqlite3'
    attr_db_path = recovery / 'attributes.sqlite3'
    attr_sum_path = recovery / 'attributes_summary.json'
    native_db_path = recovery / 'native_registration.sqlite3'
    native_sum_path = recovery / 'native_registration_summary.json'
    paths = [code_path, dispatch_db_path, attr_db_path, attr_sum_path, native_db_path, native_sum_path]
    if metadata is not None and Path(metadata).is_file():
        paths.append(Path(metadata))
    before = {path: digest(path) for path in paths}
    code = json.loads(code_path.read_bytes())
    check(
        code.get('version') == VERSION
        and code.get('dmm_metadata_sha256') == METADATA_464
        and code.get('types') == EXPECTED_DISPATCH['types']
        and code.get('methods') == EXPECTED_DISPATCH['methods']
        and (metadata is None or not Path(metadata).is_file() or before[Path(metadata)] == METADATA_464),
        'code pins',
    )
    attr_summary = json.loads(attr_sum_path.read_bytes())
    native_summary = json.loads(native_sum_path.read_bytes())
    pins = dict(
        version=VERSION,
        metadata_sha256=METADATA_464,
        dispatch_sha256=before[dispatch_db_path],
        attributes_sha256=before[attr_db_path],
        native_registration_sha256=before[native_db_path],
        pe_sha256=native_summary['pe_sha256'],
        elf_sha256=native_summary['elf_sha256'],
    )
    databases = {}
    with ExitStack() as stack:
        for name, db_path in [
            ('dispatch', dispatch_db_path),
            ('attributes', attr_db_path),
            ('native_registration', native_db_path),
        ]:
            db = stack.enter_context(closing(recover_media_and_ui.readonly(db_path)))
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            check(db.execute('PRAGMA quick_check').fetchall() == [('ok',)], name + ' integrity')
            databases[name] = db
        verify_dispatch_db(databases['dispatch'])
        verify_attributes_db(databases['attributes'], attr_summary)
        verify_native_db(databases['native_registration'], native_summary, before[native_db_path])
        yield pins, databases
        check(all(digest(path) == value for path, value in before.items()), 'input drift')


class Archive:
    """Counted little-endian binary writer with privacy redaction for all text fields."""
    def __init__(self, stream, usernames=None):
        self.stream = stream
        self.users = local_usernames() if usernames is None else usernames
        self.cache = {}
        self.redactions = Counter()

    def pack(self, fmt, *values):
        self.stream.write(struct.pack('<' + fmt, *values))

    def text(self, field, value):
        if value is None:
            value = ''
        if value not in self.cache:
            try:
                validate_text(value, self.users)
                data = value.encode('utf-8')
            except ValueError:
                data = None
            self.cache[value] = data
        data = self.cache[value]
        if data is None:
            self.redactions[field] += 1
            data = b''
        self.pack('i', len(data))
        self.stream.write(data)

    def _rows(self, db, sql):
        rows = db.execute(sql).fetchall()
        self.pack('i', len(rows))
        return rows

    def write(self, databases):
        disp = databases['dispatch']
        attr = databases['attributes']
        nat = databases['native_registration']

        self.stream.write(b'TSR1')
        vnb = nat.execute('SELECT verified_native_bodies FROM provenance').fetchone()[0]
        self.pack('i', vnb)

        for owner, pref, pid in self._rows(
                disp, 'SELECT owner, parent_ref, parent_id FROM inheritance ORDER BY owner'):
            self.pack('iii', owner, -1 if pref is None else pref, -1 if pid is None else pid)

        for mid, owner, tok, flags, impl, slot, arity in self._rows(
                disp, 'SELECT method_id, owner, token, flags, impl_flags, slot, arity '
                      'FROM methods ORDER BY method_id'):
            self.pack('7i', mid, owner, tok, flags, impl, -1 if slot is None else slot, arity)

        for mid, owner, tok, flags, arity in self._rows(
                disp, 'SELECT method_id, owner, token, flags, arity '
                      'FROM references_by_id ORDER BY method_id'):
            self.pack('5i', mid, owner, tok, flags, arity)

        for owner, slot, kind, target, spec in self._rows(
                disp, 'SELECT owner, slot, kind, target_method, method_spec '
                      'FROM dispatch ORDER BY owner, slot'):
            self.pack('iiBii', owner, slot, SLOT_KINDS[kind],
                      -1 if target is None else target, -1 if spec is None else spec)

        for owner, decl, slot in self._rows(
                disp, 'SELECT owner, declaration, slot FROM contracts ORDER BY owner, declaration'):
            self.pack('iii', owner, decl, slot)

        for mid, bmid, depth in self._rows(
                disp, 'SELECT method_id, base_method, depth FROM overrides ORDER BY method_id'):
            self.pack('iii', mid, bmid, depth)

        for mid, bown, pref, rdepth in self._rows(
                disp, 'SELECT method_id, boundary_owner, parent_ref, resolved_depth '
                      'FROM unresolved_overrides ORDER BY method_id'):
            self.pack('4i', mid, bown, pref, rdepth)

        for mid, cmid, cown in self._rows(
                disp, 'SELECT method_id, candidate_method, candidate_owner '
                      'FROM override_candidates ORDER BY method_id, candidate_method'):
            self.pack('iii', mid, cmid, cown)

        for owner, mtok, role, mid in self._rows(
                disp, 'SELECT owner, member_token, role, method_id '
                      'FROM accessors ORDER BY owner, member_token, role'):
            self.pack('iiBi', owner, mtok, ACCESSOR_ROLES[role], mid)

        for cid, owner, is_m, pcnt in self._rows(
                disp, 'SELECT container_id, owner, is_method, parameter_count '
                      'FROM generic_owners ORDER BY container_id'):
            self.pack('iiBi', cid, owner, 1 if is_m else 0, pcnt)

        for pid, cid, pos, flags in self._rows(
                disp, 'SELECT parameter_id, container_id, position, flags '
                      'FROM generic_parameters ORDER BY parameter_id'):
            self.pack('4i', pid, cid, pos, flags)

        for pid, pos, tref, tid in self._rows(
                disp, 'SELECT parameter_id, position, type_ref, type_id '
                      'FROM generic_constraints ORDER BY parameter_id, position'):
            self.pack('4i', pid, pos, tref, -1 if tid is None else tid)

        for iid, ridx, tkind, tid, otype, actor, atype, acnt, fcnt, pcnt, red in self._rows(
                attr, 'SELECT instance_id, range_idx, target_kind, target_id, owner_type_id, '
                      'attr_ctor_id, attr_type_id, arg_count, field_count, prop_count, redacted_args '
                      'FROM ac_attribute_instances ORDER BY instance_id'):
            self.pack('iiB7iB', iid, ridx, TARGET_KINDS[tkind], tid,
                      -1 if otype is None else otype, actor, atype, acnt, fcnt, pcnt, 1 if red else 0)

        for mid, otype, kind, smref, smid, oname, mname, smname in self._rows(
                attr, 'SELECT method_id, owner_type_id, kind, state_machine_type_ref, '
                      'state_machine_type_id, owner_name, method_name, state_machine_name '
                      'FROM state_machines ORDER BY method_id'):
            self.pack('iiBii', mid, otype, STATE_MACHINE_KINDS[kind],
                      smref, -1 if smid is None else smid)
            self.text('state_machine_owner', oname)
            self.text('state_machine_method', mname)
            self.text('state_machine_name', smname)

        for otype, ordinal, rtref, rtid, rname in self._rows(
                attr, 'SELECT owner_type_id, ordinal, required_type_ref, required_type_id, '
                      'required_type_name FROM require_components ORDER BY owner_type_id, ordinal'):
            self.pack('4i', otype, ordinal, rtref, -1 if rtid is None else rtid)
            self.text('require_component_name', rname)

        for fid, otype, hide, tip, hdr, rng, oname, fname in self._rows(
                attr, 'SELECT field_id, owner_type_id, has_hide_in_inspector, has_tooltip, '
                      'has_header, has_range, owner_name, field_name '
                      'FROM serialize_fields ORDER BY field_id'):
            flags = (1 if hide else 0) | (2 if tip else 0) | (4 if hdr else 0) | (8 if rng else 0)
            self.pack('iiB', fid, otype, flags)
            self.text('serialize_field_owner', oname)
            self.text('serialize_field_name', fname)

        for pid, otype, snake, req, oname, pname in self._rows(
                attr, 'SELECT property_id, owner_type_id, has_to_snake, has_require, '
                      'owner_name, property_name FROM custom_api_annotations ORDER BY property_id'):
            self.pack('iiBB', pid, otype, 1 if snake else 0, 1 if req else 0)
            self.text('custom_api_owner', oname)
            self.text('custom_api_property', pname)

        for aid, iid, rstart, rcnt, red, name in self._rows(
                nat, 'SELECT assembly_id, image_id, ref_start, ref_count, name_redacted, name '
                     'FROM assemblies ORDER BY assembly_id'):
            self.pack('4iB', aid, iid, rstart, rcnt, 1 if red else 0)
            self.text('assembly_name', name)

        for aid, pos, target in self._rows(
                nat, 'SELECT assembly_id, position, target_assembly_id '
                     'FROM assembly_refs ORDER BY assembly_id, position'):
            self.pack('iii', aid, pos, target)

        for rid, sidx, pcnt, rcnt in self._rows(
                nat, 'SELECT range_id, start_idx, param_count, resolved_count '
                     'FROM indirect_call_ranges ORDER BY range_id'):
            self.pack('4i', rid, sidx, pcnt, rcnt)

        for rid, pos, tref, tid in self._rows(
                nat, 'SELECT range_id, position, type_ref, type_id '
                     'FROM indirect_call_params ORDER BY range_id, position'):
            self.pack('4i', rid, pos, tref, -1 if tid is None else tid)

        for frid, tref, tid, flidx, fid in self._rows(
                nat, 'SELECT field_ref_id, type_ref, type_id, field_local_index, field_id '
                     'FROM field_refs ORDER BY field_ref_id'):
            self.pack('5i', frid, tref, -1 if tid is None else tid, flidx, -1 if fid is None else fid)

        for ordinal, fid, tref, tid, msize in self._rows(
                nat, 'SELECT ordinal, field_id, type_ref, type_id, marshaled_size '
                     'FROM field_marshaled_sizes ORDER BY ordinal'):
            self.pack('5i', ordinal, fid, tref, -1 if tid is None else tid, msize)

        for cat, mcnt in self._rows(
                nat, 'SELECT category, method_count FROM method_mapping_categories ORDER BY category'):
            self.text('method_category', cat)
            self.pack('i', mcnt)

        return dict(redacted_strings=sum(self.redactions.values()), redacted_by_field=dict(self.redactions))


RUNTIME = r'''using static Recovered.TypeSystem.Runtime;

namespace Recovered.TypeSystem;

public enum SlotKind : byte { Direct, Spec, Empty }
public enum AccessorRole : byte { Get, Set, Add, Remove }
public enum StateMachineKind : byte { Iterator, Async }

public sealed class TypeNode
{
    public int Owner, ParentRef, ParentId;
    public int Depth;
}

public sealed class MethodInfo
{
    public int MethodId, Owner, MetadataId, Flags, ImplFlags, Slot, Arity;
}

public sealed class MethodRef
{
    public int MethodId, Owner, MetadataId, Flags, Arity;
}

public sealed class DispatchSlot
{
    public int Owner, Slot, TargetMethod, MethodSpec;
    public SlotKind Kind;
}

public sealed class ContractBinding
{
    public int Owner, Declaration, Slot;
}

public sealed class OverrideLink
{
    public int MethodId, BaseMethod, Depth;
}

public sealed class UnresolvedOverride
{
    public int MethodId, BoundaryOwner, ParentRef, ResolvedDepth;
}

public sealed class OverrideCandidate
{
    public int MethodId, CandidateMethod, CandidateOwner;
}

public sealed class AccessorLink
{
    public int Owner, MemberId, MethodId;
    public AccessorRole Role;
}

public sealed class GenericOwner
{
    public int ContainerId, Owner, ParamCount;
    public bool IsMethod;
}

public sealed class GenericParam
{
    public int ParamId, ContainerId, Position, Flags;
}

public sealed class GenericConstraint
{
    public int ParamId, Position, TypeRef, TypeId;
}

public sealed class AttrInstance
{
    public int InstanceId, RangeIdx, TargetId, OwnerTypeId, AttrCtorId, AttrTypeId;
    public int ArgCount, FieldCount, PropCount;
    public byte TargetKind;
    public bool RedactedArgs;
}

public sealed class StateMachineLink
{
    public int MethodId, OwnerTypeId, StateMachineTypeRef, StateMachineTypeId;
    public StateMachineKind Kind;
    public string OwnerName = "", MethodName = "", StateMachineName = "";
}

public sealed class RequireCompLink
{
    public int OwnerTypeId, Ordinal, RequiredTypeRef, RequiredTypeId;
    public string RequiredTypeName = "";
}

public sealed class SerializeFieldLink
{
    public int FieldId, OwnerTypeId;
    public byte Flags;
    public string OwnerName = "", FieldName = "";
}

public sealed class CustomApiLink
{
    public int PropertyId, OwnerTypeId;
    public bool HasToSnake, HasRequire;
    public string OwnerName = "", PropertyName = "";
}

public sealed class AssemblyRecord
{
    public int AssemblyId, ImageId, RefStart, RefCount;
    public bool NameRedacted;
    public string Name = "";
}

public sealed class AssemblyRefRecord
{
    public int AssemblyId, Position, TargetAssemblyId;
}

public sealed class IndirectCallRange
{
    public int RangeId, StartIdx, ParamCount, ResolvedCount;
}

public sealed class IndirectCallParam
{
    public int RangeId, Position, TypeRef, TypeId;
}

public sealed class FieldRefRecord
{
    public int FieldRefId, TypeRef, TypeId, FieldLocalIndex, FieldId;
}

public sealed class FieldMarshaledSize
{
    public int Ordinal, FieldId, TypeRef, TypeId, MarshaledSize;
}

public sealed class MethodCategory
{
    public string Category = "";
    public int MethodCount;
}

public sealed class TypeInspection
{
    public int type_id, parent_id, parent_ref, inheritance_depth;
    public string parent_status = "";
    public int method_count, dispatch_slots, dispatch_direct, dispatch_spec, dispatch_empty;
    public int contracts, overrides, unresolved_overrides, accessors;
    public int state_machines, require_components, serialize_fields, custom_api_annotations;
}

public sealed class Metrics
{
    public int types, methods, references;
    public int parents_resolved, parents_unresolved, parents_absent, inheritance_max_depth;
    public Dictionary<string, int> inheritance_depth_histogram = new();
    public int dispatch_slots, dispatch_direct, dispatch_spec, dispatch_empty;
    public int contracts, contracts_direct, contracts_spec;
    public int overrides, overrides_in_graph, overrides_external_chain;
    public int unresolved_overrides, override_candidates, override_candidates_distinct_methods;
    public int accessors, accessors_get, accessors_set, accessors_add, accessors_remove;
    public int generic_owners, generic_types, generic_methods, generic_parameters;
    public int generic_constraints, generic_constraints_resolved, generic_constraints_unresolved;
    public int ac_attribute_instances, state_machines, state_machines_iterator, state_machines_async;
    public int require_components, serialize_fields, custom_api_annotations;
    public int assemblies, assembly_refs, assembly_csharp_refs;
    public int indirect_call_ranges, indirect_call_params, indirect_call_params_resolved;
    public int field_refs, field_refs_resolved;
    public int field_marshaled_sizes, field_marshaled_sizes_resolved;
    public int method_mapping_total, verified_native_bodies;
    public int parity_mismatches, roundtrip_bytes;
    public string[] errors = Array.Empty<string>();

    void Compare(int actual, int expected)
    {
        if (actual != expected) parity_mismatches++;
    }

    internal void Check(Runtime model)
    {
        Compare(types, model.Types.Count);
        Compare(types, parents_resolved + parents_unresolved + parents_absent);
        Compare(types, inheritance_depth_histogram.Values.Sum());
        Compare(methods, model.Methods.Count);
        Compare(references, model.References.Count);
        Compare(dispatch_slots, model.Dispatch.Count);
        Compare(dispatch_slots, dispatch_direct + dispatch_spec + dispatch_empty);
        Compare(contracts, model.Contracts.Count);
        Compare(contracts, contracts_direct + contracts_spec);
        Compare(overrides, model.Overrides.Count);
        Compare(overrides, overrides_in_graph + overrides_external_chain);
        Compare(unresolved_overrides, model.UnresolvedOverrides.Count);
        Compare(override_candidates, model.OverrideCandidates.Count);
        Compare(accessors, model.Accessors.Count);
        Compare(accessors, accessors_get + accessors_set + accessors_add + accessors_remove);
        Compare(generic_owners, model.GenericOwners.Count);
        Compare(generic_owners, generic_types + generic_methods);
        Compare(generic_parameters, model.GenericParams.Count);
        Compare(generic_constraints, model.GenericConstraints.Count);
        Compare(generic_constraints, generic_constraints_resolved + generic_constraints_unresolved);
        Compare(ac_attribute_instances, model.Attributes.Count);
        Compare(state_machines, model.StateMachines.Count);
        Compare(state_machines, state_machines_iterator + state_machines_async);
        Compare(require_components, model.RequireComponents.Count);
        Compare(serialize_fields, model.SerializeFields.Count);
        Compare(custom_api_annotations, model.CustomApiAnnotations.Count);
        Compare(assemblies, model.Assemblies.Count);
        Compare(assembly_refs, model.AssemblyRefs.Count);
        Compare(indirect_call_ranges, model.IndirectCallRanges.Count);
        Compare(indirect_call_params, model.IndirectCallParams.Count);
        Compare(field_refs, model.FieldRefs.Count);
        Compare(field_marshaled_sizes, model.FieldMarshaledSizes.Count);
        Compare(method_mapping_total, methods);
        Compare(verified_native_bodies, 0);
        Require(parity_mismatches == 0);
    }
}

public sealed class Runtime
{
    public int VerifiedNativeBodies;
    public readonly List<TypeNode> Types = new();
    public readonly List<MethodInfo> Methods = new();
    public readonly List<MethodRef> References = new();
    public readonly List<DispatchSlot> Dispatch = new();
    public readonly List<ContractBinding> Contracts = new();
    public readonly List<OverrideLink> Overrides = new();
    public readonly List<UnresolvedOverride> UnresolvedOverrides = new();
    public readonly List<OverrideCandidate> OverrideCandidates = new();
    public readonly List<AccessorLink> Accessors = new();
    public readonly List<GenericOwner> GenericOwners = new();
    public readonly List<GenericParam> GenericParams = new();
    public readonly List<GenericConstraint> GenericConstraints = new();
    public readonly List<AttrInstance> Attributes = new();
    public readonly List<StateMachineLink> StateMachines = new();
    public readonly List<RequireCompLink> RequireComponents = new();
    public readonly List<SerializeFieldLink> SerializeFields = new();
    public readonly List<CustomApiLink> CustomApiAnnotations = new();
    public readonly List<AssemblyRecord> Assemblies = new();
    public readonly List<AssemblyRefRecord> AssemblyRefs = new();
    public readonly List<IndirectCallRange> IndirectCallRanges = new();
    public readonly List<IndirectCallParam> IndirectCallParams = new();
    public readonly List<FieldRefRecord> FieldRefs = new();
    public readonly List<FieldMarshaledSize> FieldMarshaledSizes = new();
    public readonly List<MethodCategory> MethodCategories = new();

    readonly Dictionary<int, TypeNode> typeById = new();
    readonly Dictionary<int, MethodInfo> methodById = new();
    readonly Dictionary<int, MethodRef> refById = new();
    readonly Dictionary<(int, int), DispatchSlot> dispatchBySlot = new();

    public static void Require(bool ok)
    {
        if (!ok) throw new InvalidDataException();
    }

    public Metrics Run()
    {
        var m = new Metrics { verified_native_bodies = VerifiedNativeBodies };
        Require(VerifiedNativeBodies == 0);

        typeById.Clear();
        methodById.Clear();
        refById.Clear();
        dispatchBySlot.Clear();

        foreach (var t in Types)
        {
            Require(t.Owner >= 0 && t.ParentRef >= -1 && t.ParentId >= -1);
            Require(typeById.TryAdd(t.Owner, t));
            if (t.ParentId >= 0) m.parents_resolved++;
            else if (t.ParentRef >= 0) m.parents_unresolved++;
            else m.parents_absent++;
        }
        m.types = Types.Count;

        var depthHist = new Dictionary<int, int>();
        foreach (var t in Types)
        {
            var visiting = new Dictionary<int, byte>();
            int cur = t.Owner;
            int depth = 0;
            while (typeById.TryGetValue(cur, out var node))
            {
                Require(visiting.TryAdd(cur, 0));
                if (node.ParentId < 0) break;
                depth++;
                cur = node.ParentId;
            }
            t.Depth = depth;
            if (depth > m.inheritance_max_depth) m.inheritance_max_depth = depth;
            depthHist[depth] = depthHist.TryGetValue(depth, out var prev) ? prev + 1 : 1;
        }
        for (int d = 0; d <= m.inheritance_max_depth; d++)
            if (depthHist.TryGetValue(d, out var cnt)) m.inheritance_depth_histogram[d.ToString()] = cnt;

        foreach (var mi in Methods)
        {
            Require(mi.MethodId >= 0 && mi.Arity >= 0 && typeById.TryGetValue(mi.Owner, out _));
            Require(methodById.TryAdd(mi.MethodId, mi));
        }
        m.methods = Methods.Count;

        foreach (var r in References)
        {
            Require(r.MethodId >= 0 && r.Arity >= 0 && refById.TryAdd(r.MethodId, r));
        }
        m.references = References.Count;

        foreach (var d in Dispatch)
        {
            Require(d.Slot >= 0 && typeById.TryGetValue(d.Owner, out _) && dispatchBySlot.TryAdd((d.Owner, d.Slot), d));
            if (d.Kind == SlotKind.Direct)
            {
                Require(d.TargetMethod >= 0 && d.MethodSpec == -1 && refById.TryGetValue(d.TargetMethod, out _));
                m.dispatch_direct++;
            }
            else if (d.Kind == SlotKind.Spec)
            {
                Require(d.TargetMethod == -1 && d.MethodSpec >= 0);
                m.dispatch_spec++;
            }
            else
            {
                Require(d.Kind == SlotKind.Empty && d.TargetMethod == -1 && d.MethodSpec == -1);
                m.dispatch_empty++;
            }
        }
        m.dispatch_slots = Dispatch.Count;

        var seenContracts = new Dictionary<(int, int), byte>();
        foreach (var c in Contracts)
        {
            Require(typeById.TryGetValue(c.Owner, out _) && seenContracts.TryAdd((c.Owner, c.Declaration), 0));
            Require(refById.TryGetValue(c.Declaration, out var declRef));
            Require(dispatchBySlot.TryGetValue((c.Owner, c.Slot), out var slot));
            if (slot.Kind == SlotKind.Direct)
            {
                var targetRef = refById[slot.TargetMethod];
                Require(declRef.Arity == targetRef.Arity);
                m.contracts_direct++;
            }
            else if (slot.Kind == SlotKind.Spec)
            {
                m.contracts_spec++;
            }
            else
            {
                Require(false);
            }
        }
        m.contracts = Contracts.Count;

        var overrideByMethod = new Dictionary<int, OverrideLink>();
        foreach (var o in Overrides)
        {
            Require(o.Depth > 0 && overrideByMethod.TryAdd(o.MethodId, o));
            Require(methodById.TryGetValue(o.MethodId, out var mi));
            Require(refById.TryGetValue(o.BaseMethod, out var baseRef));
            Require(mi.Arity == baseRef.Arity);
            int cur = mi.Owner;
            bool externalChain = false;
            for (int step = 0; step < o.Depth; step++)
            {
                if (typeById.TryGetValue(cur, out var node))
                {
                    Require(node.ParentId >= 0);
                    cur = node.ParentId;
                }
                else
                {
                    Require(!typeById.TryGetValue(baseRef.Owner, out _) && baseRef.Owner != cur);
                    externalChain = true;
                    break;
                }
            }
            if (externalChain)
            {
                m.overrides_external_chain++;
            }
            else
            {
                Require(cur == baseRef.Owner);
                m.overrides_in_graph++;
            }
        }
        m.overrides = Overrides.Count;

        var unresolvedByMethod = new Dictionary<int, UnresolvedOverride>();
        foreach (var u in UnresolvedOverrides)
        {
            Require(u.ResolvedDepth >= 0 && u.ParentRef >= 0);
            Require(!overrideByMethod.TryGetValue(u.MethodId, out _) && unresolvedByMethod.TryAdd(u.MethodId, u));
            Require(methodById.TryGetValue(u.MethodId, out var mi));
            int cur = mi.Owner;
            for (int step = 0; step < u.ResolvedDepth; step++)
            {
                Require(typeById.TryGetValue(cur, out var node) && node.ParentId >= 0);
                cur = node.ParentId;
            }
            Require(cur == u.BoundaryOwner);
            Require(typeById.TryGetValue(cur, out var boundary));
            Require(boundary.ParentId == -1 && boundary.ParentRef == u.ParentRef);
        }
        m.unresolved_overrides = UnresolvedOverrides.Count;

        var seenCandidates = new Dictionary<(int, int), byte>();
        var candidateMethods = new Dictionary<int, byte>();
        foreach (var c in OverrideCandidates)
        {
            Require(unresolvedByMethod.TryGetValue(c.MethodId, out _));
            Require(seenCandidates.TryAdd((c.MethodId, c.CandidateMethod), 0));
            candidateMethods.TryAdd(c.MethodId, 0);
        }
        m.override_candidates = OverrideCandidates.Count;
        m.override_candidates_distinct_methods = candidateMethods.Count;

        var seenAccessors = new Dictionary<(int, int, AccessorRole), byte>();
        foreach (var a in Accessors)
        {
            Require(seenAccessors.TryAdd((a.Owner, a.MemberId, a.Role), 0));
            Require(methodById.TryGetValue(a.MethodId, out var mi) && mi.Owner == a.Owner);
            switch (a.Role)
            {
                case AccessorRole.Get: m.accessors_get++; break;
                case AccessorRole.Set: m.accessors_set++; break;
                case AccessorRole.Add: m.accessors_add++; break;
                case AccessorRole.Remove: m.accessors_remove++; break;
                default: throw new InvalidDataException();
            }
        }
        m.accessors = Accessors.Count;

        var genOwnerById = new Dictionary<int, GenericOwner>();
        var seenGenOwner = new Dictionary<(int, bool), byte>();
        var genParamCounts = new Dictionary<int, int>();
        foreach (var g in GenericOwners)
        {
            Require(g.ParamCount > 0 && genOwnerById.TryAdd(g.ContainerId, g)
                    && seenGenOwner.TryAdd((g.Owner, g.IsMethod), 0));
            if (g.IsMethod)
            {
                Require(methodById.TryGetValue(g.Owner, out _));
                m.generic_methods++;
            }
            else
            {
                Require(typeById.TryGetValue(g.Owner, out _));
                m.generic_types++;
            }
            genParamCounts[g.ContainerId] = 0;
        }
        m.generic_owners = GenericOwners.Count;

        var genParamById = new Dictionary<int, GenericParam>();
        var seenGenParamPos = new Dictionary<(int, int), byte>();
        foreach (var p in GenericParams)
        {
            Require(genParamById.TryAdd(p.ParamId, p));
            Require(genOwnerById.TryGetValue(p.ContainerId, out var owner));
            Require(p.Position >= 0 && p.Position < owner.ParamCount
                    && seenGenParamPos.TryAdd((p.ContainerId, p.Position), 0));
            genParamCounts[p.ContainerId]++;
        }
        foreach (var g in GenericOwners)
            Require(genParamCounts[g.ContainerId] == g.ParamCount);
        m.generic_parameters = GenericParams.Count;

        var seenConstraintPos = new Dictionary<(int, int), byte>();
        foreach (var c in GenericConstraints)
        {
            Require(genParamById.TryGetValue(c.ParamId, out _)
                    && seenConstraintPos.TryAdd((c.ParamId, c.Position), 0));
            if (c.TypeId >= 0) m.generic_constraints_resolved++;
            else m.generic_constraints_unresolved++;
        }
        m.generic_constraints = GenericConstraints.Count;

        var seenAttr = new Dictionary<int, byte>();
        foreach (var a in Attributes)
        {
            Require(seenAttr.TryAdd(a.InstanceId, 0) && a.TargetKind <= 7);
            if (a.OwnerTypeId >= 0) Require(typeById.TryGetValue(a.OwnerTypeId, out _));
            else Require(a.TargetKind == 0);
        }
        m.ac_attribute_instances = Attributes.Count;

        var seenSm = new Dictionary<int, byte>();
        foreach (var s in StateMachines)
        {
            Require(seenSm.TryAdd(s.MethodId, 0));
            Require(methodById.TryGetValue(s.MethodId, out var mi));
            Require(mi.Owner == s.OwnerTypeId && s.StateMachineTypeId >= 0
                    && typeById.TryGetValue(s.StateMachineTypeId, out _));
            if (s.Kind == StateMachineKind.Iterator) m.state_machines_iterator++;
            else m.state_machines_async++;
        }
        m.state_machines = StateMachines.Count;

        var seenReq = new Dictionary<(int, int), byte>();
        foreach (var r in RequireComponents)
        {
            Require(typeById.TryGetValue(r.OwnerTypeId, out _)
                    && seenReq.TryAdd((r.OwnerTypeId, r.Ordinal), 0));
        }
        m.require_components = RequireComponents.Count;

        var seenSf = new Dictionary<int, byte>();
        foreach (var f in SerializeFields)
        {
            Require(seenSf.TryAdd(f.FieldId, 0) && typeById.TryGetValue(f.OwnerTypeId, out _) && f.Flags <= 15);
        }
        m.serialize_fields = SerializeFields.Count;

        var seenApi = new Dictionary<int, byte>();
        foreach (var c in CustomApiAnnotations)
        {
            Require(seenApi.TryAdd(c.PropertyId, 0) && typeById.TryGetValue(c.OwnerTypeId, out _));
        }
        m.custom_api_annotations = CustomApiAnnotations.Count;

        var asmById = new Dictionary<int, AssemblyRecord>();
        var asmRefCounts = new Dictionary<int, int>();
        foreach (var a in Assemblies)
        {
            Require(a.AssemblyId >= 0 && a.RefCount >= 0 && asmById.TryAdd(a.AssemblyId, a));
            asmRefCounts[a.AssemblyId] = 0;
            if (a.Name == "Assembly-CSharp") m.assembly_csharp_refs = a.RefCount;
        }
        m.assemblies = Assemblies.Count;

        var seenAsmRef = new Dictionary<(int, int), byte>();
        foreach (var r in AssemblyRefs)
        {
            Require(asmById.TryGetValue(r.AssemblyId, out var asm)
                    && asmById.TryGetValue(r.TargetAssemblyId, out _));
            Require(r.Position >= 0 && r.Position < asm.RefCount
                    && seenAsmRef.TryAdd((r.AssemblyId, r.Position), 0));
            asmRefCounts[r.AssemblyId]++;
        }
        foreach (var a in Assemblies)
            Require(asmRefCounts[a.AssemblyId] == a.RefCount);
        m.assembly_refs = AssemblyRefs.Count;

        var rangeById = new Dictionary<int, IndirectCallRange>();
        var rangeCounts = new Dictionary<int, int>();
        var rangeResolved = new Dictionary<int, int>();
        int expectedStart = 0;
        foreach (var r in IndirectCallRanges)
        {
            Require(r.RangeId >= 0 && r.ParamCount >= 0 && r.ResolvedCount >= 0 && r.ResolvedCount <= r.ParamCount);
            Require(r.StartIdx == expectedStart && rangeById.TryAdd(r.RangeId, r));
            expectedStart += r.ParamCount;
            rangeCounts[r.RangeId] = 0;
            rangeResolved[r.RangeId] = 0;
        }
        m.indirect_call_ranges = IndirectCallRanges.Count;

        var seenIndParam = new Dictionary<(int, int), byte>();
        foreach (var p in IndirectCallParams)
        {
            Require(rangeById.TryGetValue(p.RangeId, out var rng));
            Require(p.Position >= 0 && p.Position < rng.ParamCount
                    && seenIndParam.TryAdd((p.RangeId, p.Position), 0));
            rangeCounts[p.RangeId]++;
            if (p.TypeId >= 0)
            {
                rangeResolved[p.RangeId]++;
                m.indirect_call_params_resolved++;
            }
        }
        foreach (var r in IndirectCallRanges)
            Require(rangeCounts[r.RangeId] == r.ParamCount && rangeResolved[r.RangeId] == r.ResolvedCount);
        m.indirect_call_params = IndirectCallParams.Count;

        var seenFieldRef = new Dictionary<int, byte>();
        foreach (var f in FieldRefs)
        {
            Require(f.FieldRefId >= 0 && seenFieldRef.TryAdd(f.FieldRefId, 0));
            if (f.TypeId >= 0 && f.FieldId >= 0) m.field_refs_resolved++;
        }
        m.field_refs = FieldRefs.Count;

        var seenFieldSize = new Dictionary<int, byte>();
        foreach (var f in FieldMarshaledSizes)
        {
            Require(f.Ordinal >= 0 && seenFieldSize.TryAdd(f.Ordinal, 0));
            if (f.TypeId >= 0) m.field_marshaled_sizes_resolved++;
        }
        m.field_marshaled_sizes = FieldMarshaledSizes.Count;

        var seenCat = new Dictionary<string, byte>();
        foreach (var c in MethodCategories)
        {
            Require(c.MethodCount >= 0 && seenCat.TryAdd(c.Category, 0));
            m.method_mapping_total += c.MethodCount;
        }

        m.Check(this);
        return m;
    }

    public TypeInspection Inspect(int typeId)
    {
        Require(typeById.TryGetValue(typeId, out var node));
        var ownedMethods = new Dictionary<int, byte>();
        foreach (var mi in Methods)
            if (mi.Owner == typeId) ownedMethods.TryAdd(mi.MethodId, 0);
        int dispTotal = 0, dispDirect = 0, dispSpec = 0, dispEmpty = 0;
        foreach (var d in Dispatch)
        {
            if (d.Owner != typeId) continue;
            dispTotal++;
            if (d.Kind == SlotKind.Direct) dispDirect++;
            else if (d.Kind == SlotKind.Spec) dispSpec++;
            else dispEmpty++;
        }
        return new TypeInspection
        {
            type_id = typeId,
            parent_id = node.ParentId,
            parent_ref = node.ParentRef,
            parent_status = node.ParentId >= 0 ? "resolved" : (node.ParentRef >= 0 ? "unresolved" : "absent"),
            inheritance_depth = node.Depth,
            method_count = ownedMethods.Count,
            dispatch_slots = dispTotal,
            dispatch_direct = dispDirect,
            dispatch_spec = dispSpec,
            dispatch_empty = dispEmpty,
            contracts = Contracts.Count(c => c.Owner == typeId),
            overrides = Overrides.Count(o => ownedMethods.TryGetValue(o.MethodId, out _)),
            unresolved_overrides = UnresolvedOverrides.Count(u => ownedMethods.TryGetValue(u.MethodId, out _)),
            accessors = Accessors.Count(a => a.Owner == typeId),
            state_machines = StateMachines.Count(s => s.OwnerTypeId == typeId),
            require_components = RequireComponents.Count(r => r.OwnerTypeId == typeId),
            serialize_fields = SerializeFields.Count(f => f.OwnerTypeId == typeId),
            custom_api_annotations = CustomApiAnnotations.Count(c => c.OwnerTypeId == typeId),
        };
    }
}
'''


def compile_runtime(stage):
    stage = stage.resolve()
    (stage / SOURCES[0]).write_text(RUNTIME, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_bytes((TEMPLATES / (SOURCES[1] + '.in')).read_bytes())
    (stage / PROJECT).write_bytes((TEMPLATES / 'Recovery.csproj.in').read_bytes())
    for name in SOURCES:
        validate_text((stage / name).read_text('utf-8'))
    subprocess.run(
        ['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo', '-v:q',
         f'-p:RestoreSources={stage}', '-p:TreatWarningsAsErrors=true',
         '-p:UseAppHost=false', '-p:DebugType=None', '-p:Deterministic=true',
         f'-p:PathMap={stage}=.'],
        cwd=stage, check=True, env={**os.environ, **ENV},
    )
    for name in (DLL, CONFIG):
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_json(json.loads((stage / CONFIG).read_bytes()))
    validate_dll((stage / DLL).read_bytes())
    return stage / DLL


def run_runtime(dll, archive, inspect_type_id=None):
    command = ['dotnet', str(dll), str(archive)]
    if inspect_type_id is not None:
        command.extend(['--inspect', str(inspect_type_id)])
    proc = subprocess.run(command, capture_output=True, env={**os.environ, **ENV})
    if proc.returncode:
        raise ValueError('Compiled runtime rejected type-system archive')
    result = json.loads(proc.stdout)
    validate_json(result)
    report = result['report'] if inspect_type_id is not None else result
    check(
        report['roundtrip_bytes'] == archive.stat().st_size > 0
        and report['errors'] == [] and report['parity_mismatches'] == 0,
        'round trip',
    )
    return result


def verify_report(report):
    expected = {**EXPECTED_DISPATCH, **EXPECTED_ATTRIBUTES, **EXPECTED_NATIVE, 'parity_mismatches': 0}
    for field, value in expected.items():
        check(type(report.get(field)) is int and report[field] == value, field)
    check(report['overrides_in_graph'] + report['overrides_external_chain'] == EXPECTED_DISPATCH['overrides'],
          'overrides breakdown')
    check(sum(report['inheritance_depth_histogram'].values()) == EXPECTED_DISPATCH['types'],
          'inheritance histogram')
    check(report['inheritance_max_depth'] > 0, 'inheritance max depth')


def publish(stage, recovery, summary):
    check(not (stage / ARCHIVE).exists(), 'archive cleanup')
    validate_json(summary)
    target = recovery / 'type_system_runtime'
    payload = (json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
    pairs = [(stage / name, target / name) for name in ARTIFACTS]
    pairs.append((stage / SUMMARY, recovery / SUMMARY))
    for path, _ in pairs:
        if path.name in (SUMMARY, 'verified.json'):
            path.write_bytes(payload)
        if path.suffix == '.json':
            validate_json(json.loads(path.read_bytes()))
        if path.suffix == '.cs':
            validate_text(path.read_text('utf-8'))
    validate_dll((stage / DLL).read_bytes())
    check(digest(stage / DLL) == summary['dll_sha256'], 'binary')
    target.mkdir(exist_ok=True)
    publish_atomic_set(pairs)


def build(out=OUT, metadata=METADATA):
    recovery = out / 'recovery'
    with ExitStack() as stack:
        with snapshot(out, metadata) as (pins, databases):
            stage = Path(stack.enter_context(TemporaryDirectory(dir=recovery))).resolve()
            dll = compile_runtime(stage)
            archive = stage / ARCHIVE
            with archive.open('wb') as stream:
                redactions = Archive(stream).write(databases)
            result = run_runtime(dll, archive)
            archive.unlink()
            verify_report(result)
            summary = dict(**pins, **result, **redactions, dll_sha256=digest(dll))
        publish(stage, recovery, summary)
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
