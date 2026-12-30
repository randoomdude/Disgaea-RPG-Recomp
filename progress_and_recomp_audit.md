# Progress & Recompilation Audit — Disgaea RPG JP 4.6.4 (Windows DMM)

December 29, 2026 · Recovery Pass 8 · [Project overview](README.md) · [Evidence and reproduction](RECOVERY.md)

## 1. Direct Headline Percentages

| Track | Pass 7 | Pass 8 | What the result measures |
| --- | ---: | ---: | --- |
| A — Files and assets understood | 74.67% | **77.37%** | Weighted understanding of data, media, declarations and behavior |
| B — Independent offline server | Phases 1–5 delivered | Same scope | Feature milestones. Official server parity remains unmeasured |
| C1 — Custom Windows client | Phases 1–5 delivered | Same scope | Playable offline features. Full playthrough remains unverified |
| C2 — Native rebuild readiness | 9.87% | **9.87%** | Weighted prerequisites for rebuilding the original client |
| Verified original method bodies | 0% | **0%** | 0 verified against 82,515 Assembly-CSharp method declarations |

**Pass 8 added 2.70 percentage points to A.** The research clarified data fields and UI connections. It did not verify any original native implementations. The tracks overlap, so averaging them would double-count work.

### Phase, pass and track

- A **phase** groups features for the playable offline project. Phase 5 delivered the Battle Hub and endgame modes. Phase 3.5 was a smaller combat milestone.
- A **pass** records one round of recovery research. Pass 7 covered images, manifests, animation controllers and field types. Pass 8 covered master data semantics, API types, defaults and UI events.
- A **track** follows one goal across those rounds. For example, Pass 8 advanced A while C2 stayed flat. Earlier numbered “tracks” in the recovery guide were assignments within a pass. The guide now names those tasks directly.

## 2. Exact Arithmetic Tables

### 2.1 Track A — Files & Assets Understood

| Recovery pass | Published score | Change in displayed points | Evidence snapshot |
| --- | ---: | ---: | --- |
| 5 | 71.81% | — | `7c57f24` |
| 6 | 73.55% | +1.74 | `aed4a74` |
| 7 | 74.67% | +1.12 | `0b5a790` |
| 8 | **77.37%** | **+2.70** | `41b49fb` |

The previous default branch displayed Pass 5 in the README and Pass 6 in the recovery guide. Pass 7 already earned 74.67%. Only the following four changes count toward Pass 8.

| Item | Weight | Pass 7 fraction | Pass 8 fraction | Added points |
| --- | ---: | ---: | ---: | ---: |
| A2.2c — Master column meanings | 6.00 | .60 | .78 | 1.080000 |
| A3.3c — Scene and event wiring | 5.50 | .85 × s | .90 × s | 0.273981 |
| A5.5c — API and save schema | 6.29 | .6236 | .75 | 0.795056 |
| A5.5e — Constants and defaults | 3.70 | .20 | .35 | 0.555000 |
| **Total** | | | | **2.704037** |

Each contribution equals weight × change in fraction. The fractions are judgments about the evidence. The counts below are measurements. Use `s = 152110 / 152676` for scene coverage, `f = 38225 / 54874` for named fields and `f₀ = 30185 / 54874` for the original field baseline.

| Category | Weight | Pass 8 calculation | Points |
| --- | ---: | --- | ---: |
| A1 Catalog and dependencies | 10 | 5 + 3 + 2 × .95 | 9.900000 |
| A2 Master and text tables | 20 | 6 + 6 + 6 × .78 + 2 × 0 | 16.680000 |
| A3 Scenes and components | 10 | 2 + 2.5 × .90 + 5.5 × .90 × s | 9.181649 |
| A4 Media and containers | 23 | 3.45 + 4.60 × .95 + 2.30 × .85 + 5.75 × .93 + 4.60 × .95 + 2.30 × .95 | 21.677500 |
| A5 Declarations, API, state and logic | 37 | 6.66 × (.70 + .20 × f) + 3.33 + 6.29 × .75 + 4.995 + 3.70 × .35 + 11.10 × 0 | 19.927366 |
| **Total** | **100** | **Round once after summing** | **77.366515** |

Run `python check_progress.py` to verify both calculations and the published headlines without any game files.

The historical series carries forward a rounded 68.29% starting score. Reproduce Pass 7 with `68.29 + .20 + .69 + 3.91 + 1.15 + .23 + 1.332 × (f − f₀) = 74.665161`. Adding the Pass 8 changes gives 77.369198%. The 0.002683-point difference from the category sum comes from that earlier rounding. Both methods give **77.37%** today.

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

| Prerequisite | Weight | Fraction | Points |
| --- | ---: | ---: | ---: |
| Metadata declarations | 5 | .90 + .05 × f₀ | 4.637520 |
| Original native bodies | 60 | 0 | 0 |
| Master data round trip | 5 | .95 | 4.750000 |
| Unity scene and object rebuild | 12 | 0 | 0 |
| Native audio and video runtime | 5 | 0 | 0 |
| Protocol research | 8 | .06 | 0.480000 |
| Verified playable parity | 5 | 0 | 0 |
| **Total** | **100** | | **9.867520** |

The original 9.87% calculation in `0fcfa04` used 30,185 named fields. A later note cited 32,659 in error. C2 freezes the original declaration credit. The 4,398 reconstructed accessors and the custom battle simulator contribute zero verified original bodies. The denominator includes declarations that may share code or have no implementation.

### 2.5 Sensitivity

Removing the new credit for master column meanings alone reduces A by 1.08 points to 76.29%. Removing all four gains returns the historical series to 74.67%. A ten-point increase in verified body coverage would add six points to C2 under the current weighting. These are scenarios, not confidence intervals.

## 3. Verified Raw Facts Used

| Evidence | Observed result | Scope limit |
| --- | --- | --- |
| Catalog and media | 57,040 bundles inventoried, 29,918 linked, 33,959 image bundles audited, 14,430 controllers traced | Inventory alone cannot establish rendering fidelity |
| Master relationships | 527 of 581 unresolved links classified as tower enemy references, 54 orphans left | 78 enum comparisons over 56 columns include 5 disjoint results |
| Scene, prefab and base components | 152,110 + 161,963 + 25,335 = 339,408 | Static component records |
| Persistent UI calls | 77,390 direct + 4,002 inherited = 81,392 of 89,066 | 7,470 null targets and 204 unmatched calls |
| GameTextSetter | 71,926 flag records | Text and identifiers omitted |
| Fields with inferred types | 3,422 of 5,585 API fields and 744 of 846 player fields | 102 of 341 gameplay endpoints linked, 239 literal-only |
| SyncDefineData | 1,070 of 1,084 fields typed | 0 confirmed server runtime values |

See [measured coverage](RECOVERY.md#measured-coverage) and [reproduction commands](RECOVERY.md#reproduce). Local databases and game files stay outside Git.

## 4. Biggest Remaining Unknowns / Blockers

1. **Native logic.** No verified original method bodies. This category alone carries 60 C2 points.
2. **Runtime behavior.** Static UI links cannot prove event ordering, animation playback or original combat results.
3. **Server state.** Field types leave runtime constants, response shapes and reward rules uncertain.
4. **Playable coverage.** Record a complete offline playthrough and reassess each backend and client category against documented criteria.

## 5. Bottom-Line Takeaway

Pass 8 explains more of the original data and UI. **77.37%** describes that understanding. **9.87%** describes native rebuild readiness. **0%** is the verified original method-body count. The offline project has delivered its planned Phases 1–5 independently.
