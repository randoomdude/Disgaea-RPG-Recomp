# Progress & Recompilation Audit — Disgaea RPG JP 4.6.4 (Windows DMM)

December 30, 2026 · Recovery Pass 12 (`5768448`) · Phases 1–5 Offline Server & Client · [Project overview](README.md) · [Evidence and reproduction](RECOVERY.md)

Every raw count below is verified against `.local/dmm/recovery/progress.json`, `offline_server/` (`33` files, `9,075` lines), `client/` (`11` files, `7,786` lines), `tests/js/` (`6` files, `152 / 152` tests), and the `41`-module Python test suite (`691 / 691` tests passing). Low–high bounds reflect scoring judgment sensitivity over fixed weights, not statistical confidence intervals.

## 1. Direct Headline Percentages

| Track | Phase 1 Baseline | Pass 11 | Pass 12 | Sensitivity range | What the result measures |
| --- | ---: | ---: | ---: | ---: | --- |
| A — Files and assets understood | 58.47% | 79.50% | **80.10%** | 76.60% – 82.87% | Weighted understanding of data, media, declarations and behavior |
| B — Independent offline server | 44.66% | *(Ph1 only)* | **83.60%** | 75.78% – 89.20% | Phases 1–5 local backend vs single-player scope (**+38.94 pp** vs Phase 1) |
| C1 — Custom Windows client | 21.17% | *(Ph1 only)* | **77.30%** | 68.95% – 84.10% | Phases 1–5 desktop client, server and media bridges (**+56.13 pp** vs Phase 1) |
| C2 — Native rebuild readiness | 9.23% | 23.90% | **26.83%** | 23.99% – 29.13% | Weighted prerequisites for rebuilding the original client |
| Verified original method bodies | 0% | 0% | **0%** | 0% – 1% | 0 verified against 82,515 Assembly-CSharp method declarations |

**Pass 12 added 0.60 percentage points to A and 2.93 percentage points to C2.** The research upgraded `AudioVideoRuntime.dll` v3 with a clean-room pure C# `HcaDecoder.cs` full IMDCT PCM decoder (`2,641,339` frames, **`4,187,415,374`** interleaved samples across all `19,472` waveforms + `6,345` `op_h.usm` audio frames, `19,463` non-silent waveforms + `1` non-silent movie track, `0` decode errors, `0` non-finite samples, zero extracted media or `ffmpeg` calls), and built three new pure `.NET 6` runtimes: `UiSceneRuntime.dll` (`143` containers = `70` scenes + `73` base binary files, `121,027` GameObjects, `119,677` solved `RectTransform` layouts, `27,870` evaluated scene/base event edges / `25,315` bound local / `1,367` reachable + `59,444` prefab-validated counted edges = `87,314` stored, `52,695,141`-byte round-trip), `AssetCatalogRuntime.dll` (`57,040` bundles, `311,125`-edge DAG with `0` cycles, C# `ResourcePathIndex`, `165,828` sprites, `40,382` textures, `4` fonts / `13,221` glyphs, `33` shaders / `495` properties, `21,889,767`-byte round-trip), and `MasterRuntime.dll` (`267` master tables, `227` FK checks over `1,587,385` rows, `78` enum checks, `50` save tables / `202` delta channels, `2,525` defaults, `30,812,025`-byte round-trip). Rescoring the completed Phases 1–5 offline project on the original Phase 1 rubric places **Track B at 83.60%** and **Track C1 at 77.30%**. **Original verified native method bodies remain 0 / 82,515 (0%).** The tracks overlap, so averaging them would double-count work.

### Phase, pass and track

- A **phase** groups playable features for the independent offline project. Phases 1–5 delivered the local server core, battle/story loop, interactive `p3.5` combat & CRIWARE audio, character progression & town hub, and endgame modes (140-floor Overlord's Tower, 100-floor Item World, Dark Gates).
- A **pass** records one round of recovery research. Pass 11 covered `AnimatorRuntime.dll`, `AudioVideoRuntime.dll` v2, `BaseGraph.dll`, and `Protocol.dll` v2. Pass 12 upgraded `AudioVideoRuntime.dll` v3 (`HcaDecoder.cs` PCM decode) and added `UiSceneRuntime.dll`, `AssetCatalogRuntime.dll`, and `MasterRuntime.dll` (all four `UnityPy`-free).
- A **track** measures one goal across rounds. Understanding (**80.10%**), the standalone offline server (**83.60%**), and the custom Windows client (**77.30%**) are far ahead of true native client recompilation (**26.83%**), because **Track C2** allocates 60 of 100 points to original native method bodies that remain at **0 / 82,515 (0%)**.

## 2. Exact Arithmetic Tables

Scoring convention: each track sums to `100` weight points. Within a category, sub-weights sum to `1.00`, each sub-item is scored `0–100`, and contribution points equal `weight × sub-weight × score ÷ 100`.

### 2.1 Track A — Files & Assets Understood = **80.10%** (range 76.60% – 82.87%)

| Recovery pass | Published score | Change in displayed points | Evidence snapshot |
| --- | ---: | ---: | --- |
| 5 | 71.81% | — | `7c57f24` |
| 6 | 73.55% | +1.74 | `aed4a74` |
| 7 | 74.67% | +1.12 | `0b5a790` |
| 8 | 77.37% | +2.70 | `282c454` |
| 9 | 78.54% | +1.17 | `cb7ead0` |
| 10 | 79.07% | +0.53 | `323e4de` |
| 11 | 79.50% | +0.43 | `2294882` |
| 12 | **80.10%** | **+0.60** | `5768448` |

Only the following five changes count toward Pass 12.

| Item | Weight | Pass 11 fraction | Pass 12 fraction | Added points |
| --- | ---: | ---: | ---: | ---: |
| A1.1c — `AssetCatalogRuntime.dll` (57,040 bundles, 311,125-edge DAG, ResourcePaths) | 2.00 | .97 | .99 | 0.040000 |
| A2.2c — `MasterRuntime.dll` (267 tables, 227 FKs, 78 enums, 50 save tables, 2,525 defaults) | 6.00 | .78 | .82 | 0.240000 |
| A4.4c — `AssetCatalogRuntime.dll` (165,828 sprites, 40,382 textures, 4 fonts, 33 shaders) | 2.30 | .85 | .93 | 0.184000 |
| A4.4f — `AudioVideoRuntime.dll` v3 (`HcaDecoder.cs` PCM decode: 4,187,415,374 samples) | 2.30 | .99 | 1.00 | 0.023000 |
| A5.5e — `UiSceneRuntime.dll` (143 containers, 119,677 RectTransforms, 27,870 evaluated / 87,314 stored edges) | 3.70 | .45 | .48 | 0.111000 |
| **Total** | | | | **0.598000** |

Use `s = 152110 / 152676` for scene MonoBehaviour decoding coverage, `f₀ = 30185 / 54874` for the original field baseline, and `f₉ = 41431 / 54874` for named declarations (unchanged in Passes 10–12).

| Category | Weight | Pass 12 calculation | Points | Low–High |
| --- | ---: | --- | ---: | ---: |
| A1 Catalog and dependencies | 10 | 5 + 3 + 2 × .99 | 9.980000 | 9.890–10.000 |
| A2 Master and text tables | 20 | 6 + 6 + 6 × .82 + 2 × 0 | 16.920000 | 16.500–17.380 |
| A3 Scenes and components | 10 | 2 + 2.5 × 1.00 + 5.5 × .90 × s | 9.431649 | 8.960–9.670 |
| A4 Media and containers | 23 | 3.45 + 4.60 × .95 + 2.30 × .93 + 5.75 × .96 + 4.60 × .95 + 2.30 × 1.00 | 22.149000 | 21.240–22.632 |
| A5 Declarations, API, state and logic | 37 | 6.66 × (.70 + .20 × f₉) + 3.33 + 6.29 × .93 + 4.995 + 3.70 × .48 + 11.10 × 0 | 21.618387 | 20.006–23.188 |
| **Total** | **100** | **Round once after summing** | **80.099037** | **76.596–82.870** |

#### Track A sub-item breakdown

| ID | Sub-item | Sub-wt | Verified Pass 12 evidence | Score (low–high) | Points (low–high) |
| --- | --- | ---: | --- | ---: | ---: |
| 1a | Bundle inventory & UnityFS header scan | 0.50 | **57,040 / 57,040** UnityFS v8 bundles parsed with content digests | 100 (100–100) | 5.000000 (5.000–5.000) |
| 1b | Dependency DAG parity & validation | 0.30 | **311,125** edges across `40,700` active nodes; Kahn DAG `0` cycles in `AssetCatalogRuntime.dll` | 100 (99–100) | 3.000000 (2.970–3.000) |
| 1c | Semantic manifest & `ResourcePath` index | 0.20 | **35,772 / 57,040** attributed (`29,918` manifest + `5,854` new); C# `ResourcePathIndex` (`20,784 + 96 = 20,880`) | 99 (96–100) | 1.980000 (1.920–2.000) |
| 2a | Master bundle → C# model crosswalk | 0.30 | **264 / 264** DataLists rebuilt and round-tripped in `Recovery.dll` (`261` populated + `3` empty) | 100 (100–100) | 6.000000 (6.000–6.000) |
| 2b | Row extraction & platform parity | 0.30 | **1,444,743** master rows (`267` `m_*` tables) + `13` gametext rows; identical Android ↔ DMM | 100 (100–100) | 6.000000 (6.000–6.000) |
| 2c | Column, FK & enum semantics | 0.30 | `MasterRuntime.dll`: **227** FKs (`1,587,385` rows; `527` `m_towerenemy`, `54` orphans), **78** enum checks, **50** save tables / **202** deltas | 82 (75–88) | 4.920000 (4.500–5.280) |
| 2d | Encoded `gametext` payload decode | 0.10 | **0 / 13** entries decoded (preserved verbatim without decryption) | 0 (0–5) | 0.000000 (0.000–0.100) |
| 3a | Scene inventory & parity | 0.20 | **70 / 70** scenes, `455,288` objects verified in `SceneGraph.dll` (`46,879,184` B) | 100 (100–100) | 2.000000 (2.000–2.000) |
| 3b | Type-level graph & base player rebuild | 0.25 | `BaseGraph.dll`: **75** allowlisted base files (`73` binary, `90,477` objects, `18,278` GOs, `8,764,500` B) | 100 (98–100) | 2.500000 (2.450–2.500) |
| 3c | Per-instance serialized component wiring | 0.55 | **152,110 / 152,676** scene components decoded (`99.63%`); **81,392 / 89,066** unified UnityEvent calls matched | 89.67 (82–94) | 4.931649 (4.510–5.170) |
| 4a | UnityFS container & header scan | 0.15 | **57,040 / 57,040** containers verified; pure C# `UnityFsReader.cs` reads `2,865` `sounds/` bundles | 100 (100–100) | 3.450000 (3.450–3.450) |
| 4b | Texture2D / Sprite codec & formats | 0.20 | **33,959 / 33,959** `images/` bundles audited; `165,828` sprites & `40,382` textures (`0` invalid dims) | 95 (91–98) | 4.370000 (4.186–4.508) |
| 4c | Fonts & shaders metadata runtime | 0.10 | `AssetCatalogRuntime.dll`: **4** fonts / **13,221** glyphs, **33** shaders / **495** properties (`0` mismatches) | 93 (88–97) | 2.139000 (2.024–2.231) |
| 4d | Prefab & Animator wiring/runtime | 0.25 | `PrefabGraph.dll` (`13,893` prefabs, `12,014,002` objects) + `AnimatorRuntime.dll` (`14,430` controllers, `402,341` dispatched) | 96 (91–98) | 5.520000 (5.232–5.635) |
| 4e | CRIWARE audio/video & HCA PCM decode | 0.20 | `AudioVideoRuntime.dll` v3: **19,472** waveforms + **6,345** USM frames decoded (**4,187,415,374** samples, `0` errors) + `4,059` VP9 headers | 95 (90–98) | 4.370000 (4.140–4.508) |
| 4f | Bulk per-asset metadata & PCM index | 0.10 | Full catalog, `images/`, `sounds/`, PCM digest, and `AssetCatalogRuntime.dll` round-trip verified | 100 (96–100) | 2.300000 (2.208–2.300) |
| 5a | Type/field/property/method declarations | 0.18 | **41,431 / 54,874** named fields (`75.50%`), **65,392 / 82,515** signatures (`79.25%`); `10,807` inferred indices | 85.10 (80–90) | 5.667687 (5.328–5.994) |
| 5b | Enum decoding & DB cross-check | 0.10 | **622 / 622** enums decoded (`621` populated); `78` strict DB column matches verified | 90 (85–95) | 3.330000 (3.145–3.515) |
| 5c | API catalog, DTOs & `Protocol.dll` v2 | 0.17 | **166 / 341** gameplay routes linked; `1,425` classes (`103` companion + `8` enums), `7,736` props (`6,350` typed) | 93 (86–96) | 5.849700 (5.409–6.038) |
| 5d | Player-state / save schema & delta contract | 0.15 | **50 / 50** `t_*` save tables, `98 / 101` player-state types (`764 / 846` typed), `202` delta channels verified | 90 (85–95) | 4.995000 (4.718–5.272) |
| 5e | UI layout/event runtime & runtime constants | 0.10 | `1,083 / 1,084` `SyncDefineData` typed (`0` live values); `UiSceneRuntime.dll` (`119,677` layouts, `27,870` evaluated / `87,314` stored edges) | 48 (38–58) | 1.776000 (1.406–2.146) |
| 5f | Native method bodies / executable logic | 0.30 | **0 / 82,515** Assembly-CSharp native method bodies (`GameAssembly.dll` / `libil2cpp.so` have no symbols/body recovery) | 0 (0–2) | 0.000000 (0.000–0.222) |

Run `python check_progress.py` to verify Track A and Track C2 headlines and exact arithmetic tables without any game files.

The historical series carries forward the Pass 11 value `79.503720`. Adding the Pass 12 changes (`0.598000`) gives `80.101720`. The `0.002683`-point difference from the category sum (`80.099037`) comes from the original Pass 5 rounding. Both methods give **80.10%** today, and both agree with the displayed **+0.60** gain (`80.10 − 79.50`).

### 2.2 Track B — Independent Local Backend / Offline Server = **83.60%** (range 75.78% – 89.20%)

Rescored for Phases 1–5 on disk using the **exact Phase 1 rubric weights** (`12, 10, 14, 12, 10, 5, 13, 14, 5, 5`). **+38.94 percentage points** vs Phase 1 (`44.66%`). Live inventory: `33` Python files (`9,075` lines), **`147` registered RPC routes** (`72` specialized handlers + `35` generic `player/*` pulls + `40` explicit stubs), `57` SQLite tables (`50` `t_*` + `7` bookkeeping), `13` `/admin/*` endpoints, and `183` server/client/offline Python tests (`174` excluding `test_offline.py`).

| Cat | Area | Weight | Phase 1 score | Pass 12 score (low–high) | Pass 12 pts (low–high) |
| --- | --- | ---: | ---: | ---: | ---: |
| B1 | Dual-SQLite persistence & save schema | 12% | 85.25 | 92.15 (87.10–95.50) | 11.058 (10.452–11.460) |
| B2 | Boot / constants / sync / profile / home | 10% | 63.50 | 75.65 (66.35–83.20) | 7.565 (6.635–8.320) |
| B3 | Unlimited configurable gacha engine | 14% | 81.90 | 89.00 (81.90–93.90) | 12.460 (11.466–13.146) |
| B4 | Roster, presents, items, currency, basic growth | 12% | 82.70 | 92.60 (86.20–96.30) | 11.112 (10.344–11.556) |
| B5 | Party/deck, equipment/innocents & growth mutations | 10% | 3.50 | 87.30 (79.25–92.60) | 8.730 (7.925–9.260) |
| B6 | Story viewer & flags | 5% | 5.00 | 88.00 (80.00–94.00) | 4.400 (4.000–4.700) |
| B7 | Battle loop: start, drops, end, skip | 13% | 4.10 | 87.50 (79.05–92.55) | 11.375 (10.277–12.031) |
| B8 | Endgame & Phase 3+ modes (tower, item world, gates, town, events) | 14% | 3.00 | 55.00 (44.00–65.00) | 7.700 (6.160–9.100) |
| B9 | Protocol, transport, config, ops/tests | 5% | 77.75 | 94.00 (88.45–97.45) | 4.700 (4.423–4.873) |
| B10 | Stub & exclusion handling (ads/IAP/auth/social/debug) | 5% | 25.00 | 90.00 (82.00–95.00) | 4.500 (4.100–4.750) |
| | **Total** | **100%** | **44.66%** | **83.60% (75.78–89.20)** | **83.600 (75.782–89.196)** |

#### Track B sub-item breakdown

| ID | Sub-item | Sub-wt | Verified Pass 12 evidence | Score (low–high) | Points (low–high) |
| --- | --- | ---: | --- | ---: | ---: |
| 1a | Schema DDL (`50` `t_*` + `7` bookkeeping) | 0.35 | **57 / 57** tables in `offline_server/schema.sql`, verified against `MasterRuntime.dll` (`0` missing) | 100 (100–100) | 4.200 (4.200–4.200) |
| 1b | Save layer: tx, repos, IDs, Delta, cursors, seeding | 0.45 | `save.py` (`734` lines): atomic tx, rollback, Delta tracking, cursors, seeding, balances, pity | 95 (90–98) | 5.130 (4.860–5.292) |
| 1c | Delta contract verified against client | 0.20 | Verified end-to-end against custom client & `Protocol.dll` v2 (`202` channels); official live client unverified | 72 (58–82) | 1.728 (1.392–1.968) |
| 2a | Boot, version, tutorial, profile, settings, home | 0.35 | `boot.py` (`9` routes) + `home.py` (`7` specialized routes, incl. rename/comment/customize/setting) | 95 (90–98) | 3.325 (3.150–3.430) |
| 2b | `app/constants` (`1,084` `SyncDefineData` keys) | 0.30 | **1,084 / 1,084** keys served (`192` non-zero/configured defaults); `0 / 1,084` live-server values verified | 45 (32–58) | 1.350 (0.960–1.740) |
| 2c | `player/sync` & `master/download` shapes | 0.15 | Implemented and exercised in custom client; official server response shapes remain inferred | 70 (55–82) | 1.050 (0.825–1.230) |
| 2d | `player/<table>` pulls: paging/diff | 0.20 | **35** generic `PULL_HANDLERS` registered (never overriding specialized handlers) | 92 (85–96) | 1.840 (1.700–1.920) |
| 3a | `available`/`sums`/`select_item`/`do`/`keep` endpoints | 0.30 | `gacha.py` (`8` routes: `available`, `do`, `select_item`, `sums`, `gacha_keep/*`, `stone_sum`) | 95 (90–98) | 3.990 (3.780–4.116) |
| 3b | Rate / lot / group-item RNG + fixed slots + selection | 0.30 | `gacha_engine.py` (`363` lines) covers all **1,381** banners, lots, fixed slots & selections | 95 (90–98) | 3.990 (3.780–4.116) |
| 3c | Count/specific bonuses & bonus presents | 0.20 | Bonus group/present grants implemented; step-up & loop edge parity still inferred | 78 (66–86) | 2.184 (1.848–2.408) |
| 3d | Unlimited/authentic modes, pity, seeded RNG | 0.10 | Both modes + pity + Monte Carlo tests passing in `test_offline_server.py` (`20` tests) | 96 (92–99) | 1.344 (1.288–1.386) |
| 3e | Bingo & keep-gacha edge state | 0.10 | Keep-gacha lottery/confirm/resume implemented; bingo state machine remains open | 68 (55–80) | 0.952 (0.770–1.120) |
| 4a | Roster pulls & `t_character` creation | 0.30 | `roster.py` (`9` routes) + `grant_character` covering `m_character` and commands | 92 (86–96) | 3.312 (3.096–3.456) |
| 4b | `sells`, detail, `status_up`, rebirth | 0.25 | All shipped and tested in `test_offline_server.py` & `test_phase4_progression.py` (`16` tests) | 94 (88–97) | 2.820 (2.640–2.910) |
| 4c | `present/index` & `present/receive` | 0.20 | `present.py` (`2` routes) with type-safe gift claiming and unsupported-gift guards | 92 (85–96) | 2.208 (2.040–2.304) |
| 4d | Items / stones / HL / tickets | 0.15 | Balances, grants, ticket spending, HL, and paid/free stone pools implemented | 94 (88–97) | 1.692 (1.584–1.746) |
| 4e | Collections & command learning | 0.10 | Character collection & command learning wired through roster/progression handlers | 90 (82–95) | 1.080 (0.984–1.140) |
| 5a | Deck & equipment-deck handlers | 0.35 | `deck.py` (`2` routes) + `equipment.py` (`7` routes incl. deck & weapon equipment decks) | 92 (85–96) | 3.220 (2.975–3.360) |
| 5b | Rebirth / awakening / mana / retrofit / alchemy | 0.45 | `progression.py` (`129` lines) + `roster.py` ship Train/Rebirth, Awakening/NE Retrofit, Mana/Weapon Mastery, Skill Loadout; alchemy open | 86 (78–92) | 3.870 (3.510–4.140) |
| 5c | Innocent & equipment upgrade RNG | 0.20 | `innocent/remove`, `replace`, `sell`, `equipment/level_up`, workshop locks & warehouse shipped | 82 (72–88) | 1.640 (1.440–1.760) |
| 6a | `memory/index`, `read_story`, char/stage stories | 1.00 | `story.py` (`4` routes) + `client_api.py` story/memory pagination & `#NAME#` substitution | 88 (80–94) | 4.400 (4.000–4.700) |
| 7a | `stage/info` + `battle/start` waves, AP, session | 0.35 | `battle.py` (`8` routes) + `battle_engine.py` (`488` lines) + `battle_payload.py` (`877` lines) | 92 (85–96) | 4.186 (3.868–4.368) |
| 7b | `battle/end` rewards, EXP/HL, drops, missions | 0.40 | Pre-rolled `m_enemy` drops, EXP/HL, mission stars, crash-safe retries; official drop rates inferred | 82 (72–88) | 4.264 (3.744–4.576) |
| 7c | `battle/skip*`, reset, status | 0.25 | `skip`, `skip_parties`, `skip_stages`, `reset`, `status` implemented & tested | 90 (82–95) | 2.925 (2.665–3.087) |
| 8a | Phase 3+ handlers (town, tower, IW, gates, events) | 1.00 | **Shipped:** `town.py` (`11` routes: Hospital, Shop, Dark Assembly, Gear, Item Use) + `endgame.py` (`5` routes: 140F Tower, 100F Item World, Dark Gates) + campaigns API (`19` town + `16` Ph5 tests). **Open:** seasonal events, missions/trophies, login bonuses, gacha bingo, alchemy | 55 (44–65) | 7.700 (6.160–9.100) |
| 9a | JSON-RPC envelope, loopback HTTP, error mapping | 0.45 | `server.py` (`214` lines) + `rpc.py` (`69` lines), loopback-only, strict param validation | 92 (85–96) | 2.070 (1.913–2.160) |
| 9b | `server_config.json` modes & automated tests | 0.35 | `config.py` (`171` lines) + **183** server/client/offline tests across 11 modules passing | 96 (92–99) | 1.680 (1.610–1.732) |
| 9c | Local `/admin` dashboard | 0.20 | `admin.py` (`304` lines, `13` endpoints: banners, config, decks, grant, history, reset, roster, stages, summon, unlock_stories) | 95 (90–98) | 0.950 (0.900–0.980) |
| 10a | Stub registry & exclusions | 1.00 | **40** explicit stubs in `stubs.py` (ads, IAP, auth/inherit, friends/arena/raid/ranking, webcast, questionnaire, serial_code); zero silent fakes | 90 (82–95) | 4.500 (4.100–4.750) |

Endpoint-count sanity check: of **341** non-excluded gameplay literals in `api_catalog.sqlite3`, **125 / 341** are registered (`92` specialized + generic pulls, `33` explicit stubs), plus **22** offline-client / excluded / convenience routes (`147` total registered RPC routes). The gap above `36.7%` literal coverage reflects the large unimplemented tail of seasonal events, missions/trophies, social/arena/raid/multiplayer routes, and unlinked endpoints, while Phase 1–5 deliver the core single-player loop.

### 2.3 Track C1 — Custom Windows Client = **77.30%** (range 68.95% – 84.10%)

Rescored on the **exact Phase 1 rubric weights** (`10, 25, 30, 25, 10`). **+56.13 percentage points** vs Phase 1 (`21.17%`).

| ID | Sub-item | Weight | Phase 1 score | Pass 12 score (low–high) | Pass 12 pts (low–high) |
| --- | --- | ---: | ---: | ---: | ---: |
| C1.1 | Research, decomposition & blueprints | 10% | 95.00 | 98.00 (95.00–99.00) | 9.800 (9.500–9.900) |
| C1.2 | Local Python backend (Track B, Phases 1–5) | 25% | 44.66 | 83.60 (75.78–89.20) | 20.900 (18.945–22.299) |
| C1.3 | Custom Windows client implementation | 30% | 0.00 | 78.00 (70.00–85.00) | 23.400 (21.000–25.500) |
| C1.4 | Runtime asset & audio pipeline | 25% | 2.00 | 68.00 (58.00–76.00) | 17.000 (14.500–19.000) |
| C1.5 | End-to-end integration & playable verification | 10% | 0.00 | 62.00 (50.00–74.00) | 6.200 (5.000–7.400) |
| | **Total** | **100%** | **21.17%** | **77.30% (68.95–84.10)** | **77.300 (68.945–84.099)** |

**C1 decomposition (comparing Phase 1 vs Pass 12):**

| Slice | Weight | Phase 1 pts | Pass 12 pts | Notes |
| --- | ---: | ---: | ---: | --- |
| Research/design only (`C1.1`) | 10% | 9.50 | **9.80** | Passes 1–12 + schemas + 11 compiled `.NET 6` verification assemblies |
| Backend (`C1.2`, Track B) | 25% | 11.17 | **20.90** | Phases 1–5 server (`147` RPC routes, `57` tables) |
| Build slice (`C1.3 + C1.4 + C1.5`) | 65% | 0.50 | **46.60** | **71.7%** of build slice (up from 0.8% in Phase 1) |
| **Total** | **100%** | **21.17** | **77.30** | Excluding design credit: **67.50 / 90 (75.0%)** |

Architectural honesty note: the shipped client (`client/`: `11` files, `7,786` lines, Edge `--app` shell, `0` external `http(s)://`, `0` `innerHTML`) is a zero-dependency web/desktop client with **7 screens** (Home, Summon, Roster/Progression, Town, Story, Battle Hub, Settings/Admin), **interactive `p3.5` combat** (`60 / 128` DB-used command types = `99.88%` executable), lazy read-only `UnityFS` → PNG texture bridge (`assets.py`), and lazy CRIWARE `@UTF`/`AFS2`/`HCA` → Ogg Opus/WAV audio bridge (`audio.py`, `cri_formats.py`, `audio.js`). It is **not** a native Unity scene/shader/Animator renderer, lacks USM opening-movie playback and seasonal-event/mission/alchemy UIs, and still needs a full recorded human playthrough (`C1.5 = 62`).

### 2.4 Track C2 — Native Recompilation = **26.83%** (range 23.99% – 29.13%)

| Prerequisite | Weight | Pass 11 fraction | Pass 12 fraction | Points | Low–High |
| --- | ---: | ---: | ---: | ---: | ---: |
| Metadata declarations | 5 | .90 + .05 × f₀ | .90 + .05 × f₀ | 4.637520 | 4.350–4.800 |
| Original native bodies | 60 | 0 | 0 | 0 | 0.000–0.600 |
| Master data round trip | 5 | .95 | 1.00 | 5.000000 | 4.750–5.000 |
| Unity scene and object rebuild | 12 | .60 | .74 | 8.880000 | 7.800–9.480 |
| Native audio and video runtime | 5 | .55 | .75 | 3.750000 | 3.250–4.000 |
| Protocol research | 8 | .57 | .57 | 4.560000 | 3.840–5.200 |
| Verified playable parity | 5 | 0 | 0 | 0 | 0.000–0.050 |
| **Total** | **100** | | | **26.827520** | **23.990–29.130** |

Track C2 rose from **23.90%** (`23.897520`) to **26.83%** (`26.827520`, **+2.93 percentage points**):
- **Master data round trip (`.95 → 1.00`, +0.25 points):** Pure `.NET 6` `MasterRuntime.dll` (`30,812,025`-byte round-trip, `0` parity mismatches) verifies all `267` `m_*` tables (`261` populated, `1,444,743` rows; `264` bundle lists), all `227` relationships across `1,587,385` rows (`527` `m_towerenemy` resolutions, `54` honest orphans, `0` sentinels), `78` enum checks (`0` mismatches), `50` save tables / `202` delta channels (`0` missing), and `2,525` defaults (`595` numeric + `1,930` string).
- **Unity scene and object rebuild (`.60 → .74`, +1.68 points):** Pure `.NET 6` `UiSceneRuntime.dll` (`52,695,141`-byte round-trip) instantiates all `143` containers (`70` scenes + `73` binary base player files), solves all `119,677` `RectTransform` layouts (`115,875` positive-area, `0` non-finite), computes `activeInHierarchy` and `CanvasGroup` gating, and binds and evaluates reachability across all `27,870` scene/base event edges (`25,315` bound local, `1,367` reachable, `2,555` null, `0` missing/external) while validating container/sender membership against `prefab_graph` + `prefabs` and counting the remaining `59,444` prefab edges (`87,314` stored total). Alongside `AssetCatalogRuntime.dll` (`21,889,767`-byte round-trip, `57,040`-bundle / `311,125`-edge DAG, C# `ResourcePathIndex`, `165,828` sprites, `40,382` textures, `4` fonts / `13,221` glyphs, `33` shaders / `495` properties), `74%` of static/structural rebuild readiness is verified. Twenty-six percent remains uncredited because rendering/physics/shader execution, runtime instantiation and event reachability of all `13,893` prefabs (`59,444` prefab edges), curve evaluation, `459` missing-layout scene components, and playable Unity project export are not yet built.
- **Native audio and video runtime (`.55 → .75`, +1.00 points):** Upgraded `.NET 6` `AudioVideoRuntime.dll` v3 adds clean-room pure C# `HcaDecoder.cs` full IMDCT PCM decoding in memory across all `19,472` unencrypted waveform headers (`ciph == 0`) and all `6,345` `op_h.usm` HCA audio frames (`2,641,339` total frames, `4,187,415,374` interleaved samples, `19,463` non-silent waveforms + `1` non-silent movie track, `0` decode errors, `0` non-finite samples, deterministic DLL build, zero extracted audio files or `ffmpeg` invocations). Twenty-five percent remains uncredited because VP9 video decoding and live Unity `AudioSource`/mixer playback integration are not yet built in C#.
- **Metadata declarations** stay frozen at `f₀` (`30,185 / 54,874`), matching Passes 8–11. **Protocol research** stays at `.57` (`166 / 341` linked endpoints). **Original native bodies** remain strictly **0 / 82,515 (0%)**.

### 2.5 Sensitivity Summary

| Track | Base | Low | High | Main swing factors |
| --- | ---: | ---: | ---: | --- |
| A — Files & assets understood | 80.10% | 76.60% | 82.87% | A5 declarations/constants/bodies, A4 media depth, A2 semantics |
| B — Independent offline server | 83.60% | 75.78% | 89.20% | B8 Phase 3+ tail (events/missions/bingo), B2 `SyncDefineData` live values, B1c live-client delta parity |
| C1 — Custom Windows client | 77.30% | 68.95% | 84.10% | Track B composite, C1.4 web vs Unity renderer, C1.5 full playthrough |
| C2 — Native rebuild readiness | 26.83% | 23.99% | 29.13% | C2.2 native bodies (60 wt), C2.4 prefab/render rebuild, C2.5 VP9/playback |

Removing the Pass 12 master-semantics credit (`A2.2c`) reduces A by `0.24` points to `79.86%`. Removing all five Pass 12 Track A gains returns A to `79.50%`. Removing all three Pass 12 C2 gains returns C2 to `23.90%`. A ten-point increase in verified native body coverage would add `6.00` points to C2 under the current weighting.

## 3. Verified Raw Facts Used (All Four Tracks)

| Evidence | Observed result | Scope limit |
| --- | --- | --- |
| `AudioVideoRuntime.dll` v3 (`HcaDecoder.cs`) | 2,865 bundles, 19,472 waveforms + 6,345 USM frames, 2,641,339 frames / 4,187,415,374 PCM samples (`19,463` non-silent, `0` errors) | In-memory HCA PCM decode & VP9 header checks; no VP9 video decode or live playback |
| Pure C# `UiSceneRuntime.dll` | 143 containers (70 scenes + 73 base), 121,027 GOs, 119,677 solved layouts, 27,870 evaluated scene/base edges (`1,367` reachable) + 59,444 counted prefab edges (87,314 stored), 52,695,141-byte round-trip (`0` mismatches) | Static `1600×900` fallback layout; prefab edges source-validated/counted without instantiation |
| Pure C# `AssetCatalogRuntime.dll` | 57,040 bundles, 311,125-edge DAG (`0` cycles), 165,828 sprites, 40,382 textures, 4 fonts / 13,221 glyphs, 33 shaders / 495 props, 21,889,767-byte round-trip | Metadata/DAG/template runtime; 1,236 bundle paths & 96 matched rows redacted |
| Pure C# `MasterRuntime.dll` | 267 tables (`1,444,743` rows), 227 FKs (`1,587,385` rows, `527` `m_towerenemy`, `54` orphans), 78 enums, 50 save tables / 202 deltas, 2,525 defaults, 30,812,025-byte round-trip | Structural/relational verification; 199 strings redacted |
| Prior C# assemblies (`AnimatorRuntime`, `Protocol` v2, `SceneGraph`, `PrefabGraph`, `BaseGraph`, `Recovery`, `Gameplay`) | 14,430 controllers (`402,341` dispatched); 166 / 341 linked endpoints (`1,425` classes, `7,736` props); 70 scenes + 13,893 prefabs + 75 base files; 264 DataLists; 4,398 accessors | Static/structural rebuilds & single-pass Animator parity; 0 confirmed server runtime values |
| Declarations & `ResourcePath` crosswalk | 41,431 / 54,874 named fields (75.50%), 65,392 / 82,515 signatures (79.25%), 35,772 / 57,040 bundles attributed | 0 native method bodies; 21,268 bundles unattributed |
| Independent backend (`offline_server/`) | 33 Python files (`9,075` lines), **147** RPC routes (`72` specialized + `35` generic pulls + `40` stubs), 57 SQLite tables, 13 `/admin/*` endpoints | 125 / 341 non-excluded gameplay literals registered; seasonal events/missions/bingo/alchemy open |
| Custom Windows client (`client/`) | 11 files (`7,786` lines), 7 screens, `p3.5` combat (`60 / 128` DB-used command types = `99.88%`), `0` `http(s)://`, `0` `innerHTML` | HTML/CSS/JS Edge `--app` shell; not a Unity renderer; no USM video player |
| Calibration workbench (`battle_calibration.py`) | 7 observed live battles, 10 DB-confirmed rules, 12 JP wiki formulas, 6 inferred items | Clean-room comparison only; **0** native execution or native rebuild credit |
| Automated test suites | **691 / 691** Python tests (41 modules: `183` server/client/offline + `508` recovery/calibration) + **152 / 152** Node JS tests (6 files) = **843 / 843** passing | Automated flows; full recorded human playthrough still open |

See [measured coverage](RECOVERY.md#measured-coverage) and [reproduction commands](RECOVERY.md#reproduce). Local databases, compiled DLLs and game files stay outside Git.

## 4. Biggest Remaining Unknowns / Blockers (Ranked by Impact)

| Rank | Blocker | Evidence | Impact |
| ---: | --- | --- | --- |
| 1 | **Native method bodies** | **0 / 82,515** verified original Assembly-CSharp bodies | **60 C2 pts** + **11.1 A pts** at stake; blocks true recompilation and exact formula proofs |
| 2 | **Unity rendering, prefab instantiation & curves** | `13,893` prefabs (`59,444` prefab edges not instantiated), `459` missing-layout scene MBs, shaders, physics, animation curves | Blocks playable Unity project export (remaining 26% of C2 Unity rebuild) |
| 3 | **Live server constants & unlinked routes** | `0 / 1,084` verified `SyncDefineData` runtime values, `175` literal-only endpoints, obfuscated battle keys | Leaves gacha/reward/event constants inferred in Tracks A, B, and C2 |
| 4 | **VP9 video decode & live C# audio mixer** | `op_h.usm` VP9 headers validated (`4,059` frames), no C# VP9 decoder or Unity `AudioSource` playback | Remaining 25% of C2 audio/video runtime; USM intro unplayed in client |
| 5 | **Offline Phase 3+ tail & full playthrough** | Seasonal events, missions/trophies, login bonuses, gacha bingo, alchemy unbuilt; no full recorded playthrough | Caps B8 (`55%`) and C1.5 (`62%`); official server parity unmeasured |
| 6 | **Encoded `gametext` payloads** | **0 / 13** entries decoded (kept verbatim without decryption) | **2.0 A pts** at stake; minor UI text fidelity impact |

## 5. Bottom-Line Takeaway

- **Understanding (Track A): 80.10% (+0.60 pp)** — Pass 12 crosses 80% with full-corpus pure C# runtimes across audio PCM, UI scenes/layouts, asset catalog/DAG, and master-table semantics.
- **Independent offline server (Track B): 83.60% (+38.94 pp vs Phase 1)** — Phases 1–5 cover boot, gacha, roster, progression, town, story, battle loop, Tower, Item World, and Dark Gates across `147` RPC routes and `57` SQLite tables; seasonal events, missions/trophies, bingo, and alchemy remain open.
- **Custom Windows client (Track C1): 77.30% (+56.13 pp vs Phase 1)** — The build slice jumped from `0.8%` in Phase 1 to `71.7%` (`46.60 / 65`), delivering a tested zero-dependency desktop client with real `UnityFS` PNG and CRIWARE audio bridges.
- **Native rebuild readiness (Track C2): 26.83% (+2.93 pp)** — Strong compiled `.NET 6` foundations, but **original verified native method bodies remain 0 / 82,515 (0%)**, which keeps true client recompilation fundamentally blocked until original executable code and symbols exist.
