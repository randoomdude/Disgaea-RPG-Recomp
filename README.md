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
- [Windows DMM reverse-engineering and offline architecture](DMM_REVERSE_ENGINEERING.md)

## Run the offline server (Phases 1 & 2)

Double-click **StartOfflineServer.cmd** in Windows Explorer or run:

~~~powershell
.\.local\venv\Scripts\python.exe -m offline_server
~~~

The server uses only the Python standard library, opens [the master database](.local/database/disgaea.sqlite3) read-only, writes player state to `.local/offline_server/save.sqlite3`, and binds to loopback only:

- Dashboard: `http://127.0.0.1:8765/admin` (search all 1,381 banners & 20,876 stages, toggle unlimited/authentic rates & pity, summon, inspect roster/decks/equipment/history, grant currency/items/gear/memories, unlock stories, reset save)
- JSON-RPC API: `POST http://127.0.0.1:8765/api/v1` (127 routes: boot, home, pulls, unlimited/configurable gacha, roster, presents, decks, weapons/equipment/innocents, story viewer, and battle start/end/skip loop with pre-rolled `m_enemy` drops)
- Health check: `GET http://127.0.0.1:8765/health`

## Capture and analysis tools

See the [inspection notes](INSPECTION.md) for earlier live checks on LDPlayer 11 and [DMM reverse-engineering notes](DMM_REVERSE_ENGINEERING.md) for the Windows DMM 4.6.4 metadata, API, asset, and offline server findings.

| Tool | Output |
| --- | --- |
| `snapshot.py` | Versioned archive of master data, text bundles, build metadata and manifests |
| `database.py`, `reports.py` | Offline SQLite, resource indexes and relationship reports |
| `offline.py`, `Search.cmd` | Read-only record search and lookup |
| `verify_offline.py` | Full comparison of the database with the archive |
| `compare_dmm.py` | Read-only Android snapshot vs Windows DMM catalog, dependency and row parity check |
| `unity_code.py` | Android vs DMM scenes, MonoScript signatures, component bindings and v31 metadata summary |
| `metadata_extract.py` | Full IL2CPP v31 type/enum/API/player-state SQLite & JSON extractor plus 267-bundle crosswalk |
| `offline_server/`, `StartOfflineServer.cmd` | Phases 1 & 2 stdlib-only local JSON-RPC server, `save.sqlite3` store, gacha & battle engines, and `/admin` dashboard |
| `test_offline_server.py` | Phase 1 unit, Monte Carlo, security, and live HTTP integration tests |
| `test_offline_server_phase2.py` | Phase 2 unit, battle/drop/skip/story/deck/equipment/innocent, review-fix, and live HTTP tests |
| `test_dmm.py` | Synthetic unit tests for `compare_dmm.py`, `unity_code.py` and `metadata_extract.py` |
| `inventory.py` | Local bundle sizes and a cross-reference to two public projects |
| `unity_report.py` | Scene list, manifest validation and bundle dependencies |
| `compare_fields.py`, `coverage_refs.py` | Pinned reference schemas and translator IDs |
| `track.py` | Incremental master table inspection, download history and local Markdown report |
| `check_links.py` | Counts of resolved and unresolved table references |
| `translation_audit.py` | Record IDs and reasons for translation review |

Only live capture and the original inspection tools need a game installation. The XAPK,
reference caches, archives and generated reports stay outside Git. The tracker runs once by default.

Created in [T3 Code](https://t3.codes).
