# Progress & Recompilation Audit — Disgaea RPG JP 4.6.4 (Windows DMM)

December 29, 2026 · Recovery Pass 11 · [Project overview](README.md) · [Evidence and reproduction](RECOVERY.md)

## 1. Direct Headline Percentages

| Track | Pass 10 | Pass 11 | What the result measures |
| --- | ---: | ---: | --- |
| A — Files and assets understood | 79.07% | **79.50%** | Weighted understanding of data, media, declarations and behavior |
| B — Independent offline server | Phases 1–5 delivered | Same scope | Feature milestones. Official server parity remains unmeasured |
| C1 — Custom Windows client | Phases 1–5 delivered | Same scope | Playable offline features. Full playthrough remains unverified |
| C2 — Native rebuild readiness | 19.69% | **23.90%** | Weighted prerequisites for rebuilding the original client |
| Verified original method bodies | 0% | **0%** | 0 verified against 82,515 Assembly-CSharp method declarations |

**Pass 11 added 0.43 percentage points to A and 4.21 percentage points to C2.** The research delivered a pure `.NET 6` single-pass AnimatorController interpreter (`AnimatorRuntime.dll`) matching all **14,430** controllers (`64,959` clips, `428,882` events, `402,341` dispatched calls), upgraded `AudioVideoRuntime.dll` v2 with a clean-room C# UnityFS (`0x243` LZ4HC) + `SerializedFile` v22 `TextAsset` reader across all **2,865** `sounds/` bundles plus HCA CRC-16 and VP9 frame-header validation (`19,472 / 19,472` HCA headers, `6,345 / 6,345` USM HCA frames, `4,059 / 4,059` VP9 frames), reconstructed all **75** allowlisted base player files (`73` binary Unity assets, `90,477` objects, `18,278` GameObjects) in `.NET 6` `BaseGraph.dll`, and expanded `Protocol.dll` v2 with `103` companion DTOs, `8` enums (`1,425` classes, `7,736` properties = `6,350` typed / `1,386` opaque), **166 / 341** linked endpoints, and reflection-verified `EndpointRegistry` + `DeltaChannelRegistry` (`202` bindings). **Original verified native method bodies remain 0 / 82,515 (0%).** The tracks overlap, so averaging them would double-count work.

### Phase, pass and track

- A **phase** groups features for the playable offline project. Phase 5 delivered the Battle Hub and endgame modes. Phase 3.5 was a smaller combat milestone.
- A **pass** records one round of recovery research. Pass 10 covered collection element recovery, `PrefabGraph.dll`, CRIWARE `StreamingAssets` parsing, and `T[]` arrays in `Protocol.dll`. Pass 11 added `AnimatorRuntime.dll`, `AudioVideoRuntime.dll` v2 (`sounds/` UnityFS + HCA CRC-16 + VP9 headers), `BaseGraph.dll`, and `Protocol.dll` v2 (companion DTOs, enums, and compiled endpoint/delta registries).
- A **track** follows one goal across those rounds. Pass 11 advanced both A and C2 through compiled `.NET 6` runtimes and hierarchy rebuilds while verified native method bodies stayed flat at 0%.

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
| 11 | **79.50%** | **+0.43** | `feature/decomp-pass-11` |

Only the following four changes count toward Pass 11.

| Item | Weight | Pass 10 fraction | Pass 11 fraction | Added points |
| --- | ---: | ---: | ---: | ---: |
| A3.3b — 75-file base player object graph & C# `BaseGraph.dll` | 2.50 | .99 | 1.00 | 0.025000 |
| A4.4d — Pure C# `AnimatorRuntime.dll` (14,430 controllers) | 5.75 | .93 | .96 | 0.172500 |
| A4.4f — `AudioVideoRuntime.dll` v2 (UnityFS + HCA CRC-16 + VP9) | 2.30 | .97 | .99 | 0.046000 |
| A5.5c — `Protocol.dll` v2 (103 companion DTOs, 8 enums, 166 routes) | 6.29 | .90 | .93 | 0.188700 |
| **Total** | | | | **0.432200** |

Each contribution equals weight × change in fraction. The fractions are judgments about the evidence; the counts below are measurements. Use `s = 152110 / 152676` for scene MonoBehaviour decoding coverage, `f₀ = 30185 / 54874` for the original field baseline, and `f₉ = 41431 / 54874` for named declarations (unchanged in Passes 10–11).

| Category | Weight | Pass 11 calculation | Points |
| --- | ---: | --- | ---: |
| A1 Catalog and dependencies | 10 | 5 + 3 + 2 × .97 | 9.940000 |
| A2 Master and text tables | 20 | 6 + 6 + 6 × .78 + 2 × 0 | 16.680000 |
| A3 Scenes and components | 10 | 2 + 2.5 × 1.00 + 5.5 × .90 × s | 9.431649 |
| A4 Media and containers | 23 | 3.45 + 4.60 × .95 + 2.30 × .85 + 5.75 × .96 + 4.60 × .95 + 2.30 × .99 | 21.942000 |
| A5 Declarations, API, state and logic | 37 | 6.66 × (.70 + .20 × f₉) + 3.33 + 6.29 × .93 + 4.995 + 3.70 × .45 + 11.10 × 0 | 21.507387 |
| **Total** | **100** | **Round once after summing** | **79.501037** |

Run `python check_progress.py` to verify both calculations and the published headlines without any game files.

The historical series carries forward the Pass 10 value `79.071520`. Adding the Pass 11 changes (`0.432200`) gives `79.503720`. The 0.002683-point difference from the category sum (`79.501037`) comes from the original Pass 5 rounding. Both methods give **79.50%** today, and both agree with the displayed **+0.43** gain (`79.50 − 79.07`).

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

| Prerequisite | Weight | Pass 10 fraction | Pass 11 fraction | Points |
| --- | ---: | ---: | ---: | ---: |
| Metadata declarations | 5 | .90 + .05 × f₀ | .90 + .05 × f₀ | 4.637520 |
| Original native bodies | 60 | 0 | 0 | 0 |
| Master data round trip | 5 | .95 | .95 | 4.750000 |
| Unity scene and object rebuild | 12 | .40 | .60 | 7.200000 |
| Native audio and video runtime | 5 | .30 | .55 | 2.750000 |
| Protocol research | 8 | .50 | .57 | 4.560000 |
| Verified playable parity | 5 | 0 | 0 | 0 |
| **Total** | **100** | | | **23.897520** |

Track C2 rose from **19.69%** (`19.687520`) to **23.90%** (`23.897520`, **+4.21 percentage points**):
- **Unity scene and object rebuild (`.40 → .60`, +2.40 points):** All three Unity hierarchy domains are now reconstructed and byte-for-byte round-trip verified in `.NET 6`: 70 scenes (`SceneGraph.dll`), all `13,893` prefab bundles (`PrefabGraph.dll`), and all `75` allowlisted base player files (`73` binary Unity assets, `90,477` objects, `18,278` GameObjects, `25,480` MonoBehaviours, `8,764,500`-byte round-trip in `BaseGraph.dll`). In addition, pure C# `AnimatorRuntime.dll` executes all `14,430` single-pass AnimatorControllers (`64,959` clips, `428,882` events, `402,341` dispatched calls, `47,147,252`-byte round-trip) with `0` parity mismatches against Python traces. Forty percent remains uncredited because rendering/physics/shader pipelines, runtime instantiation, curve evaluation, `459` missing-layout scene components, and playable Unity project export are not yet built.
- **Native audio and video runtime (`.30 → .55`, +1.25 points):** Upgraded `.NET 6` `AudioVideoRuntime.dll` v2 adds a pure clean-room C# `UnityFsReader.cs` (`0x243` LZ4/LZ4HC + `SerializedFile` v22 `TextAsset` reader) scanning all `2,865` catalog `sounds/` bundles (`1,438` sheets, `16,968` cues, `18,764` `plain_hca` waveforms, `1` expected orphan anomaly), plus HCA CRC-16-IBM validation across all `19,472 / 19,472` waveform headers and all `6,345 / 6,345` `op_h.usm` HCA audio frames, and IVF/VP9 uncompressed frame-header validation across all `4,059 / 4,059` `op_h.usm` video frames (`68` intra + `3,991` inter, `1600×900`, `0` errors). Forty-five percent remains uncredited because live HCA PCM decoding, VP9 video decoding, and Unity `AudioSource`/mixer integration are not yet built in C#.
- **Protocol research (`.50 → .57`, +0.56 points):** Conservative deterministic matching expands linked gameplay endpoints from `147 / 341` to `166 / 341` (`48.68%`). `Protocol.dll` v2 adds `103` companion DTOs and `8` enums (`1,425` classes, `7,736` properties = `6,350` typed incl. `525` `T[]` arrays and `14` enum fields, `1,386` opaque — promoting `181` previously opaque API/player-state fields) plus reflection-verified `EndpointRegistry` (`166 / 166`) and `DeltaChannelRegistry` (`202 / 202`). Forty-three percent remains uncredited because `175` gameplay endpoints remain literal-only, `1,386` DTO fields remain opaque, `0 / 1,084` `SyncDefineData` runtime values are confirmed, and live server responses/auth transport stay excluded or unverified.
- **Metadata declarations** stay frozen at `f₀` (`30,185 / 54,874`), matching Passes 8–10. **Original native bodies** remain strictly **0 / 82,515 (0%)**.

### 2.5 Sensitivity

Removing the Pass 11 API/protocol credit (`A5.5c`) reduces A by 0.19 points to 79.31%. Removing all four Pass 11 Track A gains returns A to 79.07%. Removing the three Pass 11 C2 credits returns C2 to 19.69%. A ten-point increase in verified native body coverage would add six points to C2 under the current weighting. These are scenarios, not confidence intervals.

## 3. Verified Raw Facts Used

| Evidence | Observed result | Scope limit |
| --- | --- | --- |
| Pure C# `AnimatorRuntime.dll` | 14,430 controllers, 64,959 clips, 428,882 events, 402,341 dispatched calls, 47,147,252-byte round-trip (`0` mismatches) | Single-pass interpreter parity; no curves or runtime callbacks |
| `AudioVideoRuntime.dll` v2 | 2,865 `sounds/` UnityFS bundles, 1,471 sheets, 17,673 cues, 19,472 / 19,472 HCA CRC-16 OK, 6,345 / 6,345 USM HCA frame CRCs OK, 4,059 / 4,059 VP9 headers OK (`68` intra / `3,991` inter) | Container/frame-header validation only; no PCM/VP9 decode or media extraction |
| 75-file base graph & `BaseGraph.dll` | 73 binary files + 2 manifests, 90,477 objects, 18,278 GameObjects, 79 roots, max depth 19, 948 UI nodes, 8,764,500-byte C# round-trip (`0` errors) | Static hierarchy rebuild; 6 GO names redacted |
| `Protocol.dll` v2 & API catalog | 166 / 341 linked endpoints; 1,425 classes (`103` companion DTOs + `8` enums), 7,736 properties (`6,350` typed / `1,386` opaque); 166/166 & 202/202 registry bindings verified | 175 literal-only endpoints, 0 confirmed server runtime values |
| Scenes, prefabs & collections | 70 scenes (`455,288` objects) + 13,893 prefabs (`12,014,002` objects) + 484 collection indices (`1,083 / 1,084` `SyncDefineData` typed) | Static structural rebuilds; 459 missing-layout scene MonoBehaviours |
| Declarations & `ResourcePath` crosswalk | 41,431 / 54,874 named fields (75.50%), 65,392 / 82,515 signatures (79.25%), 35,772 / 57,040 bundles attributed | 0 native method bodies; 21,268 bundles unattributed |

See [measured coverage](RECOVERY.md#measured-coverage) and [reproduction commands](RECOVERY.md#reproduce). Local databases, compiled DLLs and game files stay outside Git.

## 4. Biggest Remaining Unknowns / Blockers

1. **Native logic.** No verified original method bodies (`0 / 82,515`). This category alone carries 60 C2 points.
2. **Runtime behavior & rendering.** Static scene/prefab/base graphs and single-pass Animator traces cannot prove runtime event ordering, shader/rendering pipelines, dynamic instantiation, animation curves or original combat formulas.
3. **Media playback & server state.** Container/header validation leaves live HCA/VP9 decoding, `SyncDefineData` runtime constants, `175` literal-only routes, and reward rules unverified.
4. **Playable coverage.** Record a complete offline playthrough and reassess each backend and client category against documented criteria.

## 5. Bottom-Line Takeaway

Pass 11 raises Track A to **79.50%** (+0.43 points) and Track C2 to **23.90%** (+4.21 points) via `AnimatorRuntime.dll` across all 14,430 controllers, `AudioVideoRuntime.dll` v2 across all 2,865 `sounds/` bundles + HCA CRC-16 + VP9 headers, `BaseGraph.dll` across all 75 base player files, and `Protocol.dll` v2 with companion DTOs, enums, and compiled endpoint/delta registries. **Original verified native method bodies remain 0 / 82,515 (0%).** The offline project has delivered its planned Phases 1–5 independently.
