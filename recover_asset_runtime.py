"""Project pinned asset metadata into a temporary archive for the standalone .NET runtime."""

from collections import Counter
from contextlib import ExitStack, closing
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
from zipfile import ZipFile

from recover_resource_paths import (
    Inputs, TemplateIndex, VERSION, catalog_source, compile_template, filters,
    publish_atomic_set, readonly, stable_file, verify_pins, verify_unchanged,
)


ARCHIVE = 'asset_runtime.bin'
TARGET = 'asset_runtime'
SUMMARY = 'asset_runtime_summary.json'
RUNTIME = 'AssetCatalogRuntime'
SOURCE = RUNTIME + '.cs'
CHECK = 'CheckAssetRuntime.cs'
PROJECT = RUNTIME + '.csproj'
DLL = RUNTIME + '.dll'
CONFIG = RUNTIME + '.runtimeconfig.json'
ARTIFACTS = (SOURCE, CHECK, PROJECT, DLL, CONFIG, 'verified.json')
ROOT = Path(__file__).resolve().parent
DEPENDENCY_SNAPSHOT = Path('.local/snapshots/4.6.4-b82b8055d62e.zip')
DATABASES = {
    'manifest_db': 'images_and_manifest.sqlite3', 'atlas_db': 'atlases.sqlite3',
    'static_db': 'static_assets.sqlite3', 'base_db': 'base_assets.sqlite3',
    'paths_db': 'resource_paths.sqlite3', 'assets_db': 'assets.sqlite3',
}
ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}
DIGEST_FIELDS = {'dll_sha256', 'constants_sha256', 'manifest_summary_sha256'}
EXTRA = re.compile(r'key|sign|cert|license|crypt', re.I)
PATH_FORMS = (
    r'file:|[a-z]:[/\\]|\\\\|//|'
    r'[/\\](?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)'
)
PATH = re.compile(PATH_FORMS + r'|(?<![\w.])/(?:[^\s]|$)', re.I)
TEMPLATE_PATH = re.compile(PATH_FORMS + r'|(?<![\w.}])/(?:[^\s]|$)', re.I)
DLL_PATH = re.compile(PATH_FORMS + r'|(?<![\w.])/[\w.-]+[/\\]', re.I)
INT = struct.Struct('<i')
HEADER = b'ACRT\x01\x00\x00\x00'
EXPECTED = {
    'bundles_total': 57040, 'dependency_edges': 311125, 'dag_active_nodes': 40700,
    'templates_total': 824, 'source_templates_matched': 569,
    'source_bundles_matched': 20880, 'source_template_match_rows': 21197,
    'sprites_total': 165828, 'atlas_sprites': 104433, 'image_sprites': 61385, 'static_sprites': 10,
    'textures_total': 40382, 'atlas_textures': 6029, 'image_textures': 34339, 'static_textures': 14,
    'empty_legacy_atlas_textures': 2,
    'fonts_total': 4, 'glyphs_total': 13221,
    'shaders_total': 33, 'static_shaders': 6, 'base_shaders': 27,
    'shader_properties_total': 495, 'static_shader_properties': 36, 'base_shader_properties': 459,
}


def safe_getpass_user():
    try:
        return getpass.getuser()
    except Exception:
        return None


def local_usernames():
    return {Path.home().name, os.getenv('USERNAME'), os.getenv('USER'), safe_getpass_user()}


class Privacy:
    def __init__(self, usernames=None):
        names = set(local_usernames() if usernames is None else usernames) - {'', None}
        self.long = tuple(re.compile(re.escape(name), re.I) for name in sorted(names) if len(name) >= 3)
        short = '|'.join(re.escape(name) for name in sorted(names) if len(name) < 3)
        self.short = re.compile(rf'(?<![^\W_])(?:{short})(?![^\W_])', re.I) if short else None
        self.dll_short = re.compile(rf'[/\\](?:{short})(?:[/\\]|\Z)', re.I) if short else None
        self.permits = lru_cache(maxsize=8192)(self.permits)

    def permits(self, value, *, template=False, digest_field=False):
        if not isinstance(value, str):
            raise TypeError('Expected text')
        if ((TEMPLATE_PATH if template else PATH).search(value)
                or any(pattern.search(value) for pattern in self.long)
                or (self.short and self.short.search(value))):
            return False
        return ((digest_field and value in DIGEST_FIELDS)
                or not any(pattern.search(value) for pattern in (filters.EXCLUDED, filters.SENSITIVE, EXTRA)))

    def check(self, value, **options):
        if not self.permits(value, **options):
            raise ValueError('Private text in asset runtime data')

    def json(self, value):
        if isinstance(value, dict):
            for name, child in value.items():
                self.check(name, digest_field=True)
                self.json(child)
        elif isinstance(value, list):
            for child in value:
                self.json(child)
        elif isinstance(value, str):
            self.check(value)
        elif value is not None and type(value) not in (int, float, bool):
            raise TypeError('Expected JSON value')

    def dll(self, value):
        # Managed metadata may store text as UTF-8 or unaligned UTF-16LE.
        decoded = (value.decode('utf-8', 'replace'), value.decode('utf-16-le', 'replace'),
                   value[1:].decode('utf-16-le', 'replace'))
        for variant in decoded:
            if any(pattern.search(variant) for pattern in self.long):
                raise ValueError('Local username in asset runtime binary')
            for item in re.finditer(r'[^\x00-\x20\x7f-\x9f\ufffd]+', variant):
                if DLL_PATH.search(item[0]) or (self.dll_short and self.dll_short.search(item[0])):
                    raise ValueError('Local path in asset runtime binary')


def require(condition, label):
    if not condition:
        raise ValueError(f'Asset runtime input mismatch ({label})')


def files_for(inputs):
    return {
        **inputs.files(),
        **{name: inputs.destination / file for name, file in DATABASES.items()},
        'paths_summary': inputs.destination / 'resource_paths_summary.json',
        'dependency_snapshot': DEPENDENCY_SNAPSHOT,
    }


def read_pins(inputs=Inputs()):
    files = files_for(inputs)
    contents = {name: files[name].read_bytes() for name in ('code', 'verified', 'manifest_summary', 'paths_summary')}
    fingerprints = {
        name: sha256(contents[name]).hexdigest() if name in contents else stable_file(path, name.endswith('_db'))
        for name, path in files.items()
    }
    source, _, manifest = verify_pins(contents, fingerprints)
    paths = json.loads(contents['paths_summary'])
    require(all(paths.get(name) == value for name, value in source.items()) and paths.get('errors') == [],
            'resource path receipt pins')
    require(all(paths.get(name) == EXPECTED[target] for name, target in (
        ('templates_total', 'templates_total'), ('templates_matched', 'source_templates_matched'),
        ('bundles_total', 'bundles_total'), ('bundles_matched', 'source_bundles_matched'),
        ('template_match_rows', 'source_template_match_rows'),
    )), 'resource path receipt counts')
    require(all(manifest.get(name) == EXPECTED[target] for name, target in (
        ('manifest_bundles', 'bundles_total'), ('images_sprites', 'image_sprites'),
        ('images_textures', 'image_textures'),
    )), 'image manifest receipt counts')
    return files, fingerprints, source, manifest


def check_sources(dbs, source, dependency_catalog, dependency_snapshot):
    catalog, metadata, version = (source[name] for name in ('catalog', 'metadata', 'version'))
    for name, query, expected in (
        ('manifest_db', 'SELECT catalog,version FROM source', (catalog, version)),
        ('atlas_db', 'SELECT catalog,version FROM source', (catalog, version)),
        ('static_db', 'SELECT catalog,version FROM source', (catalog, version)),
        ('base_db', 'SELECT catalog,metadata,version FROM source', (catalog, metadata, version)),
        ('assets_db', 'SELECT catalog FROM source', (catalog,)),
        ('paths_db', 'SELECT ' + ','.join(source) + ' FROM source', tuple(source.values())),
    ):
        require(dbs[name].execute(query).fetchall() == [expected], name + ' source')
    master = dict(dbs['master_db'].execute(
        "SELECT key,value FROM metadata WHERE key IN ('catalog_sha256','snapshot_sha256','version')"))
    require(master == {'catalog_sha256': dependency_catalog, 'snapshot_sha256': dependency_snapshot,
                       'version': version}, 'dependency database source')


class ArchiveWriter:
    """Write counted little-endian rows and UTF-8 text with a signed byte length."""

    def __init__(self, stream, privacy):
        self.stream = stream
        self.privacy = privacy
        self.redactions = Counter()

    def pack(self, fmt, *values):
        self.stream.write(struct.pack('<' + fmt, *values))

    def text(self, value, *, template=False):
        if value is None:
            self.stream.write(INT.pack(-1))
            return
        self.privacy.check(value, template=template)
        raw = value.encode('utf-8')
        self.stream.write(INT.pack(len(raw)))
        self.stream.write(raw)

    def optional(self, label, value):
        if value is not None and not self.privacy.permits(value):
            self.redactions[label] += 1
            value = None
        self.text(value)

    def rows(self, count, rows, write):
        self.stream.write(INT.pack(count))
        emitted = 0
        for row in rows:
            write(row)
            emitted += 1
        require(count == emitted, 'archive section size')

    def table(self, db, table, columns, order, write):
        count, = db.execute(f'SELECT count(*) FROM {table}').fetchone()
        self.rows(count, db.execute(f'SELECT {columns} FROM {table} ORDER BY {order}'), write)

    def bundle(self, row):
        idx, path, size, category, outgoing, incoming, linked = row
        self.pack('i', idx)
        self.text(path)
        self.pack('q', size)
        self.text(category)
        self.pack('iii', outgoing, incoming, linked)

    def template(self, row):
        idx, value, parts, matches = row
        self.pack('i', idx)
        self.text(value, template=True)
        self.pack('ii', parts, matches)

    def match(self, row):
        bundle, template, first, second, linked = row
        self.pack('ii', bundle, template)
        self.text(first)
        self.text(second)
        self.pack('i', linked)


def write_bundles(writer, dbs, catalog, dependency_catalog, manifest_receipt):
    master = dbs['master_db']
    resources = {path: (category, size, digest) for path, category, size, digest in master.execute(
        'SELECT path,category,bytes,unity_hash FROM resources')}
    assets = {path: (size, digest) for path, size, digest in dbs['assets_db'].execute(
        'SELECT bundle,size,digest FROM bundles')}
    ids = {}
    redacted = set()
    linked = set()
    categories = Counter()

    def bundle_rows():
        for idx, (path, category, size, digest, out_deps, in_deps, link_count) in enumerate(
                dbs['manifest_db'].execute('SELECT bundle,category,size,digest,out_deps,in_deps,link_count '
                                           'FROM manifest ORDER BY bundle')):
            require(path in catalog and size == catalog[path]['size']
                    and path in dependency_catalog and resources.get(path) == (
                        category, dependency_catalog[path]['size'], dependency_catalog[path]['hash'])
                    and assets.get(path) == (size, digest), 'bundle inventory')
            ids[path] = idx
            categories[category] += 1
            if link_count > 0:
                linked.add(idx)
            if not writer.privacy.permits(path):
                redacted.add(idx)
            yield idx, None if idx in redacted else path, size, category, out_deps, in_deps, int(idx in linked)

    writer.rows(len(catalog), bundle_rows(), writer.bundle)
    require(ids.keys() == catalog.keys() == dependency_catalog.keys() == resources.keys() == assets.keys()
            and categories == manifest_receipt['manifest_categories']
            and len(linked) == manifest_receipt['manifest_linked_bundles'], 'manifest coverage')
    writer.table(master, 'dependencies', 'bundle,dependency', 'bundle,dependency',
                 lambda row: writer.pack('ii', ids[row[0]], ids[row[1]]))
    return ids, redacted, linked


def write_templates(writer, db, ids, redacted, linked):
    templates = {}
    masked = []
    coverage = {}

    def template_rows():
        for idx, (owner, field, value, is_pattern, parts, matches) in enumerate(db.execute(
                'SELECT owner,field,template,is_parameterized,placeholder_count,matched_bundles '
                'FROM templates ORDER BY owner,field')):
            template = compile_template(owner, field, value)
            require((int(template.pattern is not None), template.placeholder_count) == (is_pattern, parts),
                    'resource template shape')
            templates[owner, field] = idx
            coverage[idx] = matches
            if not writer.privacy.permits(value, template=True):
                masked.append(template)
                value = None
            yield idx, value, parts, matches

    writer.rows(EXPECTED['templates_total'], template_rows(), writer.template)
    # A masked template occupies its original slot. Prove from the reference
    # matcher, independently of bundle_matches, that it cannot match public paths.
    blocked = TemplateIndex(masked)
    require(not any(next(blocked.matches(path), None) for path, idx in ids.items() if idx not in redacted),
            'redacted template has a public match')
    counts = Counter()

    def match_row(row):
        path, owner, field, first, second, was_linked = row
        bundle = ids[path]
        template = templates[owner, field]
        require(was_linked == int(bundle in linked), 'resource match linkage')
        counts[template] += 1
        if bundle in redacted:
            first = second = None
        writer.match((bundle, template, first, second, was_linked))

    writer.table(db, 'bundle_matches', 'bundle,owner,field,param0,param1,was_manifest_linked',
                 'bundle,owner,field', match_row)
    require(all(counts[idx] == expected for idx, expected in coverage.items()), 'resource template coverage')


def write_images(writer, dbs, ids):
    sources = ((0, dbs['atlas_db'], ''), (1, dbs['manifest_db'], 'image_'), (2, dbs['static_db'], ''))
    for table, columns, fmt in (
        ('sprites', 'rect_x,rect_y,rect_w,rect_h,pivot_x,pivot_y,pixels_to_units', '7d'),
        ('textures', 'width,height,format', 'iii'),
    ):
        def rows():
            for area, db, prefix in sources:
                for path, obj, *data in db.execute(
                        f'SELECT bundle,path_id,{columns} FROM {prefix}{table} ORDER BY bundle,path_id'):
                    yield area, ids[path], obj, *data

        count = sum(db.execute(f'SELECT count(*) FROM {prefix}{table}').fetchone()[0]
                    for _, db, prefix in sources)
        writer.rows(count, rows(), lambda row: writer.pack('iiq' + fmt, *row))


def write_fonts(writer, db, ids):
    fonts = {}

    def font(row):
        path, obj, name, kind, glyphs, chars, atlas = row
        fonts[path, obj] = len(fonts)
        kind = {'legacy': 0, 'tmp_sdf': 1}[kind]
        atlas = json.loads(atlas)
        refs = atlas['m_AtlasTextures'] if kind else [atlas]
        writer.pack('iq', ids[path], obj)
        writer.optional('font_names', name)
        writer.pack('iii', kind, glyphs, chars)
        writer.rows(len(refs), refs, lambda ref: writer.pack('iq', ref['m_FileID'], ref['m_PathID']))

    def glyph(row):
        path, obj, pos, idx, raw = row
        data = json.loads(raw)
        require(idx == data['m_Index'], 'glyph index')
        rect = data['m_GlyphRect']
        metric = data['m_Metrics']
        writer.pack('9i6d', fonts[path, obj], pos, idx, data['m_AtlasIndex'], data['m_ClassDefinitionType'],
                    *(rect['m_' + field] for field in ('X', 'Y', 'Width', 'Height')),
                    *(metric['m_' + field] for field in ('Width', 'Height', 'HorizontalBearingX',
                                                        'HorizontalBearingY', 'HorizontalAdvance')),
                    data['m_Scale'])

    writer.table(db, 'fonts', 'bundle,path_id,name,kind,glyph_count,character_count,atlas', 'bundle,path_id', font)
    writer.table(db, 'glyphs', 'bundle,font,pos,glyph_index,descriptor', 'bundle,font,pos', glyph)


def write_shaders(writer, dbs, ids):
    base = dbs['base_db']
    files = {}
    shaders = {}

    def base_file(row):
        name, = row
        files[name] = len(files)
        writer.optional('base_file_names', name)

    writer.table(base, 'files', 'file', 'file', base_file)
    sources = ((2, dbs['static_db'], 'bundle', ids), (3, base, 'file', files))

    def shader(row):
        area, source, obj, name, count, raw = row
        shaders[area, source, obj] = len(shaders)
        passes = json.loads(raw)
        require(len(passes) == count, 'shader pass counts')
        writer.pack('iiq', area, source, obj)
        writer.optional('shader_names', name)
        writer.rows(count, passes, lambda value: writer.pack('i', value))

    def prop(row):
        area, source, obj, pos, name, kind, description, raw, texture = row
        writer.pack('iii', shaders[area, source, obj], pos, kind)
        writer.optional('property_names', name)
        writer.optional('property_descriptions', description)
        writer.pack('4d', *json.loads(raw))
        writer.optional('property_textures', texture)

    def section(table, id_col, fields, emit):
        def rows():
            for area, db, column, lookup in sources:
                for src, *data in db.execute(f'SELECT {column},{id_col},{fields} FROM {table} '
                                             f'ORDER BY {column},{id_col},{order}'):
                    yield area, lookup[src], *data

        order = 'name' if table == 'shaders' else 'pos'
        count = sum(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for _, db, _, _ in sources)
        writer.rows(count, rows(), emit)

    section('shaders', 'path_id', 'name,subshader_count,pass_counts', shader)
    section('shader_properties', 'shader', 'pos,name,type,description,default_values,default_texture', prop)


def write_archive(path, files, fingerprints, source, manifest, privacy):
    catalog = catalog_source.catalog_from(files['catalog'].read_bytes())
    # The database graph was imported from an earlier capture of the same version.
    # The two inventories join by path, each retaining its own provenance.
    with ZipFile(files['dependency_snapshot']) as snapshot:
        dependency_raw = snapshot.read(catalog_source.CATALOG)
    dependency_digest = sha256(dependency_raw).hexdigest()
    dependency_catalog = catalog_source.catalog_from(dependency_raw)
    with ExitStack() as stack:
        dbs = {name: stack.enter_context(closing(readonly(files[name])))
               for name in (*DATABASES, 'master_db')}
        for db in dbs.values():
            db.execute('BEGIN')
        check_sources(dbs, source, dependency_digest, fingerprints['dependency_snapshot'])
        stream = stack.enter_context(path.open('wb'))
        stream.write(HEADER)
        writer = ArchiveWriter(stream, privacy)
        ids, redacted, linked = write_bundles(writer, dbs, catalog, dependency_catalog, manifest)
        write_templates(writer, dbs['paths_db'], ids, redacted, linked)
        write_images(writer, dbs, ids)
        write_fonts(writer, dbs['static_db'], ids)
        write_shaders(writer, dbs, ids)
    return dict(dependency_catalog=dependency_digest, dependency_snapshot=fingerprints['dependency_snapshot'],
                redacted_asset_labels=sum(writer.redactions.values()), asset_label_redactions=dict(writer.redactions))


def compile_runtime(stage, privacy=None):
    stage = stage.resolve()
    privacy = Privacy() if privacy is None else privacy
    (stage / SOURCE).write_text(CSHARP_RUNTIME, encoding='utf-8', newline='\n')
    (stage / CHECK).write_bytes((ROOT / 'recovery_templates' / (CHECK + '.in')).read_bytes())
    (stage / PROJECT).write_text(CSHARP_PROJECT, encoding='utf-8', newline='\n')
    for name in (SOURCE, CHECK):
        privacy.check((stage / name).read_text('utf-8'))
    subprocess.run(['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo', '-v:q',
                    f'-p:RestoreSources={stage}', f'-p:PathMap={stage}=.'],
                   cwd=stage, check=True, env={**os.environ, **ENV})
    for name in (DLL, CONFIG):
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    privacy.dll((stage / DLL).read_bytes())
    privacy.json(json.loads((stage / CONFIG).read_bytes()))
    return stage / DLL


def run_runtime(dll, archive, privacy=None):
    privacy = Privacy() if privacy is None else privacy
    process = subprocess.run(['dotnet', str(dll), str(archive)], capture_output=True, check=False,
                             env={**os.environ, **ENV})
    if process.returncode not in (0, 1) or not process.stdout:
        raise ValueError('Compiled runtime rejected the asset archive')
    result = json.loads(process.stdout)
    privacy.json(result)
    if (process.returncode or result['errors'] or result['parity_mismatches'] != 0
            or result['roundtrip_bytes'] != archive.stat().st_size or result['roundtrip_bytes'] <= 0):
        raise ValueError(f"Asset archive verification failed ({result['errors']})")
    return result


def publish(stage, recovery, summary, privacy):
    if (stage / ARCHIVE).exists():
        raise ValueError('Temporary asset archive is present')
    privacy.json(summary)
    privacy.dll((stage / DLL).read_bytes())
    require(stable_file(stage / DLL) == summary['dll_sha256'], 'staged binary')
    for name in (SOURCE, CHECK):
        privacy.check((stage / name).read_text('utf-8'))
    privacy.json(json.loads((stage / CONFIG).read_bytes()))
    payload = (json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
    for name in (SUMMARY, 'verified.json'):
        (stage / name).write_bytes(payload)
    target = recovery / TARGET
    target.mkdir(exist_ok=True)
    publish_atomic_set([(stage / name, target / name) for name in ARTIFACTS]
                       + [(stage / SUMMARY, recovery / SUMMARY)])


def build(inputs=Inputs()):
    privacy = Privacy()
    files, fingerprints, source, manifest = read_pins(inputs)
    with TemporaryDirectory(dir=inputs.destination) as directory:
        stage = Path(directory).resolve()
        dll = compile_runtime(stage, privacy)
        archive = stage / ARCHIVE
        labels = write_archive(archive, files, fingerprints, source, manifest, privacy)
        result = run_runtime(dll, archive, privacy)
        require(all(type(result.get(name)) is int and result[name] == value for name, value in EXPECTED.items()),
                'live inventory')
        archive.unlink()
        summary = dict(result, **source, **labels, dll_sha256=stable_file(dll))
        verify_unchanged(files, fingerprints)
        publish(stage, inputs.destination, summary, privacy)
    return summary


CSHARP_PROJECT = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net6.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
    <Deterministic>true</Deterministic>
    <DebugType>none</DebugType>
    <UseAppHost>false</UseAppHost>
    <UseSharedCompilation>false</UseSharedCompilation>
  </PropertyGroup>
</Project>
"""


CSHARP_RUNTIME = r'''using System.Text;
using System.Text.RegularExpressions;

namespace AssetCatalogRuntime;

public sealed record Bundle(int Id, string? Path, long Size, string? Category,
    int Outgoing, int Incoming, int Linked);
public sealed record Edge(int From, int To);
public sealed record PathTemplate(int Id, string? Value, int Parts, int SourceMatches);
public sealed record PathMatch(int Bundle, int Template, string? First, string? Second, int Linked);
public sealed record Sprite(int Area, int Bundle, long Object, double X, double Y, double Width,
    double Height, double PivotX, double PivotY, double PixelsPerUnit);
public sealed record Texture(int Area, int Bundle, long Object, int Width, int Height, int Format);
public sealed record AtlasRef(int File, long Object);
public sealed record Font(int Bundle, long Object, string? Name, int Kind, int DeclaredGlyphs,
    int DeclaredCharacters, AtlasRef[] Atlases);
public sealed record Glyph(int Font, int Position, int Index, int Atlas, int Class,
    int X, int Y, int Width, int Height, double MetricWidth, double MetricHeight,
    double BearingX, double BearingY, double Advance, double Scale);
public sealed record Shader(int Area, int Container, long Object, string? Name, int[] Passes);
public sealed record ShaderProperty(int Shader, int Position, int Kind, string? Name, string? Description,
    double X, double Y, double Z, double W, string? Texture);

public sealed record AssetCatalog(Bundle[] Bundles, Edge[] Edges, PathTemplate[] Templates,
    PathMatch[] SourceMatches, Sprite[] Sprites, Texture[] Textures, Font[] Fonts, Glyph[] Glyphs,
    string?[] BaseFiles, Shader[] Shaders, ShaderProperty[] Properties)
{
    private const int Marker = 0x54524341;
    private const int Edition = 1;

    public static AssetCatalog Read(Stream stream)
    {
        using var wire = new ArchiveWire(stream, true);
        if (wire.Int() != Marker || wire.Int() != Edition)
            throw new InvalidDataException();
        var result = Transfer(wire, null);
        if (stream.Position != stream.Length)
            throw new InvalidDataException();
        return result;
    }

    public void Write(Stream stream)
    {
        using var wire = new ArchiveWire(stream, false);
        wire.Int(Marker);
        wire.Int(Edition);
        Transfer(wire, this);
    }

    private static AssetCatalog Transfer(ArchiveWire wire, AssetCatalog? catalog) => new(
        wire.Rows(catalog?.Bundles, (w, r) => new Bundle(w.Int(r?.Id ?? 0), w.Text(r?.Path),
            w.Long(r?.Size ?? 0), w.Text(r?.Category), w.Int(r?.Outgoing ?? 0),
            w.Int(r?.Incoming ?? 0), w.Int(r?.Linked ?? 0))),
        wire.Rows(catalog?.Edges, (w, r) => new Edge(w.Int(r?.From ?? 0), w.Int(r?.To ?? 0))),
        wire.Rows(catalog?.Templates, (w, r) => new PathTemplate(w.Int(r?.Id ?? 0), w.Text(r?.Value),
            w.Int(r?.Parts ?? 0), w.Int(r?.SourceMatches ?? 0))),
        wire.Rows(catalog?.SourceMatches, (w, r) => new PathMatch(w.Int(r?.Bundle ?? 0),
            w.Int(r?.Template ?? 0), w.Text(r?.First), w.Text(r?.Second), w.Int(r?.Linked ?? 0))),
        wire.Rows(catalog?.Sprites, (w, r) => new Sprite(w.Int(r?.Area ?? 0), w.Int(r?.Bundle ?? 0),
            w.Long(r?.Object ?? 0), w.Real(r?.X ?? 0), w.Real(r?.Y ?? 0), w.Real(r?.Width ?? 0),
            w.Real(r?.Height ?? 0), w.Real(r?.PivotX ?? 0), w.Real(r?.PivotY ?? 0), w.Real(r?.PixelsPerUnit ?? 0))),
        wire.Rows(catalog?.Textures, (w, r) => new Texture(w.Int(r?.Area ?? 0), w.Int(r?.Bundle ?? 0),
            w.Long(r?.Object ?? 0), w.Int(r?.Width ?? 0), w.Int(r?.Height ?? 0), w.Int(r?.Format ?? 0))),
        wire.Rows(catalog?.Fonts, (w, r) => new Font(w.Int(r?.Bundle ?? 0), w.Long(r?.Object ?? 0),
            w.Text(r?.Name), w.Int(r?.Kind ?? 0), w.Int(r?.DeclaredGlyphs ?? 0),
            w.Int(r?.DeclaredCharacters ?? 0),
            w.Rows(r?.Atlases, (a, t) => new AtlasRef(a.Int(t?.File ?? 0), a.Long(t?.Object ?? 0))))),
        wire.Rows(catalog?.Glyphs, (w, r) => new Glyph(w.Int(r?.Font ?? 0), w.Int(r?.Position ?? 0),
            w.Int(r?.Index ?? 0), w.Int(r?.Atlas ?? 0), w.Int(r?.Class ?? 0), w.Int(r?.X ?? 0),
            w.Int(r?.Y ?? 0), w.Int(r?.Width ?? 0), w.Int(r?.Height ?? 0), w.Real(r?.MetricWidth ?? 0),
            w.Real(r?.MetricHeight ?? 0), w.Real(r?.BearingX ?? 0), w.Real(r?.BearingY ?? 0),
            w.Real(r?.Advance ?? 0), w.Real(r?.Scale ?? 0))),
        wire.Rows(catalog?.BaseFiles, (w, r) => w.Text(r)),
        wire.Rows(catalog?.Shaders, (w, r) => new Shader(w.Int(r?.Area ?? 0), w.Int(r?.Container ?? 0),
            w.Long(r?.Object ?? 0), w.Text(r?.Name), w.Rows(r?.Passes, (a, count) => a.Int(count)))),
        wire.Rows(catalog?.Properties, (w, r) => new ShaderProperty(w.Int(r?.Shader ?? 0),
            w.Int(r?.Position ?? 0), w.Int(r?.Kind ?? 0), w.Text(r?.Name), w.Text(r?.Description),
            w.Real(r?.X ?? 0), w.Real(r?.Y ?? 0), w.Real(r?.Z ?? 0), w.Real(r?.W ?? 0), w.Text(r?.Texture))));
}

internal sealed class ArchiveWire : IDisposable
{
    private static readonly Encoding Utf = new UTF8Encoding(false, true);
    private readonly Stream stream;
    private readonly BinaryReader? reader;
    private readonly BinaryWriter? writer;
    private long Remaining => stream.Length - stream.Position;

    internal ArchiveWire(Stream stream, bool reading)
    {
        this.stream = stream;
        if (reading) reader = new BinaryReader(stream, Utf, true);
        else writer = new BinaryWriter(stream, Utf, true);
    }

    internal int Int(int value = 0)
    {
        if (reader is not null) return reader.ReadInt32();
        writer!.Write(value);
        return value;
    }

    internal long Long(long value)
    {
        if (reader is not null) return reader.ReadInt64();
        writer!.Write(value);
        return value;
    }

    internal double Real(double value)
    {
        if (reader is not null) return reader.ReadDouble();
        writer!.Write(value);
        return value;
    }

    internal string? Text(string? value)
    {
        if (reader is null)
        {
            var bytes = value is null ? null : Utf.GetBytes(value);
            Int(bytes?.Length ?? -1);
            if (bytes is not null) writer!.Write(bytes);
            return value;
        }
        int size = Int();
        if (size == -1) return null;
        if (size < 0 || size > Remaining) throw new InvalidDataException();
        var raw = reader.ReadBytes(size);
        if (raw.Length != size) throw new EndOfStreamException();
        return Utf.GetString(raw);
    }

    internal T[] Rows<T>(T[]? rows, Func<ArchiveWire, T, T> transfer)
    {
        if (reader is null)
        {
            Int(rows!.Length);
            foreach (var row in rows) transfer(this, row);
            return rows;
        }
        int count = Int();
        if (count < 0 || count > (Remaining >> 2)) throw new InvalidDataException();
        var result = new T[count];
        for (int i = 0; i < count; ++i) result[i] = transfer(this, default!);
        return result;
    }

    public void Dispose()
    {
        reader?.Dispose();
        writer?.Dispose();
    }
}

public sealed class ResourcePathIndex
{
    private const char Sep = (char)47;
    private static readonly Regex Placeholder = new(@"\{([0-9]+)(?::[^}]+)?\}", RegexOptions.CultureInvariant);
    private static readonly char[] Braces = { '{', '}' };
    private readonly Dictionary<string, List<int>> literals = new(StringComparer.Ordinal);
    private readonly Dictionary<(string? First, string? Second, int Separators),
        List<(int Id, Regex Pattern)>> prefixes = new();

    public ResourcePathIndex(IEnumerable<PathTemplate> templates)
    {
        foreach (var item in templates)
        {
            if (item.Value is null) continue;
            string value = item.Value;
            var captures = Placeholder.Matches(value);
            bool literal = captures.Count == 0 || Placeholder.Replace(value, "").IndexOfAny(Braces) >= 0
                || captures.Any(m => m.Value.IndexOf('{', 1) >= 0);
            if (item.Parts != (literal ? 0 : captures.Count)) throw new InvalidDataException();
            if (literal)
            {
                if (!literals.TryGetValue(value, out var ids))
                    literals.Add(value, ids = new());
                ids.Add(item.Id);
                continue;
            }

            string[] segments = value[..captures[0].Index].Split(Sep);
            string? first = segments.Length > 1 ? segments[0] : null;
            string? second = segments.Length > 2 ? segments[1] : null;
            int separators = value.Count(c => c == Sep);
            int end = 0;
            var pattern = new StringBuilder(@"\A");
            foreach (Match capture in captures)
            {
                pattern.Append(Regex.Escape(value[end..capture.Index])).Append($"([^{Sep}]+)");
                separators -= capture.Value.Count(c => c == Sep);
                end = capture.Index + capture.Length;
            }
            pattern.Append(Regex.Escape(value[end..])).Append(@"\z");
            var prefix = (first, second, separators);
            if (!prefixes.TryGetValue(prefix, out var entries))
                prefixes.Add(prefix, entries = new());
            entries.Add((item.Id, new Regex(pattern.ToString(), RegexOptions.CultureInvariant, TimeSpan.FromSeconds(1))));
        }
    }

    public IEnumerable<(int Id, string? First, string? Second)> Matches(string path)
    {
        if (literals.TryGetValue(path, out var ids))
            foreach (int id in ids) yield return (id, null, null);
        var segments = path.Split(Sep, 3);
        int count = path.Count(c => c == Sep);
        string second = segments.Length > 1 ? segments[1] : "";
        foreach (var prefix in new (string?, string?, int)[]
                 { (segments[0], second, count), (segments[0], null, count), (null, null, count) })
        {
            if (!prefixes.TryGetValue(prefix, out var entries)) continue;
            foreach (var (id, pattern) in entries)
            {
                Match match = pattern.Match(path);
                if (match.Success)
                    yield return (id, match.Groups[1].Value, match.Groups.Count > 2 ? match.Groups[2].Value : null);
            }
        }
    }
}
'''


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
