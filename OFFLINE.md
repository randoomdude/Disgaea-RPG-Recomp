# Offline reference for Disgaea RPG JP

## What's stored

The local 4.6.4 [ZIP](.local/snapshots/4.6.4-b82b8055d62e.zip) contains all 267 downloaded
master bundles and both Japanese game-text bundles byte for byte. It also holds the Unity
manifest, compressed catalog, observed file sizes, scene names, base APK file inventory and
checksums. It contains no account files or app binaries. The ZIP is sufficient to rebuild the
database with the Python dependencies installed. Keep the original XAPK if you also need its files.

The [SQLite database](.local/database/disgaea.sqlite3) contains 1,444,743 master rows and 13
game-text records. It catalogs 70 scenes, 1,864 base APK files and 57,040 downloaded resource
paths with 311,125 direct dependency pairs. Images, audio and prefab payloads remain on the
device. The catalog records which bundles are present in the ZIP.

The ZIP and the database live under the ignored `.local` directory. They are on the same disk.
Versioned filenames help keep captures separate, but do not provide protection against disk failure.

## Find records

Run from the repository root. Search and report export use Python 3.11 with SQLite FTS5.
Search normalizes Unicode width and case while keeping original text in the result. It uses
trigrams for three or more characters and a literal substring scan for shorter queries.
The search index covers scalar text fields, scene names and paths. Use direct lookup for numeric IDs.

~~~powershell
python offline.py tables story
python offline.py --limit 5 search ラハール --table m_character
python offline.py get m_character 1
python offline.py scenes gacha
python offline.py links m_storytalk
python offline.py deps prefabs/effect/command/front/command3201123
python offline.py --limit 10 deps atlas/chara/battle/back/back2 --reverse
~~~

The [datasets file](.local/database/datasets.csv) maps each archive member to a SQL table.
Master names use `m_`, and the two game-text lists use `gt_`. Each source field has its own
column. Arrays and nested objects use JSON text. The synthetic `_row` preserves one-based order.
Three empty arrays and three bundles with no serialized array have distinct statuses and no rows.
Use [column metadata](.local/database/fields.csv) to distinguish JSON from ordinary text.

## Follow relationships

The [join guide](.local/database/relationships.md) covers 227 candidate references. Ten came
from earlier hand-written checks and 217 from matching scalar field and table names.
Of these, 211 resolve for every nonempty value, 13 contain unresolved references and three
have no nonempty values. A match by integer ID does not prove that the game uses that relationship.

For example, each of the three speaker slots in a dialogue row points by name to
`m_storycharacter`. The separate `m_character` table describes the roster. Nine dialogue rows
have no matching story title. Use a left join when those rows matter. The
[review list](.local/database/unresolved_links.csv) contains 581 unresolved field references.
Several references can belong to one source row. No source rows are discarded.

~~~sql
SELECT t.id, t.m_story_id, s.title, t.no, t.talk_text
FROM m_storytalk AS t
LEFT JOIN m_story AS s ON s.id = t.m_story_id
WHERE s.id IS NULL
ORDER BY t.id
~~~

Resource edges in [dependencies.csv](.local/database/dependencies.csv) are direct Unity
manifest links. Build settings supply the [scene order](.local/database/scenes.csv). Base APK
level parts are grouped by their index. These facts do not establish which resources a scene
loads at runtime, or what the server decides.

## Rebuild and verify without LDPlayer

The project already has a local environment. On a fresh machine, create it with
`python -m venv .local/venv` and install `UnityPy==1.25.4` into it. Copy your archive to
`.local/snapshots` before rebuilding. No network is needed after setup.

~~~powershell
$python = '.\.local\venv\Scripts\python.exe'
$snapshot = '.local\snapshots\4.6.4-b82b8055d62e.zip'
& $python snapshot.py --verify $snapshot
& $python database.py $snapshot
& $python verify_offline.py $snapshot
& $python reports.py
& $python -m unittest -q
~~~

Run each step after the previous succeeds. The builder creates a temporary database and
publishes it after integrity checks. Close programs holding the old database open before
replacing it. Use `database.py SNAPSHOT --out PATH.sqlite3` to keep a separate database.
Pass the same path via `--db` to the search, verification and report tools. Reports default
to the database directory. Use `reports.py --out FOLDER` to keep exports separate.

## Capture another installed release

This step alone needs the matching XAPK and a running LDPlayer instance with all catalog
files downloaded. Instance 0 is the default. Use `--ld` and `--index` to change it.

~~~powershell
.\.local\venv\Scripts\python.exe snapshot.py --xapk disgaea-rpg-jp-4-6-4.xapk
~~~

Capture compares the installed base APK to the local package and checks resource sizes.
It checks on-device table digests before and after copying, then compares the two manifest
indexes. Each ZIP includes SHA-256 checksums for its data files. These detect inconsistent
copies, not publisher authenticity. Existing archives are checked before reuse. Use
`--out FOLDER` to keep a different capture of the same release.
