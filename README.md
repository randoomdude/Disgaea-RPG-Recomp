<img src="assets/icon.svg" width="64" height="64" alt="">

# Disgaea Mobile Gatcha Project

## Search the offline copy

Double-click **Search.cmd** in Windows Explorer or run `python offline.py browse` from the project folder.
Try `@scenes gacha`, `@resources atlas/chara` or `@m_character ラハール`. Enter a result number
to inspect the record. An empty line closes the search. Japanese names and dialogue are stored
as they appear in the installed release. English terms work well for resource paths and scenes.

The launcher opens [the database](.local/database/disgaea.sqlite3) read-only. LDPlayer, the game
and an internet connection can all be off. The generated links below work in a populated checkout.

- [Scene and resource catalog](.local/database/catalog.md) with the [full resource list](.local/database/resources.csv)
- [Relationship guide](.local/database/relationships.md) with examples and [unresolved references](.local/database/unresolved_links.csv)
- [Table inventory](.local/database/datasets.csv) and [column types](.local/database/fields.csv)
- [Offline workflow and verification](OFFLINE.md)

## Capture and analysis tools

See the [inspection notes](INSPECTION.md) for earlier live checks on LDPlayer 11.

| Tool | Output |
| --- | --- |
| `snapshot.py` | Versioned archive of master data, text bundles, build metadata and manifests |
| `database.py`, `reports.py` | Offline SQLite, resource indexes and relationship reports |
| `offline.py`, `Search.cmd` | Read-only record search and lookup |
| `verify_offline.py` | Full comparison of the database with the archive |
| `inventory.py` | Local bundle sizes and a cross-reference to two public projects |
| `unity_report.py` | Scene list, manifest validation and bundle dependencies |
| `compare_fields.py`, `coverage_refs.py` | Pinned reference schemas and translator IDs |
| `track.py` | Incremental master table inspection, download history and local Markdown report |
| `check_links.py` | Counts of resolved and unresolved table references |
| `translation_audit.py` | Record IDs and reasons for translation review |

Only live capture and the original inspection tools need a game installation. The XAPK,
reference caches, archives and generated reports stay outside Git. The tracker runs once by default.

Created in [T3 Code](https://t3.codes).
