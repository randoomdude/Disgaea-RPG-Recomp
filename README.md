<img src="assets/icon.svg" width="64" height="64" alt="">

# Disgaea Mobile Gatcha Project

## Project progress

Snapshot as of December 29, 2026. This project tracks two separate efforts: a playable offline server + custom Windows client (**Phases 1–5 complete**) and a Windows DMM 4.6.4 reverse-engineering / recovery audit (see [RECOVERY.md](RECOVERY.md)).

### Playable offline server & Windows client (Phases 1–5 complete)

| Phase | Status | Highlights |
| --- | --- | --- |
| **Phase 1 — Offline Gacha & Server Core** | Complete | Stdlib-only loopback JSON-RPC server, `save.sqlite3` (schema v1), unlimited & authentic gacha engine, `/admin` dashboard |
| **Phase 2 — Battles, Story & Windows Client** | Complete | Battle start/end/skip loop, pre-rolled `m_enemy` drops, story progression, decks/gear/innocents, Edge `--app` desktop client + lazy `UnityFS` PNG asset bridge |
| **Phase 3 — Interactive Combat & CRIWARE Audio** | Complete | Turn-based simulator (`battle_sim.js`, `battle_effects.js`, `battle_ai.js`, `battle_ui.js`), 60/128 DB-used command types (99.88% of commands executable), `@UTF`/`AFS2`/`HCA` → Ogg Opus/WAV audio bridge & Web Audio engine (`audio.js`) |
| **Phase 3.5 — Combat Calibration & Tower Mechanics** | Complete | Empirical `p3.5` formulas (`jp_hatena_rational`, `jp_wiki_expr`, `legacy_p3_1`), `+500% / -80%` buff caps, `(SPD+50)/8` gauge, Lift / Tower Attack / Unlift, and live-observation calibration workbench (`battle_calibration.py`) |
| **Phase 4 — Character Progression & Town Facilities** | Complete | 4-tab Roster progression (`progression_ui.js`: Train/Rebirth, Awakening/NE Retrofit, Mana/Weapon Mastery, Skill Loadout/Leveling), 7-tab Town hub (`town_ui.js`: Presents, Rosen Queen Shop, Gear & Innocents Workshop, Hospital, Dark Assembly, Home Customization, Codex), and 3-tab Story Viewer (Stage Stories, Character Stories, Memories) |
| **Phase 5 — Endgame Modes & Battle Hub** | Complete | 4-mode Battle Hub (`endgame_ui.js`: Stages, Campaign & Dark Gates browser across 593 episodes / 20,876 stages with Gate Key unlocks, 140-floor Overlord's Tower, 100-floor Item World with Resident Innocents & Item General/King/God Boss Chests), unified session Resume & Quick Preview across `battle_type` 1/2/3 |

Verified checks: **453 / 453** Python tests (29 modules) and **152 / 152** JavaScript tests (6 suites) passing; `0` external `http(s)://` literals and `0` `innerHTML` in `client/`; `MasterData` startup ~`0.13s`.

## Screenshots

Captured in **SVG placeholder fallback mode** (`assets_available: false`) so no proprietary game artwork is included in this repository.

| Home | Interactive Battle (`p3.5`) |
| --- | --- |
| ![Home screen](docs/screenshots/home.png) | ![Interactive Battle Hub](docs/screenshots/battle.png) |

| Summon (1,381 Banners) | Roster & Party |
| --- | --- |
| ![Summon catalog](docs/screenshots/summon.png) | ![Roster & Party inspector](docs/screenshots/roster.png) |

| Overlord's Tower (140 Floors) | Item World (100 Floors) |
| --- | --- |
| ![Overlord's Tower](docs/screenshots/tower.png) | ![Item World](docs/screenshots/item_world.png) |

| Town — Dark Assembly | Story Viewer |
| --- | --- |
| ![Town Dark Assembly](docs/screenshots/town.png) | ![Story Viewer](docs/screenshots/story.png) |

### DMM 4.6.4 reverse-engineering & recovery audit

See [RECOVERY.md](RECOVERY.md) for methodology, weighted calculations, and exact denominators.

| Track | Estimate | Key verified counts |
| --- | ---: | --- |
| **Files & assets understood (A)** | **77.37%** | `57,040 / 57,040` UnityFS bundles & semantic manifest (`29,918` deterministically linked, `35,338` entity links), `33,959 / 33,959` `images/` bundles audited (`61,385` sprites, `34,339` textures, `0` parity mismatches, `0` game scripts), `14,430 / 14,430` AnimatorControllers indexed & traced (`428,882` events), `339,408` unified decoded components (`81,392 / 89,066` persistent events matched, `71,926` `GameTextSetter` flags audited verbatim), `3,422 / 5,585` API & `744 / 846` player-state DTO fields typed (`102 / 341` gameplay endpoints linked: `57` DTO + `44` connection + `1` controller-only, `46 / 753` delta occurrences / `20 / 163` distinct names mapped), `1,070 / 1,084` `SyncDefineData` fields typed (`0` fabricated runtime values), `527 / 581` unresolved master links matched to `m_towerenemy.id`, `78` game enum × DB column audits (`56` unique columns), `6,029 / 6,029` atlases / `104,433` sprites (`100%`), `2,865 / 2,865` `sounds/` bundles, `66` `StreamingAssets/Sound/` files, `19,472 / 19,472` unencrypted HCA waveforms (`ciph=0`), `op_h.usm`, `665 / 667` master-DB audio `(table, column, name)` references matched (`99.70%`), `264 / 264` master DataList payloads rebuilt & round-tripped in C# (`100%`), `65,365 / 82,515` named signatures (`79.22%`), `38,225 / 54,874` named fields (`69.66%`, `6,842` inferred indices, `0` excluded leaks), `4,398` auto-accessors, `2,525` stored defaults |
| **Native rebuild readiness (C2)** | **9.87%** | **`0 / 82,515 (0%)` original verified native method bodies** — offline battle, progression, and Item World mechanics are clean-room/empirical models grounded in master data and live observations, not recovered original binary code |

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
- [Decompilation progress and C# round-trip checks](RECOVERY.md)

## Launch the custom Windows client

Double-click **LaunchDisgaeaOffline.cmd** in Windows Explorer or run:

~~~powershell
.\.local\venv\Scripts\python.exe -m offline_server.launcher
~~~

The launcher starts (or safely reuses) the local server on `http://127.0.0.1:8765` and opens a standalone Microsoft Edge app window (`--app=http://127.0.0.1:8765/client`), falling back to your default browser if Edge is unavailable. It loads pure HTML/CSS/JS with zero external URLs, lazily decodes real DMM Windows `UnityFS` textures read-only from `%USERPROFILE%\AppData\LocalLow\disgaearpg\DisgaeaRPG\assetbundle` into `.local/asset_cache/` PNGs (with SVG fallbacks if missing), and transcodes unencrypted CRIWARE `HCA` audio (`ciph=0`) lazily via local `ffmpeg` into `.local/asset_cache/audio/` Ogg Opus/WAV files.

- **Home:** Netherworld backdrop, favorite character art, customizable Home BG/BGM from Town, inline rename, currency/rank cards, HUD Presents counter, quick links, recent pulls, home BGM
- **Summon:** searchable 1,381-banner catalog, artwork/pick-up filters, ticket item input, rate pills, animated card-flip reveal overlay, summon BGM
- **Roster & Party:** face icon grid, inspector (stats, lock, favorite, rename, sell, weapon/armor slots, starter gear), embedded 4-tab `ProgressionUI` (Train/Rebirth, Awakening/NE Retrofit, Mana/Weapon Mastery, Skill Loadout/Leveling), 10-deck builder
- **Town:** 7 sub-tabs (`TownUI`): Presents, Rosen Queen Shop, Gear & Innocents Workshop, Netherworld Hospital, Dark Assembly, Home Customize, and Codex
- **Story Viewer:** 3 tabs with pagination — Stage Stories (`101101` pinned), Character Stories, and Memories — VN stage with character portraits, `#NAME#` substitution, auto-play, clear/read tracking, per-line BGM/SE/voice playback
- **Battle Hub (Phases 3–5):** 4 modes (`Stages`, `Campaign & Gates`, `Overlord's Tower` 140 floors, `Item World` 100 floors); interactive `p3.5` turn-based combat with 0–1000 action gauge timeline, SP, master-driven skills/buffs/debuffs/ailments/evilities, Lift / Tower Attack / Unlift, Team Attack, Guard, enemy AI overrides & angry/scripted turns, Auto, 1×/2× speed, live 3-mission badges, reload recovery & crash-safe end retries, boss BGM crossfades, unified Resume across `battle_type` 1/2/3, Quick Preview fallback toggle
- **Settings / Admin:** unlimited/authentic presets, 100% ★4 override, pickup boost, pity, AP/battle UI modes, Master/BGM/SE/Voice volume & mute sliders, pitch-with-speed toggle, grants, unlock stories, reset save

## Run the offline server (Phases 1–5)

Double-click **StartOfflineServer.cmd** in Windows Explorer or run:

~~~powershell
.\.local\venv\Scripts\python.exe -m offline_server
~~~

The server uses only the Python standard library, opens [the master database](.local/database/disgaea.sqlite3) read-only, writes player state to `.local/offline_server/save.sqlite3`, and binds to loopback only:

- Dashboard: `http://127.0.0.1:8765/admin` (search all 1,381 banners & 20,876 stages, toggle unlimited/authentic rates & pity, summon, inspect roster/decks/equipment/history, grant currency/items/gear/memories, unlock stories, reset save)
- JSON-RPC API: `POST http://127.0.0.1:8765/api/v1` (147 routes: boot, home, gacha, roster & progression, town facilities, presents, decks, gear/innocents, story viewer, stage battles/skips, Overlord's Tower, Item World, Dark Gates)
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
| `offline_server/`, `StartOfflineServer.cmd` | Phases 1–5 stdlib-only local JSON-RPC server (147 routes), `save.sqlite3` store (schema v1), gacha, progression, town, battle & endgame engines (`endgame.py`, `progression.py`), `/admin` dashboard, PNG asset bridge, `/client/api/*` (incl. `battle/payload`, `campaigns`, `episode/<id>`, `gates`, town & progression views), Edge launcher, and CRIWARE audio pipeline (`cri_formats.py`, `audio.py`, `battle_payload.py`, `audio_probe.py`) |
| `client/`, `LaunchDisgaeaOffline.cmd` | Custom zero-dependency Windows desktop client (Edge `--app` window) with 7 screens, interactive `p3.5` turn-based battle engine (`battle_sim.js`, `battle_effects.js`, `battle_ai.js`, `battle_ui.js`), `progression_ui.js`, `town_ui.js`, `endgame_ui.js`, and Web Audio engine (`audio.js`) |
| `tests/js/` | Node test suites (`node --test "tests/js/*.test.mjs"`) for `battle_sim`, `battle_effects`/`battle_ai`, `audio_engine`, `progression_ui`, `town_ui`, and `endgame_ui` |
| `battle_calibration.py`, `test_battle_calibration.py` | Clean-room damage and Tower formula comparison workbench against live battle observations with strict provenance tracking |
| `asset_index.py`, `recover_*.py`, `battle_programs.py`, `battle_trace.py`, `ui_trace.py`, `base_trace.py`, `native_ranges.py`, `recovery_progress.py` | DMM 4.6.4 bundle/atlas/UI/battle-controller indexers, prefab decoding & UI/base controller tracing, exhaustive `images/` audit & 57,040-bundle manifest, typed API/DTO catalog (`recover_api_catalog.py`), `SyncDefineData`/enum/link semantics (`recover_semantics.py`), unified UI wiring & `GameTextSetter` audit (`recover_ui_wiring.py`), base player asset & CRIWARE audio/video audits, IL2CPP declaration/model/accessor/scene recovery, native binary range audit, and progress tracker |
| `test_phase5_endgame.py`, `test_phase5_campaigns.py` | Phase 5 Tower, Item World, Dark Gate unlock, Campaign/Episode/Gates API, and town level-up sync tests |
| `test_phase4_progression.py`, `test_phase4_town.py` | Phase 4 character progression, town RPCs, hospital/assembly/shop/codex, and rollback tests |
| `test_battle_payload.py` | Battle payload contract, gear summation, weapon stats, reference closure, and warning tests |
| `test_offline_audio.py` | CRIWARE `@UTF`/`AFS2`/`HCA` parser, `AudioBridge` HTTP/Range/cache/security, and real-asset decode tests |
| `test_offline_server_phase3.py` | Phase 3 config, payload API, audio HTTP/HEAD/Range, static allowlist, review-fix, and live Node Auto battle integration tests |
| `test_offline_client.py` | Asset bridge, `/client/api/*`, static security, launcher, and end-to-end client workflow tests |
| `test_offline_server.py` | Phase 1 unit, Monte Carlo, security, and live HTTP integration tests |
| `test_offline_server_phase2.py` | Phase 2 unit, battle/drop/skip/story/deck/equipment/innocent, review-fix, and live HTTP tests |
| `test_dmm.py`, `test_recovery.py`, `test_declarations_pass7.py`, `test_gameplay_recovery.py`, `test_native_ranges.py`, `test_media_recovery.py`, `test_base_assets.py`, `test_base_trace.py`, `test_audio_video.py`, `test_images_manifest.py`, `test_prefab_recovery.py`, `test_ui_trace.py`, `test_api_catalog.py`, `test_semantics.py`, `test_ui_wiring.py` | Unit tests for DMM comparison, declaration/scene/model/prefab recovery, UI & base controller tracing, `images/` audit & manifest, API/DTO catalog, `SyncDefineData`/enum/link semantics, unified UI wiring, base player assets, CRIWARE audio/video audits, accessors/defaults, native range parsing, and media/UI indexing |
| `inventory.py` | Local bundle sizes and a cross-reference to two public projects |
| `unity_report.py` | Scene list, manifest validation and bundle dependencies |
| `compare_fields.py`, `coverage_refs.py` | Pinned reference schemas and translator IDs |
| `track.py` | Incremental master table inspection, download history and local Markdown report |
| `check_links.py` | Counts of resolved and unresolved table references |
| `translation_audit.py` | Record IDs and reasons for translation review |

Only live capture and the original inspection tools need a game installation. The XAPK,
reference caches, archives and generated reports stay outside Git. The tracker runs once by default.

## License

This project's original code, client, server, tools, tests, and documentation are released under the [MIT License](LICENSE). Proprietary game data, binaries, audio, and artwork from *Disgaea RPG* are **not** included and remain the property of their respective copyright holders.

Created in [T3 Code](https://t3.codes).
