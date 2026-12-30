# Progress & Recompilation Audit — Disgaea RPG JP 4.6.4 (Windows DMM)

December 30, 2026 · Recovery Pass 12 · [Project overview](README.md) · [Evidence and reproduction](RECOVERY.md)

## 1. Direct Headline Percentages

| Track | Pass 11 | Pass 12 | What the result measures |
| --- | ---: | ---: | --- |
| A — Files and assets understood | 79.50% | **80.10%** | Weighted understanding of data, media, declarations and behavior |
| B — Independent offline server | Phases 1–5 delivered | Same scope | Feature milestones. Official server parity remains unmeasured |
| C1 — Custom Windows client | Phases 1–5 delivered | Same scope | Playable offline features. Full playthrough remains unverified |
| C2 — Native rebuild readiness | 23.90% | **26.83%** | Weighted prerequisites for rebuilding the original client |
| Verified original method bodies | 0% | **0%** | 0 verified against 82,515 Assembly-CSharp method declarations |

**Pass 12 added 0.60 percentage points to A and 2.93 percentage points to C2.** The research upgraded `AudioVideoRuntime.dll` v3 with a clean-room pure C# `HcaDecoder.cs` full IMDCT PCM decoder (`2,641,339` frames, **`4,187,415,374`** interleaved samples across all `19,472` waveforms + `6,345` `op_h.usm` audio frames, `19,463` non-silent waveforms + `1` non-silent movie track, `0` decode errors, `0` non-finite samples, zero extracted media or `ffmpeg` calls), and built three new pure `.NET 6` runtimes: `UiSceneRuntime.dll` (`143` containers = `70` scenes + `73` base binary files, `121,027` GameObjects, `119,677` solved `RectTransform` layouts, `27,870` evaluated scene/base event edges / `25,315` bound local / `1,367` reachable + `59,444` prefab-validated counted edges = `87,314` stored, `52,695,141`-byte round-trip), `AssetCatalogRuntime.dll` (`57,040` bundles, `311,125`-edge DAG with `0` cycles, C# `ResourcePathIndex`, `165,828` sprites, `40,382` textures, `4` fonts / `13,221` glyphs, `33` shaders / `495` properties, `21,889,767`-byte round-trip), and `MasterRuntime.dll` (`267` master tables, `227` FK checks over `1,587,385` rows, `78` enum checks, `50` save tables / `202` delta channels, `2,525` defaults, `30,812,025`-byte round-trip). **Original verified native method bodies remain 0 / 82,515 (0%).** The tracks overlap, so averaging them would double-count work.

### Phase, pass and track

- A **phase** groups features for the playable offline project. Phase 5 delivered the Battle Hub and endgame modes. Phase 3.5 was a smaller combat milestone.
- A **pass** records one round of recovery research. Pass 11 covered `AnimatorRuntime.dll`, `AudioVideoRuntime.dll` v2, `BaseGraph.dll`, and `Protocol.dll` v2. Pass 12 upgraded `AudioVideoRuntime.dll` v3 (`HcaDecoder.cs` PCM decode) and added `UiSceneRuntime.dll`, `AssetCatalogRuntime.dll`, and `MasterRuntime.dll` (all four `UnityPy`-free).
- A **track** follows one goal across those rounds. Pass 12 advanced both A and C2 through compiled `.NET 6` runtimes while verified native method bodies stayed flat at 0%.

## 2. Exact Arithmetic Tables

### 2.1 Track A — Files & Assets Understood

| Recovery pass | Published score | Change in displayed points | Evidence snapshot |
| --- | ---: | ---: | --- |
| 5 | 71.81% | — | `7c57f24` |
| 6 | 73.55% | +1.74 | `aed4a74` |
| 7 | 74.67% | +1.12 | `0b5a790` |
| 8 | 77.37% | +2.70 | `282c454` |
| 9 | 78.54% | +1.17 | `cb7ead0` |
| 10 | 79.07% | +0.53 | `323e4de` |
| 11 | 79.50% | +0.43 | `2294882` |
| 12 | **80.10%** | **+0.60** | `feature/decomp-pass-12` |

Only the following five changes count toward Pass 12.

| Item | Weight | Pass 11 fraction | Pass 12 fraction | Added points |
| --- | ---: | ---: | ---: | ---: |
| A1.1c — `AssetCatalogRuntime.dll` (57,040 bundles, 311,125-edge DAG, ResourcePaths) | 2.00 | .97 | .99 | 0.040000 |
| A2.2c — `MasterRuntime.dll` (267 tables, 227 FKs, 78 enums, 50 save tables, 2,525 defaults) | 6.00 | .78 | .82 | 0.240000 |
| A4.4c — `AssetCatalogRuntime.dll` (165,828 sprites, 40,382 textures, 4 fonts, 33 shaders) | 2.30 | .85 | .93 | 0.184000 |
| A4.4f — `AudioVideoRuntime.dll` v3 (`HcaDecoder.cs` PCM decode: 4,187,415,374 samples) | 2.30 | .99 | 1.00 | 0.023000 |
| A5.5e — `UiSceneRuntime.dll` (143 containers, 119,677 RectTransforms, 27,870 evaluated / 87,314 stored edges) | 3.70 | .45 | .48 | 0.111000 |
| **Total** | | | | **0.598000** |

Each contribution equals weight × change in fraction. The fractions are judgments about the evidence; the counts below are measurements. Use `s = 152110 / 152676` for scene MonoBehaviour decoding coverage, `f₀ = 30185 / 54874` for the original field baseline, and `f₉ = 41431 / 54874` for named declarations (unchanged in Passes 10–12).

| Category | Weight | Pass 12 calculation | Points |
| --- | ---: | --- | ---: |
| A1 Catalog and dependencies | 10 | 5 + 3 + 2 × .99 | 9.980000 |
| A2 Master and text tables | 20 | 6 + 6 + 6 × .82 + 2 × 0 | 16.920000 |
| A3 Scenes and components | 10 | 2 + 2.5 × 1.00 + 5.5 × .90 × s | 9.431649 |
| A4 Media and containers | 23 | 3.45 + 4.60 × .95 + 2.30 × .93 + 5.75 × .96 + 4.60 × .95 + 2.30 × 1.00 | 22.149000 |
| A5 Declarations, API, state and logic | 37 | 6.66 × (.70 + .20 × f₉) + 3.33 + 6.29 × .93 + 4.995 + 3.70 × .48 + 11.10 × 0 | 21.618387 |
| **Total** | **100** | **Round once after summing** | **80.099037** |

Run `python check_progress.py` to verify both calculations and the published headlines without any game files.

The historical series carries forward the Pass 11 value `79.503720`. Adding the Pass 12 changes (`0.598000`) gives `80.101720`. The 0.002683-point difference from the category sum (`80.099037`) comes from the original Pass 5 rounding. Both methods give **80.10%** today, and both agree with the displayed **+0.60** gain (`80.10 − 79.50`).

### 2.2 Track B — Independent Local Backend

The Phase 1 audit estimated **44.66%**. Its rubric assigned little credit to several features now implemented. No equivalent full parity audit has established a new percentage.

| Original categories | Weight | Evidence now available |
| --- | ---: | --- |
| B1–B4 Persistence, startup, summons, roster | 12 + 10 + 14 + 12 | SQLite saves, boot and home handlers, summons, inventory and presents |
| B5–B7 Equipment, story, battle loop | 10 + 5 + 13 | Deck and gear changes, story progress, battle start, results and skips |
| B8 Endgame and events | 14 | Gates, tower and Item World available. Event coverage remains incomplete |
| B9–B10 Transport, tests and exclusions | 5 + 5 | Loopback RPC and tests. Stubbed services receive no parity credit |

### 2.3 Track C1 — Custom Windows Client

The **21.17%** Phase 1 estimate predated the client. The [phase table](README.md#project-progress) records what shipped. A current percentage would require rescoring B and verifying the end-to-end scenarios.

| Original category | Weight | Current evidence |
| --- | ---: | --- |
| Research and design | 10 | Schema, declarations and API catalog |
| Backend | 25 | Depends on the B assessment |
| Client implementation | 30 | Desktop shell, roster, town, story and interactive battles |
| Runtime media | 25 | Image and audio bridges. Original scene playback remains unverified |
| End-to-end verification | 10 | Automated tests cover individual flows. Full playthrough still open |

### 2.4 Track C2 — Native Recompilation

| Prerequisite | Weight | Pass 11 fraction | Pass 12 fraction | Points |
| --- | ---: | ---: | ---: | ---: |
| Metadata declarations | 5 | .90 + .05 × f₀ | .90 + .05 × f₀ | 4.637520 |
| Original native bodies | 60 | 0 | 0 | 0 |
| Master data round trip | 5 | .95 | 1.00 | 5.000000 |
| Unity scene and object rebuild | 12 | .60 | .74 | 8.880000 |
| Native audio and video runtime | 5 | .55 | .75 | 3.750000 |
| Protocol research | 8 | .57 | .57 | 4.560000 |
| Verified playable parity | 5 | 0 | 0 | 0 |
| **Total** | **100** | | | **26.827520** |

Track C2 rose from **23.90%** (`23.897520`) to **26.83%** (`26.827520`, **+2.93 percentage points**):
- **Master data round trip (`.95 → 1.00`, +0.25 points):** Pure `.NET 6` `MasterRuntime.dll` (`30,812,025`-byte round-trip, `0` parity mismatches) verifies all `267` `m_*` tables (`261` populated, `1,444,743` rows; `264` bundle lists), all `227` relationships across `1,587,385` rows (`527` `m_towerenemy` resolutions, `54` honest orphans, `0` sentinels), `78` enum checks (`0` mismatches), `50` save tables / `202` delta channels (`0` missing), and `2,525` defaults (`595` numeric + `1,930` string).
- **Unity scene and object rebuild (`.60 → .74`, +1.68 points):** Pure `.NET 6` `UiSceneRuntime.dll` (`52,695,141`-byte round-trip) instantiates all `143` containers (`70` scenes + `73` binary base player files), solves all `119,677` `RectTransform` layouts (`115,875` positive-area, `0` non-finite), computes `activeInHierarchy` and `CanvasGroup` gating, and binds and evaluates reachability across all `27,870` scene/base event edges (`25,315` bound local, `1,367` reachable, `2,555` null, `0` missing/external) while validating container/sender membership against `prefab_graph` + `prefabs` and counting the remaining `59,444` prefab edges (`87,314` stored total). Alongside `AssetCatalogRuntime.dll` (`21,889,767`-byte round-trip, `57,040`-bundle / `311,125`-edge DAG, C# `ResourcePathIndex`, `165,828` sprites, `40,382` textures, `4` fonts / `13,221` glyphs, `33` shaders / `495` properties), `74%` of static/structural rebuild readiness is verified. Twenty-six percent remains uncredited because rendering/physics/shader execution, runtime instantiation and event reachability of all `13,893` prefabs (`59,444` prefab edges), curve evaluation, `459` missing-layout scene components, and playable Unity project export are not yet built.
- **Native audio and video runtime (`.55 → .75`, +1.00 points):** Upgraded `.NET 6` `AudioVideoRuntime.dll` v3 adds clean-room pure C# `HcaDecoder.cs` full IMDCT PCM decoding in memory across all `19,472` unencrypted waveform headers (`ciph == 0`) and all `6,345` `op_h.usm` HCA audio frames (`2,641,339` total frames, `4,187,415,374` interleaved samples, `19,463` non-silent waveforms + `1` non-silent movie track, `0` decode errors, `0` non-finite samples, deterministic DLL build, zero extracted audio files or `ffmpeg` invocations). Twenty-five percent remains uncredited because VP9 video decoding and live Unity `AudioSource`/mixer playback integration are not yet built in C#.
- **Metadata declarations** stay frozen at `f₀` (`30,185 / 54,874`), matching Passes 8–11. **Protocol research** stays at `.57` (`166 / 341` linked endpoints). **Original native bodies** remain strictly **0 / 82,515 (0%)**.

### 2.5 Sensitivity

Removing the Pass 12 master-semantics credit (`A2.2c`) reduces A by 0.24 points to 79.86%. Removing all five Pass 12 Track A gains returns A to 79.50%. Removing all three Pass 12 C2 gains returns C2 to 23.90%. A ten-point increase in verified native body coverage would add six points to C2 under the current weighting. These are scenarios, not confidence intervals.

## 3. Verified Raw Facts Used

| Evidence | Observed result | Scope limit |
| --- | --- | --- |
| `AudioVideoRuntime.dll` v3 (`HcaDecoder.cs`) | 2,865 bundles, 19,472 waveforms + 6,345 USM frames, 2,641,339 frames / 4,187,415,374 PCM samples (`19,463` non-silent, `0` errors) | In-memory HCA PCM decode & VP9 header checks; no VP9 video decode or live playback |
| Pure C# `UiSceneRuntime.dll` | 143 containers (70 scenes + 73 base), 121,027 GOs, 119,677 solved layouts, 27,870 evaluated scene/base edges (`1,367` reachable) + 59,444 counted prefab edges (87,314 stored), 52,695,141-byte round-trip (`0` mismatches) | Static `1600×900` fallback layout; prefab edges source-validated/counted without instantiation |
| Pure C# `AssetCatalogRuntime.dll` | 57,040 bundles, 311,125-edge DAG (`0` cycles), 165,828 sprites, 40,382 textures, 4 fonts / 13,221 glyphs, 33 shaders / 495 props, 21,889,767-byte round-trip | Metadata/DAG/template runtime; 1,236 bundle paths & 96 matched rows redacted |
| Pure C# `MasterRuntime.dll` | 267 tables (`1,444,743` rows), 227 FKs (`1,587,385` rows, `527` `m_towerenemy`, `54` orphans), 78 enums, 50 save tables / 202 deltas, 2,525 defaults, 30,812,025-byte round-trip | Structural/relational verification; 199 strings redacted |
| `AnimatorRuntime.dll` & `Protocol.dll` v2 | 14,430 controllers (`402,341` dispatched); 166 / 341 linked endpoints, 1,425 classes (`103` companion + `8` enums), 7,736 props (`6,350` typed) | Single-pass Animator parity; 175 literal-only endpoints, 0 confirmed server values |
| Declarations & `ResourcePath` crosswalk | 41,431 / 54,874 named fields (75.50%), 65,392 / 82,515 signatures (79.25%), 35,772 / 57,040 bundles attributed | 0 native method bodies; 21,268 bundles unattributed |

See [measured coverage](RECOVERY.md#measured-coverage) and [reproduction commands](RECOVERY.md#reproduce). Local databases, compiled DLLs and game files stay outside Git.

## 4. Biggest Remaining Unknowns / Blockers

1. **Native logic.** No verified original method bodies (`0 / 82,515`). This category alone carries 60 C2 points.
2. **Runtime behavior & rendering.** Static scene/UI layouts, catalog DAGs, and single-pass Animator traces cannot prove shader/rendering execution, physics, runtime prefab instantiation, animation curves, or original combat formulas.
3. **Video playback & server state.** VP9 video decoding, live Unity `AudioSource` playback, `SyncDefineData` runtime constants, `175` literal-only routes, and reward rules remain unverified.
4. **Playable coverage.** Record a complete offline playthrough and reassess each backend and client category against documented criteria.

## 5. Bottom-Line Takeaway

Pass 12 raises Track A to **80.10%** (+0.60 points) and Track C2 to **26.83%** (+2.93 points) via `AudioVideoRuntime.dll` v3 (`HcaDecoder.cs` full PCM decode: `4,187,415,374` samples), `UiSceneRuntime.dll` (`143` containers, `119,677` layouts, `27,870` evaluated scene/base edges / `59,444` counted prefab edges / `87,314` stored), `AssetCatalogRuntime.dll` (`57,040` bundles, `311,125`-edge DAG, sprites/textures/fonts/shaders), and `MasterRuntime.dll` (`267` tables, `227` FKs, `78` enums, `50` save tables, `2,525` defaults). **Original verified native method bodies remain 0 / 82,515 (0%).** The offline project has delivered its planned Phases 1–5 independently.
