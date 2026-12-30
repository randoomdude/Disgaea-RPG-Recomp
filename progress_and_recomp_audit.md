# Progress & Recompilation Audit — Disgaea RPG JP 4.6.4 (Windows DMM)

December 29, 2026 · Recovery Pass 9 · [Project overview](README.md) · [Evidence and reproduction](RECOVERY.md)

## 1. Direct Headline Percentages

| Track | Pass 8 | Pass 9 | What the result measures |
| --- | ---: | ---: | --- |
| A — Files and assets understood | 77.37% | **78.54%** | Weighted understanding of data, media, declarations and behavior |
| B — Independent offline server | Phases 1–5 delivered | Same scope | Feature milestones. Official server parity remains unmeasured |
| C1 — Custom Windows client | Phases 1–5 delivered | Same scope | Playable offline features. Full playthrough remains unverified |
| C2 — Native rebuild readiness | 9.87% | **15.39%** | Weighted prerequisites for rebuilding the original client |
| Verified original method bodies | 0% | **0%** | 0 verified against 82,515 Assembly-CSharp method declarations |

**Pass 9 added 1.17 percentage points to A and 5.52 percentage points to C2.** The research proved the IL2CPP v31 type-index span layout (+3,206 named fields), expanded API endpoint and delta mapping, attributed 5,854 additional catalog bundles via official `ResourcePath` templates, and compiled two independently verified `.NET 6` C# structural rebuild assemblies (`SceneGraph.dll` across all 70 scenes and `Protocol.dll` across 1,322 DTO classes). **Original verified native method bodies remain 0 / 82,515 (0%).** The tracks overlap, so averaging them would double-count work.

### Phase, pass and track

- A **phase** groups features for the playable offline project. Phase 5 delivered the Battle Hub and endgame modes. Phase 3.5 was a smaller combat milestone.
- A **pass** records one round of recovery research. Pass 8 covered master data semantics, API types, defaults and UI events. Pass 9 covered IL2CPP v31 `byval_span` declarations, 70-scene object-graph reconstruction (`SceneGraph.dll`), `ResourcePath` bundle attribution, and typed API/DTO protocol compilation (`Protocol.dll`).
- A **track** follows one goal across those rounds. Pass 9 advanced both A and C2 through compiled structural rebuilds while verified native method bodies stayed flat at 0%.

## 2. Exact Arithmetic Tables

### 2.1 Track A — Files & Assets Understood

| Recovery pass | Published score | Change in displayed points | Evidence snapshot |
| --- | ---: | ---: | --- |
| 5 | 71.81% | — | `7c57f24` |
| 6 | 73.55% | +1.74 | `aed4a74` |
| 7 | 74.67% | +1.12 | `0b5a790` |
| 8 | 77.37% | +2.70 | `282c454` |
| 9 | **78.54%** | **+1.17** | `feature/decomp-pass-9` |

Only the following five changes count toward Pass 9.

| Item | Weight | Pass 8 fraction | Pass 9 fraction | Added points |
| --- | ---: | ---: | ---: | ---: |
| A1.1c — Catalog & `ResourcePath` attribution | 2.00 | .95 | .97 | 0.040000 |
| A3.3b — Full 70-scene object graph & C# `SceneGraph.dll` | 2.50 | .90 | .98 | 0.200000 |
| A5.5a — Declarations (`f₈ → f₉` measured) | 1.332 | f₈ | f₉ | 0.077822 |
| A5.5c — API typing, endpoint links & C# `Protocol.dll` | 6.29 | .75 | .85 | 0.629000 |
| A5.5e — `ResourcePath` templates & typed `SyncDefineDto` | 3.70 | .35 | .41 | 0.222000 |
| **Total** | | | | **1.168822** |

Each contribution equals weight × change in fraction. The fractions are judgments about the evidence; the counts below are measurements. Use `s = 152110 / 152676` for scene MonoBehaviour decoding coverage, `f₀ = 30185 / 54874` for the original field baseline, `f₈ = 38225 / 54874` for Pass 8, and `f₉ = 41431 / 54874` for Pass 9.

| Category | Weight | Pass 9 calculation | Points |
| --- | ---: | --- | ---: |
| A1 Catalog and dependencies | 10 | 5 + 3 + 2 × .97 | 9.940000 |
| A2 Master and text tables | 20 | 6 + 6 + 6 × .78 + 2 × 0 | 16.680000 |
| A3 Scenes and components | 10 | 2 + 2.5 × .98 + 5.5 × .90 × s | 9.381649 |
| A4 Media and containers | 23 | 3.45 + 4.60 × .95 + 2.30 × .85 + 5.75 × .93 + 4.60 × .95 + 2.30 × .95 | 21.677500 |
| A5 Declarations, API, state and logic | 37 | 6.66 × (.70 + .20 × f₉) + 3.33 + 6.29 × .85 + 4.995 + 3.70 × .41 + 11.10 × 0 | 20.856187 |
| **Total** | **100** | **Round once after summing** | **78.535337** |

Run `python check_progress.py` to verify both calculations and the published headlines without any game files.

The historical series carries forward the Pass 8 value `77.369198`. Adding the Pass 9 changes (`1.168822`) gives `78.538020`. The 0.002683-point difference from the category sum (`78.535337`) comes from the original Pass 5 rounding. Both methods give **78.54%** today, and both agree with the displayed **+1.17** gain (`78.54 − 77.37`).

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

| Prerequisite | Weight | Pass 8 fraction | Pass 9 fraction | Points |
| --- | ---: | ---: | ---: | ---: |
| Metadata declarations | 5 | .90 + .05 × f₀ | .90 + .05 × f₀ | 4.637520 |
| Original native bodies | 60 | 0 | 0 | 0 |
| Master data round trip | 5 | .95 | .95 | 4.750000 |
| Unity scene and object rebuild | 12 | 0 | .20 | 2.400000 |
| Native audio and video runtime | 5 | 0 | 0 | 0 |
| Protocol research | 8 | .06 | .45 | 3.600000 |
| Verified playable parity | 5 | 0 | 0 | 0 |
| **Total** | **100** | | | **15.387520** |

Track C2 rose from **9.87%** (`9.867520`) to **15.39%** (`15.387520`, **+5.52 percentage points**):
- **Unity scene and object rebuild (`0 → .20`, +2.40 points):** All 70 scenes (`455,288` objects, `102,749` GameObjects, `950` Transforms + `101,799` RectTransforms, `281` roots, `152,676` MonoBehaviours, `5,098` UI nodes, `348` external entries) are reconstructed and verified byte-for-byte (`46,879,184` bytes, `0` mismatches) by compiled `.NET 6` `SceneGraph.dll`. Eighty percent remains uncredited because prefab instantiation hierarchies, `459` missing-layout components, rendering/physics, and playable Unity project export are not yet built.
- **Protocol research (`.06 → .45`, +3.12 points):** `4,335 / 5,585` API fields (`77.62%`) and `764 / 846` player-state fields (`90.31%`) are typed, `147 / 341` gameplay endpoints (`43.11%`) are linked to DTOs, `202 / 753` delta fields map to save tables (`+278` `CommonResponse` wrappers), and `.NET 6` `Protocol.dll` compiles and JSON round-trip verifies all `1,322` non-excluded DTO classes (`6,728` properties actively populated non-null including `958` recursive DTO references and `1,899` `JsonElement` payloads, `6,728` `[JsonPropertyName]` keys checked, `1,063` non-redacted `SyncDefineData` fields, `0` fabricated server values). Fifty-five percent remains uncredited because `194` gameplay endpoints remain literal-only, `1,250` API fields are unresolved collection/generic indices, `0 / 1,084` `SyncDefineData` runtime values are confirmed, and live server responses/auth transport stay excluded or unverified.
- **Metadata declarations** stay frozen at `f₀` (`30,185 / 54,874`), matching Pass 8's rule. **Original native bodies** remain strictly **0 / 82,515 (0%)**; the reconstructed accessors, `SceneGraph.dll`, `Protocol.dll`, and custom battle simulator contribute zero verified original method bodies.

### 2.5 Sensitivity

Removing the new Pass 9 API/protocol credit (`A5.5c`) reduces A by 0.63 points to 77.91%. Removing all five Pass 9 Track A gains returns A to 77.37%. Removing both Pass 9 C2 structural rebuild credits returns C2 to 9.87%. A ten-point increase in verified native body coverage would add six points to C2 under the current weighting. These are scenarios, not confidence intervals.

## 3. Verified Raw Facts Used

| Evidence | Observed result | Scope limit |
| --- | --- | --- |
| Declarations (`byval_span`) | 41,431 / 54,874 named fields (75.50%), 65,392 / 82,515 signatures (79.25%), 10,807 inferred indices | 0 disagreements across 6,834 corroborations; 0 native bodies |
| 70-scene object graph & `SceneGraph.dll` | 455,288 objects, 102,749 GameObjects ↔ 102,749 Transforms/RectTransforms, 281 roots, 46,879,184-byte C# round-trip | Static structural rebuild; 459 missing-layout MonoBehaviours, 87 GameObjects / 6 classes / 1 path redacted |
| `ResourcePath` bundle crosswalk | 824 path templates (823 `ResourcePath` + 1 other), 20,880 / 57,040 bundles matched (+5,854 newly attributed → 35,772 combined), 4,282 master entity links | 21,268 catalog bundles remain unattributed |
| API/DTO catalog & `Protocol.dll` | 4,335 / 5,585 API fields (77.62%), 764 / 846 player fields (90.31%), 147 / 341 gameplay endpoints linked, 1,322 C# DTO classes / 6,728 properties round-tripped | 194 literal-only endpoints, 1,250 unresolved API fields, 0 confirmed server runtime values |
| Master relationships & `SyncDefineData` | 527 of 581 unresolved links mapped to `m_towerenemy.id`, 54 orphans; 1,070 / 1,084 `SyncDefineData` fields typed (`1,063` emitted in C#, `15 + 6` privacy-omitted) | 78 enum comparisons over 56 columns include 5 disjoint results; 0 runtime values |
| Media, UI & audio | 57,040 bundles inventoried, 33,959 image bundles audited, 19,472 unencrypted HCA waveforms, 14,430 AnimatorControllers traced, 81,392 / 89,066 persistent calls matched | Static container and wiring audits do not prove runtime playback |

See [measured coverage](RECOVERY.md#measured-coverage) and [reproduction commands](RECOVERY.md#reproduce). Local databases, compiled DLLs and game files stay outside Git.

## 4. Biggest Remaining Unknowns / Blockers

1. **Native logic.** No verified original method bodies (`0 / 82,515`). This category alone carries 60 C2 points.
2. **Runtime behavior.** Static scene graphs and UI links cannot prove runtime event ordering, dynamic prefab instantiation, animation playback or original combat formulas.
3. **Server state & wire payloads.** Typed DTOs and `Protocol.dll` leave `SyncDefineData` runtime constants, response payload contents, `194` literal-only routes and reward rules uncertain.
4. **Playable coverage.** Record a complete offline playthrough and reassess each backend and client category against documented criteria.

## 5. Bottom-Line Takeaway

Pass 9 pushes Track A to **78.54%** (+1.17 points) and gives Track C2 its first verified structural rebuild gains to **15.39%** (+5.52 points) via compiled `.NET 6` `SceneGraph.dll` and `Protocol.dll`. **Original verified native method bodies remain 0 / 82,515 (0%).** The offline project has delivered its planned Phases 1–5 independently.
