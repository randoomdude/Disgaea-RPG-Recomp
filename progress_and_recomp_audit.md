# Progress & Recompilation Audit — Disgaea RPG JP 4.6.4 (Windows DMM)

December 29, 2026 · Recovery Pass 10 · [Project overview](README.md) · [Evidence and reproduction](RECOVERY.md)

## 1. Direct Headline Percentages

| Track | Pass 9 | Pass 10 | What the result measures |
| --- | ---: | ---: | --- |
| A — Files and assets understood | 78.54% | **79.07%** | Weighted understanding of data, media, declarations and behavior |
| B — Independent offline server | Phases 1–5 delivered | Same scope | Feature milestones. Official server parity remains unmeasured |
| C1 — Custom Windows client | Phases 1–5 delivered | Same scope | Playable offline features. Full playthrough remains unverified |
| C2 — Native rebuild readiness | 15.39% | **19.69%** | Weighted prerequisites for rebuilding the original client |
| Verified original method bodies | 0% | **0%** | 0 verified against 82,515 Assembly-CSharp method declarations |

**Pass 10 added 0.53 percentage points to A and 4.30 percentage points to C2.** The research recovered 484 unambiguous serialized collection element types (`1,083 / 1,084` `SyncDefineData` fields now typed with layout evidence), promoted 430 strongly-typed `T[]` array properties inside `.NET 6` `Protocol.dll`, reconstructed and byte-for-byte verified all `13,893` prefab bundles (`12,014,002` objects, `2,866,855` GameObjects) in streaming `.NET 6` `PrefabGraph.dll`, and built a pure clean-room `.NET 6` CRIWARE container/stream runtime (`AudioVideoRuntime.dll`) achieving 100% parity across `sound.acf`, all `33` streaming sheets, and `op_h.usm`. **Original verified native method bodies remain 0 / 82,515 (0%).** The tracks overlap, so averaging them would double-count work.

### Phase, pass and track

- A **phase** groups features for the playable offline project. Phase 5 delivered the Battle Hub and endgame modes. Phase 3.5 was a smaller combat milestone.
- A **pass** records one round of recovery research. Pass 9 covered IL2CPP v31 `byval_span` declarations, 70-scene object-graph reconstruction (`SceneGraph.dll`), `ResourcePath` attribution, and `Protocol.dll`. Pass 10 covered serialized collection element recovery, full 13,893-prefab hierarchy reconstruction (`PrefabGraph.dll`), pure C# CRIWARE container parsing (`AudioVideoRuntime.dll`), and typed `T[]` arrays in `Protocol.dll`.
- A **track** follows one goal across those rounds. Pass 10 advanced both A and C2 through compiled `.NET 6` structural rebuilds and container runtimes while verified native method bodies stayed flat at 0%.

## 2. Exact Arithmetic Tables

### 2.1 Track A — Files & Assets Understood

| Recovery pass | Published score | Change in displayed points | Evidence snapshot |
| --- | ---: | ---: | --- |
| 5 | 71.81% | — | `7c57f24` |
| 6 | 73.55% | +1.74 | `aed4a74` |
| 7 | 74.67% | +1.12 | `0b5a790` |
| 8 | 77.37% | +2.70 | `282c454` |
| 9 | 78.54% | +1.17 | `cb7ead0` |
| 10 | **79.07%** | **+0.53** | `feature/decomp-pass-10` |

Only the following four changes count toward Pass 10.

| Item | Weight | Pass 9 fraction | Pass 10 fraction | Added points |
| --- | ---: | ---: | ---: | ---: |
| A3.3b — Full 13,893-prefab graph & C# `PrefabGraph.dll` | 2.50 | .98 | .99 | 0.025000 |
| A4.4f — Pure C# CRIWARE runtime (`AudioVideoRuntime.dll`) | 2.30 | .95 | .97 | 0.046000 |
| A5.5c — Collection element types & `Protocol.dll` `T[]` arrays | 6.29 | .85 | .90 | 0.314500 |
| A5.5e — `SyncDefineData` collection types (`1,083 / 1,084` typed) | 3.70 | .41 | .45 | 0.148000 |
| **Total** | | | | **0.533500** |

Each contribution equals weight × change in fraction. The fractions are judgments about the evidence; the counts below are measurements. Use `s = 152110 / 152676` for scene MonoBehaviour decoding coverage, `f₀ = 30185 / 54874` for the original field baseline, and `f₉ = 41431 / 54874` for named declarations (unchanged in Pass 10 because serialized `Array` nodes do not distinguish `T[]` from `List<T>` inside `declarations.txt`).

| Category | Weight | Pass 10 calculation | Points |
| --- | ---: | --- | ---: |
| A1 Catalog and dependencies | 10 | 5 + 3 + 2 × .97 | 9.940000 |
| A2 Master and text tables | 20 | 6 + 6 + 6 × .78 + 2 × 0 | 16.680000 |
| A3 Scenes and components | 10 | 2 + 2.5 × .99 + 5.5 × .90 × s | 9.406649 |
| A4 Media and containers | 23 | 3.45 + 4.60 × .95 + 2.30 × .85 + 5.75 × .93 + 4.60 × .95 + 2.30 × .97 | 21.723500 |
| A5 Declarations, API, state and logic | 37 | 6.66 × (.70 + .20 × f₉) + 3.33 + 6.29 × .90 + 4.995 + 3.70 × .45 + 11.10 × 0 | 21.318687 |
| **Total** | **100** | **Round once after summing** | **79.068837** |

Run `python check_progress.py` to verify both calculations and the published headlines without any game files.

The historical series carries forward the Pass 9 value `78.538020`. Adding the Pass 10 changes (`0.533500`) gives `79.071520`. The 0.002683-point difference from the category sum (`79.068837`) comes from the original Pass 5 rounding. Both methods give **79.07%** today, and both agree with the displayed **+0.53** gain (`79.07 − 78.54`).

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

| Prerequisite | Weight | Pass 9 fraction | Pass 10 fraction | Points |
| --- | ---: | ---: | ---: | ---: |
| Metadata declarations | 5 | .90 + .05 × f₀ | .90 + .05 × f₀ | 4.637520 |
| Original native bodies | 60 | 0 | 0 | 0 |
| Master data round trip | 5 | .95 | .95 | 4.750000 |
| Unity scene and object rebuild | 12 | .20 | .40 | 4.800000 |
| Native audio and video runtime | 5 | 0 | .30 | 1.500000 |
| Protocol research | 8 | .45 | .50 | 4.000000 |
| Verified playable parity | 5 | 0 | 0 | 0 |
| **Total** | **100** | | | **19.687520** |

Track C2 rose from **15.39%** (`15.387520`) to **19.69%** (`19.687520`, **+4.30 percentage points**):
- **Unity scene and object rebuild (`.20 → .40`, +2.40 points):** In addition to all 70 scenes (`SceneGraph.dll`), all `13,893` prefab bundles (`12,014,002` objects, `2,866,855` GameObjects, `886,167` Transforms + `1,980,688` RectTransforms, `13,918` roots, max depth `343`, `1,399,614` MonoBehaviours / `161,963` target components, `1,195,029` UI nodes) are reconstructed and streaming byte-for-byte round-trip verified (`291,421,643` bytes, `0` mismatches) by `.NET 6` `PrefabGraph.dll`. Sixty percent remains uncredited because rendering/physics/shader pipelines, runtime instantiation, `459` missing-layout scene components, and playable Unity project export are not yet built.
- **Native audio and video runtime (`0 → .30`, +1.50 points):** Pure clean-room `.NET 6` `AudioVideoRuntime.dll` parses `Sound/sound.acf` (`15` nested tables, `62` rows), all `33` streaming ACB/AWB sheets (`705` cues, `708` `plain_hca` waveforms, `0` `protected_hca`), and `op_h.usm` (`87,634,784` bytes, `10,416` chunks, VP9 `1600×900` `4,059` frames, HCA `48,000 Hz` stereo `6,497,040` samples, `ciph == 0`) with `0` parity mismatches against `audio_video.sqlite3`. Seventy percent remains uncredited because live HCA PCM decoding, VP9 video playback, Unity `AudioSource`/mixer integration, and `2,865` UnityFS `sounds/` bundle streams are not yet built in C#.
- **Protocol research (`.45 → .50`, +0.40 points):** `484` accepted `< 25061` collection indices promote `430` opaque `JsonElement?` fields in `Protocol.dll` into strongly-typed C# `T[]` arrays (`5,259 / 6,728` properties now typed, `1,062 / 1,063` emitted `SyncDefineData` fields typed including `10` `int[]` and `3` `ulong[]`), all JSON array round-trip verified (`430 / 430`). Fifty percent remains uncredited because `194` gameplay endpoints remain literal-only, `1,469` DTO fields remain opaque, `0 / 1,084` `SyncDefineData` runtime values are confirmed, and live server responses/auth transport stay excluded or unverified.
- **Metadata declarations** stay frozen at `f₀` (`30,185 / 54,874`), matching Passes 8–9. **Original native bodies** remain strictly **0 / 82,515 (0%)**.

### 2.5 Sensitivity

Removing the Pass 10 API/collection credit (`A5.5c`) reduces A by 0.31 points to 78.75%. Removing all four Pass 10 Track A gains returns A to 78.54%. Removing the three Pass 10 C2 credits returns C2 to 15.39%. A ten-point increase in verified native body coverage would add six points to C2 under the current weighting. These are scenarios, not confidence intervals.

## 3. Verified Raw Facts Used

| Evidence | Observed result | Scope limit |
| --- | --- | --- |
| Serialized collection elements | 484 accepted indices (`0` ambiguous, `17` unmapped, `19` privacy-filtered); 1,349 game / 386 API / 41 player / 13 `SyncDefineData` fields (`1,083 / 1,084` typed) | `array_or_list` only (`T[]` vs `List<T>` stays unguessed in declarations) |
| 13,893-prefab graph & `PrefabGraph.dll` | 12,014,002 objects, 2,866,855 GameObjects, 13,918 roots, max depth 343, 1,195,029 UI nodes, 291,421,643-byte streaming C# round-trip | Static hierarchy rebuild; 1,163 GO names / 651 bundle paths redacted |
| Pure C# CRIWARE runtime (`AudioVideoRuntime.dll`) | 15 ACF tables / 62 rows, 33 streaming sheets / 705 cues / 708 `plain_hca` (`0` `protected_hca`), `op_h.usm` 10,416 chunks, `0` parity mismatches | Container/header parsing only; no PCM/VP9 decode or media extraction |
| Upgraded `Protocol.dll` & API catalog | 1,322 classes, 6,728 properties (`5,259` typed = `3,871` scalar/string + `958` DTO refs + `430` `T[]` arrays; `1,469` opaque); `1,062 / 1,063` emitted `SyncDefineData` typed | 194 literal-only endpoints, 0 confirmed server runtime values |
| 70-scene object graph & `SceneGraph.dll` | 455,288 objects, 102,749 GameObjects, 281 roots, 46,879,184-byte C# round-trip | Static structural rebuild; 459 missing-layout MonoBehaviours |
| Declarations & `ResourcePath` crosswalk | 41,431 / 54,874 named fields (75.50%), 65,392 / 82,515 signatures (79.25%), 35,772 / 57,040 bundles attributed | 0 native method bodies; 21,268 bundles unattributed |

See [measured coverage](RECOVERY.md#measured-coverage) and [reproduction commands](RECOVERY.md#reproduce). Local databases, compiled DLLs and game files stay outside Git.

## 4. Biggest Remaining Unknowns / Blockers

1. **Native logic.** No verified original method bodies (`0 / 82,515`). This category alone carries 60 C2 points.
2. **Runtime behavior & rendering.** Static scene/prefab graphs and UI links cannot prove runtime event ordering, shader/rendering pipelines, dynamic instantiation, animation curves or original combat formulas.
3. **Media playback & server state.** Container parsing leaves live HCA/VP9 decoding, `SyncDefineData` runtime constants, `194` literal-only routes, and reward rules unverified.
4. **Playable coverage.** Record a complete offline playthrough and reassess each backend and client category against documented criteria.

## 5. Bottom-Line Takeaway

Pass 10 raises Track A to **79.07%** (+0.53 points) and Track C2 to **19.69%** (+4.30 points) via `PrefabGraph.dll` across all 13,893 prefabs, clean-room C# `AudioVideoRuntime.dll` across `StreamingAssets`, and 430 strongly-typed `T[]` arrays in `Protocol.dll`. **Original verified native method bodies remain 0 / 82,515 (0%).** The offline project has delivered its planned Phases 1–5 independently.
