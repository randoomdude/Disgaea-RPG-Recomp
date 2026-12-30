# DMM 4.6.4 recovery progress

Snapshot from December 29, 2026 (Decomp Expansion Pass 10). Counts refer to the local Windows build. The bundle denominator excludes the base player files and duplicate Android assets. See the [Pass 10 progress and recompilation audit](progress_and_recomp_audit.md) for the scoring model. The generated counts in `.local/dmm/recovery/progress.json` stay local.

**0 / 82,515 (0%) original verified native method bodies.** The figures below measure serialized data, declaration matches and independently reconstructed behavior. None establish recovery of original instructions.

## Measured coverage

| Check | Verified | Share |
|---|---:|---:|
| UnityFS bundles with a content digest and parsed object table | 57,040 / 57,040 | 100% |
| Prefab bundles indexed | 13,893 / 13,893 | 100% |
| Behaviour-bearing bundles with every script reference matched locally by ID and layout hash | 14,058 / 14,070 | 99.91% |
| Bundles with identified Assembly-CSharp bindings mapped to readable class declarations | 11,376 / 11,376 | 100% |
| Scene components decoded with matching layouts and exact byte consumption | 152,110 / 152,676 | 99.63% |
| Assembly-CSharp components within those scenes | 29,301 / 29,651 | 98.82% |
| Serialized event calls with a matching method name on the direct target class | 21,514 / 23,947 | 89.84% |
| Additional calls matched only on a base class | 273 / 23,947 | 1.14% |
| Calls matched on the target or a base class | 21,787 / 23,947 | 90.98% |
| Assembly-CSharp signatures named directly | 64,654 / 82,515 | 78.35% |
| Fully named signatures including inference | 65,392 / 82,515 | 79.25% |
| Assembly-CSharp fields with a named type including inference | 41,431 / 54,874 | 75.50% |
| Master DataList payloads rebuilt and round-tripped through C# | 264 / 264 | 100% |
| Reconstructed automatic accessors relative to Assembly-CSharp method declarations | 4,398 / 82,515 | 5.33% |
| Catalog AnimatorControllers with serialized programs indexed | 14,197 / 14,197 | 100% |
| Prefab Assembly-CSharp & UI-Event components decoded with verified layouts | 161,963 / 161,963 | 100% |
| Prefab persistent UnityEvent calls matched on target or base class | 56,091 / 61,157 | 91.72% |
| UI AnimatorController AnimationEvent calls matched to bundle scripts | 31,967 / 32,100 | 99.59% |
| Base player components decoded with verified layouts (resources + sharedassets) | 25,335 / 25,480 | 99.43% |
| Base player persistent UnityEvent calls matched on target or base class | 3,514 / 3,962 | 88.69% |
| Base player AnimatorControllers traced (default + trigger paths) | 233 / 233 | 100% |
| Base player AnimationEvent calls matched globally to Assembly-CSharp | 1,302 / 1,302 | 100% |
| Catalog `images/` bundles audited (sprites & header-only textures, 0 mismatches) | 33,959 / 33,959 | 100% |
| Semantic bundle-to-entity manifest rows (29,918 linked to master tables) | 57,040 / 57,040 | 100% |
| Catalog sounds/ bundles & StreamingAssets audio waveforms audited (unencrypted HCA) | 19,472 / 19,472 | 100% |
| Master-DB audio `(table, column, name)` references matched in crosswalk | 665 / 667 | 99.70% |
| Non-excluded API DTO fields typed via Pass 9 inference | 4,335 / 5,585 | 77.62% |
| Non-excluded player-state DTO fields typed via Pass 9 inference | 764 / 846 | 90.31% |
| Non-excluded gameplay endpoint literals linked deterministically | 147 / 341 | 43.11% |
| Compiled C# `Protocol.dll` DTO classes & JSON round-trip properties | 1,322 classes / 6,728 props (`5,259` typed incl. `430` `T[]`) | 100% |
| Serialized `<25061` collection element types recovered (`0` ambiguous) | 484 indices (`1,083 / 1,084` `SyncDefineData` typed) | 99.91% |
| Full 70-scene Unity object graph reconstructed & verified in C# `SceneGraph.dll` | 455,288 objects / 102,749 GOs | 100% |
| Full 13,893-prefab Unity object graph verified in C# `PrefabGraph.dll` | 12,014,002 objects / 2,866,855 GOs | 100% |
| Pure C# CRIWARE runtime (`AudioVideoRuntime.dll`) parity on `StreamingAssets` | 15 ACF / 33 sheets / 708 `plain_hca` / 10,416 USM chunks | 100% |
| `ResourcePath` & asset-path templates matched across catalog bundles | 20,880 / 57,040 (+5,854 new → 35,772) | 62.71% |
| `SyncDefineData` fields typed (`1,070` declarations + `13` collections; `0 / 1,084` runtime values known) | 1,083 / 1,084 | 99.91% |
| Unresolved master-DB links resolved to alternate `m_towerenemy.id` | 527 / 581 | 90.71% |
| Unified decoded components (scenes + prefabs + base player files) | 339,408 | — |
| Unified persistent `UnityEvent` calls matched on target or base class | 81,392 / 89,066 | 91.38% |
| `GameTextSetter` components audited for flags only (`content`/`textGuid` omitted) | 71,926 | — |
| Original verified native method bodies | 0 / 82,515 | 0% |

### Scene callbacks

[Callbacks](.local/dmm/recovery/callbacks.csv) groups 23,947 calls into 6,785 rows by scene, source class, event, target class and method. The progress script checks the metadata digest and matches type IDs to exact full names before walking each unique target's base chain. `direct_declarations` counts matching declarations on the target, including overloads. `inherited_declarations` counts base classes declaring that name, excluding the target. For example, `SortCharaController.ChoiceDown` matches on `SortController`. The direct matches include 3,654 calls to `UnityEngine.Animator.SetTrigger` and 620 to `UnityEngine.GameObject.SetActive`.

`inherited_calls` counts only calls with no direct match. The 43 calls with both kinds of match count once under `direct_calls`. Thus `direct_calls + inherited_calls = resolved_calls` (21,514 + 273 = 21,787). A name match leaves overload selection, runtime listeners and actual invocation unverified.

Of the 2,160 unmatched calls, **2,112 across 40 scenes have a null target pointer**. Every one has `m_FileID = 0` and `m_PathID = 0`, including 206 `SetTrigger` and 104 `buy` calls. None point to external files or unindexed local objects. A stored target type string survives on 1,385 records and is empty on 727. A string cannot identify the receiver, so the scene index retains a null `target_class`.

The other 48 calls have known targets. For 46, the name is absent through `System.Object`, including 34 calls to `SettingMenuController.OnChangeLowFpsToggle`. The remaining two have unresolved parent indices, `ItemWorldEngine` (`Type#19324`) and `TitleEngine` (`Type#19361`). Neither chain was extended by guessing.

## Executable gameplay investigation

### Original native code

**0 / 82,515 (0%) original verified native method bodies.** The [native audit](.local/dmm/recovery/native/audit.json) and [range index](.local/dmm/recovery/native/native.sqlite3) cover the installed DMM GameAssembly.dll and the arm64-v8a libil2cpp.so in the archived 4.6.4 XAPK. The audit checks both digests before parsing. It reads the files offline without loading either library.

The [target list](.local/dmm/recovery/native/targets.csv) records 1,593 DMM method declarations in ten battle-related classes, including CommandUtility.CalcDamageBaseNormal, BattleCharacter.CalcOrderRate and BattleController.GetAICommand. These tokens are scoped to the DMM assembly. The index deliberately keeps them separate from the native addresses. A declaration token, a Windows unwind entry and an Android frame record cannot be matched by row number. Shared implementations, missing leaf functions, split functions and platform differences all affect those counts.

**Windows x64.** The PE exception directory contains 181,893 ranges. Of these, 90,279 fit entirely in a section's on-disk data. None of those ranges also have the first four bytes of their referenced unwind record backed by section data. File coverage alone cannot establish valid code. None of the 386 exports names a selected gameplay class. The CodeView record identifies `GameAssembly.pdb` with GUID `4a99191b-3ec7-4ca0-9864-673dd2d54a77`, age 6. The PDB itself was absent from the inspected files.

**Android ARM64.** The ELF build ID is `faf549e45b21ec84ed76d710aa7540c57fbe71b8`. The unwind directory and independent frame records agreed on 250,050 starts. One entry has zero length. Of the 250,049 positive-length ranges, 139,342 consist entirely of zero bytes in the file. There are no named, defined dynamic function symbols. The executable segment has no aligned RET Xn, RETAA or RETAB encodings. This last check is diagnostic only. It cannot prove the absence of individual routines.

The Android index preserves 1,040 distinct profiles of stack and register rules. There are saved-register rules in 163,948 ranges. Of 135,082 exception intervals, 95,207 point to a local landing pad. These describe exception handling. They do not expose normal branches, arithmetic or the names of the owning methods.

**What would change the result.** The missing evidence is a matching build with readable instruction bytes and a trustworthy method-to-address map, such as a developer symbol build with its matching PDB or unstripped ELF. Symbols alone cannot restore absent bytes. The build identifiers above allow a future input to be checked before attribution.

Run the audit with the project's Python 3.11 environment. Dependencies are isolated in the ignored local folder. The pinned pyelftools version matters because the reader streams individual indexed frame records.

~~~powershell
$py = '.\.local\venv\Scripts\python.exe'
& $py -m pip install --target .local/native_tools pefile==2024.8.26 pyelftools==0.33
& $py native_ranges.py
& $py -m unittest test_native_ranges
~~~

The SQLite tables `windows` and `android` use half-open RVA and virtual-address ranges respectively. `android.profile` joins to `frames.id`. Each frame row stores the relative program counter, canonical frame address register and offset, then saved-register rules. `exceptions.function_va` joins to `android.start_va`. The `targets` table holds declarations only. The earlier readiness estimates below remain unchanged.

### Declarations

The [readable export](.local/dmm/recovery/declarations.txt) lists 10,989 types and 73,079 methods after exclusions for selected third-party, protection and payment namespaces. Percentages use full assembly denominators. The [declaration report](.local/dmm/recovery/declarations.json) records **41,431** named fields (`75.50%`) and **65,392** fully named signatures (`79.25%`), including 64,654 direct matches and 738 additional signatures from inference. [Evidence](.local/dmm/recovery/field_evidence.csv) from all-assembly enums and auto-properties, compiler-generated `<>4__this` closure/state-machine references, `<>1__state`, `'closure cache'`, `'closure display'`, `'async builder'`, `'closure delegate'` (`<>9__*` matched against non-generic `MulticastDelegate.Invoke`), unique member-matching `'property field'`, `'ctor param field'`, `'method param field'`, `'getter field'`, and `'self field'` rules guarded by non-generic `byval_owner`, IL2CPP events, defaults, top-level plus nested serialized layouts, and the Pass 9 runtime-verified IL2CPP v31 `'byval field span'` / `'byval param span'` pass (`6,834` corroborations, `0` disagreements, `0` non-byval returns, `0` field/param overlap, `0` generic owners in `[25061, 58656]`) yielded **10,807** inferred type indices (`+3,965` over Pass 7, `+3,206` named fields, `+27` signatures; 26 excluded-only indices withheld by guard), `0` ambiguous indices, and `0` excluded-type leaks in `field_evidence.csv` or `declarations.txt`. All 6,842 Pass 7 accepted indices were preserved unchanged. A tilde marks inference. Unresolved indices remain visible as `Type#` values.

### State access and defaults

[recover_gameplay.py](recover_gameplay.py) matches each property to its compiler-generated backing field and requires the same compiler attribute on every accessor. It checks method ownership, special-name flags, instance scope, argument counts and getter/setter type agreement. The raw v31 field and return indices differ on this build. The extractor infers field variants from consecutive field indices following a byval or return index, stopping at gaps or new type or return indices. It requires that inferred index to match the getter. This grouping remains an inference.

Case-insensitive filters exclude SDK, HTTP, security, authentication and cryptography owners and sensitive property names, property types, constant names and string values. Two integer state IDs qualify despite their names, `TutorialSelectCharacterState.kConnection` and `BattleResultState.kFriendRequestExec`.

The [C# reconstruction](.local/dmm/recovery/gameplay/Accessors.cs) has 2,344 getters and 2,054 setters across 865 types. These include 64 properties on BattleCharacterParameter, 16 on BattleCommandData and 5 on BattleCharaLockOnParam. Of the 4,398 accessors, 1,395 use concrete scalar or string types and 3,003 use generic placeholders. The 5.33% measures declaration tokens only. Each [property record](.local/dmm/recovery/gameplay/accessors.csv) links the reconstruction to the original metadata tokens.

[Build verification](.local/dmm/recovery/gameplay/verified.json) covers this isolated assembly only. The harness checks reads, writes, reset and isolation across two instances. It does not reproduce constructors, original access restrictions or virtual dispatch. Running the DLL without arguments still exercises each property, but [CheckAccessors.cs.in](recovery_templates/CheckAccessors.cs.in) compares totals only when supplied both expected counts. The build script passes both.

The [2,525 stored defaults](.local/dmm/recovery/gameplay/constants.csv) comprise 595 numeric values (including Boolean and Char) and 1,930 strings. The gameplay domain accounts for 209 numeric values, including BattleCharacter.kBattleMaxOrderPosition (1000) and BattleCharaWeaknessParam.kMaxLvLimit (8). Of these, 197 match the `k[A-Z]` convention, including all 196 legacy entries and one Char. Their arithmetic, ordering and runtime application still require independent verification.

### Media and UI

The [catalog-checked summary](.local/dmm/recovery/media_ui_summary.json) covers 27 static bundles, including font, shader, text and animation descriptors. The [atlas index](.local/dmm/recovery/atlases.sqlite3) contains 104,433 sprites and 6,029 texture records across 6,029 atlas bundles. These are sprite geometry and texture metadata. The scan found no separate Unity `SpriteAtlas` objects.

The [UI index](.local/dmm/recovery/ui_programs.sqlite3) covers 3,426 controller bundles, 22,754 clips, 32,119 events, 22,843 states and 32,623 transitions. Its 7,376 controllers plus 6,821 battle controllers account for **14,197 / 14,197 catalog AnimatorControllers**. All three controllers in the static scan overlap this set and count once by bundle and path ID. This excludes base player files and establishes serialized program coverage only. Rendering, curve evaluation and runtime dispatch remain unverified.

**Prefab decoding (`recover_prefabs.py`).** The [prefab database](.local/dmm/recovery/prefabs.sqlite3), [callback crosswalk](.local/dmm/recovery/prefab_callbacks.csv) (`21,895` grouped rows), and [summary](.local/dmm/recovery/prefab_summary.json) decode **161,963 / 161,963 (100%)** target MonoBehaviours across 11,105 `prefabs/` bundles (`148,572` `Assembly-CSharp` components with `fields_zlib` stored, plus `13,391` UI-Event components with `fields_zlib = NULL`; `0` header-only, `0` missing layouts, `0` unverified hashes, `0` errors). All `60,581` `Modules.GameText.Components.GameTextSetter` instances are preserved verbatim without decryption, and `ButtonEx` accounts for `22,609` components / `44,256` persistent click calls. Across `61,157` persistent `UnityEvent` calls, **`56,091` (91.72%)** matched a target or base-class declaration (`52,449` direct + `3,642` inherited), `4,915` had null or unresolved targets, and `151` non-null targets did not match.

**UI controller tracing (`ui_trace.py`).** Without importing `UnityPy`, the [UI callback crosswalk](.local/dmm/recovery/ui_callbacks.csv) and [trace summary](.local/dmm/recovery/ui_trace_summary.json) verify all 3 static controller overlaps and match **`31,967 / 32,100` (99.59%)** non-empty UI `AnimationEvent` calls (`167` distinct methods) to same-bundle scripts (`31,793` direct + `174` inherited-only; `133` global-only C# declarations, `0` unmatched). Deterministic single-pass auditing across all 7,376 UI controllers traced `5,773` default entries and `1,881` trigger paths (`7,004` dispatched calls), classifying `3,031` unsupported attempts across 16 explicit reasons (led by `767` zero-length clips, `721` delayed/blended triggers, `647` relative/offset exits, `342` unconditional `AnyState` transitions, and `325` nonstandard exit times) with `0` errors. Callback name matches establish declaration candidates only, not runtime invocation.

**Base player assets (`recover_base_assets.py`).** The [base asset database](.local/dmm/recovery/base_assets.sqlite3), [callback crosswalk](.local/dmm/recovery/base_callbacks.csv), and [summary](.local/dmm/recovery/base_assets_summary.json) index **75** allowlisted base files (`globalgamemanagers`, `globalgamemanagers.assets`, `resources.assets`, `sharedassets0..69.assets`, `RuntimeInitializeOnLoads.json`, `ScriptingAssemblies.json`), covering `90,477` Unity objects, `4,697` MonoScripts (excluding `1,154` matching `EXCLUDED`/`SENSITIVE` filters), `9` runtime initializers, and `111` scripting assemblies. Across `25,480` MonoBehaviours (`4,463` non-excluded `Assembly-CSharp`), **`25,335` (99.43%)** decoded with verified layouts (`4,368 / 4,463`, `97.87%` `Assembly-CSharp`; `36` header only, `89` missing layout, `17` unverified hash, `3` excluded without storing fields or events), and **`3,514 / 3,962` (88.69%)** persistent `UnityEvent` calls matched a target or base-class declaration (`3,427` direct + `87` inherited-only, `443` null targets distinguished by `target_is_null`, `5` unmatched: `SettingMenuController.OnChangeLowFpsToggle` ×4 and `PreparationController.BackBribe` ×1). The index also records `233` base AnimatorControllers (`898` parameters, `1,281` states, `1,943` transitions), `918` clips, `1,302` animation events, `3,322` sprites, `725` textures, and `27` shaders with `0` errors. `google-services-desktop.json` and `UnityServicesProjectConfiguration.json` are excluded and never opened; zero pixels are exported, and opaque `GameTextSetter` strings are preserved verbatim.

**Base player AnimatorController tracing (`base_trace.py`).** Without importing `UnityPy`, the [base animation callback crosswalk](.local/dmm/recovery/base_anim_callbacks.csv) (`184` grouped rows across `141` distinct methods) and [base trace summary](.local/dmm/recovery/base_trace_summary.json) verify `base_assets.sqlite3` against the pinned catalog, metadata, and version before auditing all **233 / 233** base AnimatorControllers across `25` player files (`918` clips, `1,302` non-empty `AnimationEvent` calls). All **`1,302 / 1,302` (100%)** calls matched `Assembly-CSharp` declarations globally (`733` same-file direct, `0` inherited-only, `569` global-only, `0` unmatched). Deterministic single-pass tracing executed `169` default entries and `673` trigger paths (`1,963` dispatched calls, `413` automatic exits, `43` conditional exits, `731` `AnyState` edges), classifying `122` unsupported attempts across 8 explicit reasons (`64` zero-length clips, `20` multiple exits, `12` relative/offset exits, `11` delayed/blended triggers, `7` nonstandard exit times, `4` non-trigger conditions, `2` ambiguous entry selectors, `2` complex conditional exits) with `0` errors. Together with the `14,197` catalog controllers, **`14,430 / 14,430`** AnimatorControllers are indexed and traced.

**Exhaustive `images/` audit & semantic bundle manifest (`recover_images_and_manifest.py`).** The [images and manifest database](.local/dmm/recovery/images_and_manifest.sqlite3), [manifest CSV](.local/dmm/recovery/bundle_manifest.csv), and [summary](.local/dmm/recovery/images_manifest_summary.json) verify every `images/` bundle digest and `UnityFS` header across all **33,959 / 33,959 (100%)** `images/` bundles with zero pixel decoding (`obj.image` is never called). The audit records **61,385** `Sprite` geometries across `33,944` bundles and **34,339** header-only `Texture2D` descriptors across `33,957` bundles (`0` parity mismatches against `assets.sqlite3`), plus `4,858` `MonoBehaviour` objects across `11` bundles with **`0` `Assembly-CSharp` scripts** in `images/`. Across all **57,040 / 57,040 (100%)** catalog bundles, deterministic master-DB joins link **29,918** bundles (`52.45%`) via **35,338** verified entity links (leaving unmatched bundles `NULL`, never guessed), match `535` code-literal asset paths, and record honest `audited_by` coverage across all 10 bundle categories with `0` anomalies and `0` errors.

**Audio & video container audit (`recover_audio_video.py`).** The [audio/video database](.local/dmm/recovery/audio_video.sqlite3), [crosswalk](.local/dmm/recovery/audio_crosswalk.csv), and [summary](.local/dmm/recovery/audio_video_summary.json) audit all **2,865 / 2,865 (100%)** `sounds/` UnityFS bundles (`520` BGM, `10` SE, `2,335` voice), all **66** `StreamingAssets/Sound/` files (including `sound.acf`: `15` nested tables, `62` nested rows), and **`StreamingAssets/op_h.usm`** (`87,634,784` bytes, `10,416` chunks, 32-byte aligned, VP9 `1600×900` `4,059` frames at `30000/1001` fps + HCA `48,000` Hz stereo, `6,497,040` samples / `135.355` s, `ciph=0`). Across `1,471` sheets (`1,438` bundle + `33` streaming) and `17,673` cues, all **`19,472 / 19,472` (100%)** waveform headers are unencrypted HCA (`ciph=0`, `0` encrypted, `0` other; `1` orphan bundle anomaly: `sounds/voice/battle/261/26_.awb`). Master-DB audio crosswalk matched **`665 / 667` (99.70%)** distinct `(table, column, name)` references (**`468 / 469`** unique audio names; `bgm`: `419/421`, `se`: `238/238`, `voice`: `8/8`; only `bgm_taizai_battle` is missing across `m_stage.bgm` and `m_stage.boss_bgm`). All `CRID` filenames are stripped to basenames only with cross-platform path and local-username guards run over every SQLite table, CSV, and JSON output; zero audio/video payloads are extracted, no `ffmpeg` is invoked, and no HCA keys are touched.

**Unified UI wiring & `GameTextSetter` audit (`recover_ui_wiring.py`).** Without importing `UnityPy`, the [wiring database](.local/dmm/recovery/ui_wiring.sqlite3), [controller graph CSV](.local/dmm/recovery/controller_graph.csv) (`3,008` retained rows across `14` source and `814` target classes; `40` rows / `411` calls filtered), and [summary](.local/dmm/recovery/ui_wiring_summary.json) unify all **339,408** decoded components across scenes (`152,110`), prefabs (`161,963`), and base player files (`25,335`). Across **89,066** persistent `UnityEvent` calls, **`81,392` (91.38%)** matched a target or base-class declaration (`77,390` direct + `4,002` inherited-only, `7,470` null targets, `204` unmatched non-null; `87,314` edges stored, `1,752` excluded/sensitive edges filtered). All `3` animation callback crosswalks verify **`14,430 / 14,430`** AnimatorControllers and **`428,882`** serialized `AnimationEvent` records (`1` method filtered). Scene `links` totals `174,782` edges (`68,242` local / `106,540` external; `23,947` event / `150,835` object ref) across `1,222` distinct classes in the union (`992` single-domain, `230` shared across two or more domains, `75` in all three). All **`71,926`** `Modules.GameText.Components.GameTextSetter` components (`9,824` scene + `60,581` prefab + `1,521` base) were audited verbatim using integer presence flags only — never storing `content` or raw `textGuid` strings — finding `30` non-empty `textGuid`s, `15` non-empty `content`s (all in prefabs), and `0` overlaps with the `13` master `gt_*` rows (`64,813` components stored, `7,113` components across `332` distinct containers filtered).

**Typed API/DTO catalog, endpoint crosswalk & compiled C# `Protocol.dll` (`recover_api_catalog.py`, `recover_protocol.py`).** Without importing `UnityPy`, the [API catalog database](.local/dmm/recovery/api_catalog.sqlite3), [endpoint CSV](.local/dmm/recovery/api_endpoints.csv), and [summary](.local/dmm/recovery/api_catalog_summary.json) pin Pass 9 declarations and filter `EXCLUDED`/`SENSITIVE` entries (`1,509` of `1,530` API types, `98` of `101` player-state types). Accepted Pass 9 inferences type **`4,335 / 5,585` (77.62%)** API fields and **`764 / 846` (90.31%)** player-state fields (`329` request, `492` response, `359` connection types; `286` paired stems, `237` request-response stems). Recognizing `Request.*Request` / `Request.*Connection` / `Response.*Response` and deterministic `Connect*` prefixes links **`147 / 341` (43.11%)** gameplay endpoints (`147` `linked_dto`, `194` `literal_only`; `58` non-gameplay: `30` `non_route`, `20` `debug`, `8` `excluded` — sensitive literals never persisted). Against the `50` `t_*` tables parsed from `offline_server/schema.sql`, `46 / 753` delta/table-named occurrences (`20 / 163` distinct names) match exact save tables, **`202 / 753`** (`60 / 163` distinct: `46` exact + `92` plural + `64` `_id`/`_ids` refs) map under normalized table matching, `278` are `update_t_data` `CommonResponse` wrappers, and `273` remain unmapped. Building on those databases without importing `UnityPy`, `recover_protocol.py` generates and compiles `.NET 6` [Protocol.dll](.local/dmm/recovery/protocol/Protocol.dll) ([verified.json](.local/dmm/recovery/protocol/verified.json), `TreatWarningsAsErrors=true`, `0` warnings) across **`1,322`** DTO classes (`1,224` API + `97` player-state + `1` `SyncDefineData`; `286` compiler-generated skipped) and **`6,728`** properties (**`5,259` typed**: `3,871` scalar/string + `958` sibling DTO refs + `430` strongly-typed `T[]` arrays promoted from Pass 10 `recover_collections.py`; `1,469` opaque `JsonElement?`; `1,063` `SyncDefineData` fields emitted — `1,062` typed incl. `10` `int[]` and `3` `ulong[]`, `15` redacted + `6` extra privacy-filtered omitted, and `0` runtime values fabricated), passing full `System.Text.Json` round-trip verification on all `1,322` classes and all `6,728` properties (non-null deterministic scalar/string/DateTime values, `958` non-null recursive sibling DTO instances, `430` populated `T[]` arrays, `1,469` non-null opaque `JsonElement` payloads, and all `6,728` `[JsonPropertyName]` keys checked).

**Serialized collection element-type recovery (`recover_collections.py`).** Without importing `UnityPy`, the [collections database](.local/dmm/recovery/collections.sqlite3), [element CSV](.local/dmm/recovery/collection_elements.csv), and [summary](.local/dmm/recovery/collections_summary.json) scan all `1,535` TypeTree layouts without mutating `declarations.txt` (leaving `T[]` vs `List<T>` unguessed in declarations). Across `520` observed unresolved `< 25061` collection indices, **`484`** resolve unambiguously (`0` ambiguous, `17` unmapped, `0` `UInt8`, `19` privacy-filtered), covering `1,349` `Assembly-CSharp`, `386` API, `41` player-state, and `13` `SyncDefineData` fields (`1,083 / 1,084` = `99.91%` total `SyncDefineData` fields typed with layout evidence; `1,789` field uses stored, `101` privacy-filtered).

**Full 13,893-prefab Unity object-graph reconstruction & streaming C# `PrefabGraph.dll` (`recover_prefab_graph.py`).** Scanning all `13,893` `prefabs/` bundles pinned against `assets.sqlite3` and `prefabs.sqlite3`, the [prefab graph database](.local/dmm/recovery/prefab_graph.sqlite3), [hierarchy CSV](.local/dmm/recovery/prefab_hierarchy_summary.csv), and [summary](.local/dmm/recovery/prefab_graph_summary.json) decode all **`12,014,002`** objects across `32` Unity classes: **`2,866,855`** `GameObject`s in exact 1-to-1 bijection with **`886,167`** `Transform`s + **`1,980,688`** `RectTransform`s across **`13,918`** roots (max depth `343`; `6` zero-GO bundles, `25` multi-root bundles, `0` empty names), **`8,586,483`** attached components, **`1,399,614`** `MonoBehaviour`s (`161,963` target components verified 1-to-1 against `prefabs.sqlite3`), and **`1,195,029`** UI nodes (`670,202` `Canvas`, `501,524` `CanvasGroup`, `0` `Camera`, `23,303` `Animator`), with `0` read/hierarchy/cycle/backref/parity errors (`1,163` GO names and `651` bundle paths redacted). `.NET 6` [PrefabGraph.dll](.local/dmm/recovery/prefab_graph/PrefabGraph.dll) ([verified.json](.local/dmm/recovery/prefab_graph/verified.json), `0` warnings) streams all `13,893` bundles and verifies a byte-for-byte binary round-trip of **`291,421,643`** bytes.

**Pure C# CRIWARE container & stream runtime (`recover_audio_runtime.py`).** Without importing `UnityPy`, invoking `ffmpeg`, or extracting media bytes, `recover_audio_runtime.py` compiles a self-contained clean-room `.NET 6` CRIWARE reader (`CriFormats.cs` → [AudioVideoRuntime.dll](.local/dmm/recovery/audio_runtime/AudioVideoRuntime.dll), [verified.json](.local/dmm/recovery/audio_runtime/verified.json), [summary](.local/dmm/recovery/audio_runtime_summary.json), reproducible build, `0` warnings) covering `@UTF`, `ACF`, `ACB`/`AFS2` `AWB`, `HCA` headers (rejecting any `ciph != 0`), and chunked `USM` streaming. Running directly against local `StreamingAssets` achieves **`0` parity mismatches** against `audio_video.sqlite3`: `15` nested ACF tables / `62` rows, `33` streaming sheets / `705` cues / `708` `plain_hca` waveforms (`0` `protected_hca`), and `op_h.usm` (`87,634,784` bytes, `10,416` aligned chunks, `3` streams, `9` chunk groups, `ciph == 0`).

**Full 70-scene Unity object-graph reconstruction & compiled C# `SceneGraph.dll` (`recover_scene_graph.py`).** Reading all 70 scenes (`level0`..`level69`) pinned against `scenes.sqlite3` digests, the [scene graph database](.local/dmm/recovery/scene_graph.sqlite3), [hierarchy CSV](.local/dmm/recovery/scene_hierarchy_summary.csv), and [summary](.local/dmm/recovery/scene_graph_summary.json) decode all **`455,288`** objects across all `21` Unity classes: **`102,749`** `GameObject`s in exact 1-to-1 bijection with **`950`** `Transform`s + **`101,799`** `RectTransform`s across **`281`** roots (max depth `18`), **`352,539`** components/settings (including all `152,676` `MonoBehaviour`s verified 1-to-1 against `scenes.sqlite3`, `152,110` decoded), **`5,098`** UI/scene nodes (`2,344` `Canvas`, `249` `CanvasGroup`, `68` `Camera`, `2,437` `Animator`), and `348` external references (`0` read, parent-child, cycle, component-backref, or parity errors; `87` GameObject names, `6` MonoBehaviour classes, and `1` scene path redacted for privacy). `.NET 6` [SceneGraph.dll](.local/dmm/recovery/scene_graph/SceneGraph.dll) ([verified.json](.local/dmm/recovery/scene_graph/verified.json), `0` warnings) loads all 70 reconstructed scenes, validates parent-child links, acyclicity, root counts, and component bijections, and verifies a byte-for-byte binary round-trip of **`46,879,184`** bytes.

**`ResourcePath` template & bundle-to-code crosswalk (`recover_resource_paths.py`).** Without importing `UnityPy`, the [resource paths database](.local/dmm/recovery/resource_paths.sqlite3), [coverage CSV](.local/dmm/recovery/resource_path_coverage.csv), and [summary](.local/dmm/recovery/resource_paths_summary.json) compile all **`824`** path templates from `gameplay/constants.csv` (`823` `ResourcePath` + `1` other; `647` literal, `177` parameterized; `0` filtered) into a prefix-indexed matcher that matches **`20,880 / 57,040`** catalog bundles (`569` active templates, `21,197` match rows) in `0.55s`, attributing **`+5,854`** bundles previously unlinked in Pass 7 (`2,537` `images`, `2,002` `prefabs`, `1,304` `atlas`, `10` `sounds`, `1` `text`) to reach **`35,772 / 57,040` (62.71%)** combined attributed bundles, plus `4,282` conservative master-DB entity links (`3,766` `m_character` + `516` `m_memory`).

**`SyncDefineData`, enum crosswalk & unresolved master links (`recover_semantics.py`).** Without importing `UnityPy`, the [semantics database](.local/dmm/recovery/semantics.sqlite3), [SyncDefineData audit CSV](.local/dmm/recovery/sync_define_audit.csv), [enum crosswalk CSV](.local/dmm/recovery/enum_db_crosswalk.csv), [unresolved links CSV](.local/dmm/recovery/unresolved_links_audit.csv), and [summary](.local/dmm/recovery/semantics_summary.json) type **`1,070 / 1,084` (98.71%)** `Defines.SyncConstDefineData.SyncDefineData` fields from Pass 9 declarations (extended to **`1,083 / 1,084` (99.91%)** via Pass 10 `recover_collections.py`) across `106` prefix families (`1,084 / 1,084` matched to placeholder keys in `offline_server/data/sync_define_defaults.json`, `15` names redacted across `6` families, **`0` runtime values known or fabricated**). Scanning `1,110` integer columns across `261` populated master tables against `504` audited game enums (of `621` populated, excluding third-party namespaces and scoping nested `Master*Data` enums to their owner table) yields `78` strict name-matched pairs across `56` unique `(table, column)` pairs (`51` exact subsets, `22` supersets with extra DB codes, `5` disjoint). Across all `581` `unresolved_links` (and `227` `relationships`), **`527` (90.71%)** match `m_towerenemy.id` via the two enemy relationships (`m_enemyleaderskill` and `m_enemyaicommand`), leaving `54` honest master orphans (including three `missing_id = 1` rows with no matching master target, and `0` `missing_id <= 0` sentinel rows). All `2,525` gameplay constants are cross-checked by family.

### Battle control flow

[battle_programs.py](battle_programs.py) reads 6,760 local character and command bundles after checking their digests against the asset index. The [battle database](.local/dmm/recovery/battle_programs.sqlite3) holds 6,821 controllers, 41,287 clips and 395,461 serialized events. [battle_trace.py](battle_trace.py) interprets the serialized trigger, state, clip and exit records. It dispatches callbacks to a text trace for one pass through a clip. It neither executes the callback bodies nor renders or plays media.

The [audit](.local/dmm/recovery/battle_trace_summary.json) ran 32,647 character trigger paths and 5,718 command default entries. It recorded 17,282 automatic exits and checked 1,826 conditional exits both with and without their trigger. The audit supplies an explicit prior-state exit boundary for delayed entries. A fixed blend duration is reported without simulating overlap. It skips eight command base and sample bundles with multiple controllers. The 393,374 dispatched calls count visits, which can repeat or omit serialized records. Blank method names are skipped.

The [callback crosswalk](.local/dmm/recovery/battle_callbacks.csv) found a unique method name on the expected controller class for 395,342 event records. This does not prove receiver identity. The [command candidates](.local/dmm/recovery/command_candidates.csv) use the nonzero resource ID or else the command ID. This finds front-facing bundles for 5,709 of 5,715 commands. For 332 of these, a distinct command-ID resource also exists. Runtime selection between alternatives remains unknown.

For character 58 the sword trigger enters front_sword_atk, calls AttackEffectPlay at frame 45, calls FinishAnimation at frame 105 and exits to front_wait. The lift trigger calls TargetLiftUp at frame 50 and exits to back_lift_wait. Command 200045 schedules five target-specific damage display calls at frame 400. These events establish presentation timing only. They do not establish five damage rolls, a damage formula or an enemy targeting policy.

Run the following after the baseline commands below. The bundle scan takes several minutes. Subsequent trace queries read the local database directly.

~~~powershell
$py = '.\.local\venv\Scripts\python.exe'
& $py recover_gameplay.py
& $py battle_programs.py --workers 5
& $py battle_trace.py --audit
& $py recovery_progress.py
& $py battle_trace.py prefabs/characters/58 front_sword_atk
& $py battle_trace.py prefabs/characters/58 back_lift_while --at-exit --follow back_lift_while_feed_out
& $py battle_trace.py prefabs/effect/command/front/command200045
& $py -m unittest test_gameplay_recovery
dotnet .local/dmm/recovery/gameplay/Gameplay.dll
~~~

### What is readable

- [Asset index](.local/dmm/recovery/assets.sqlite3) contains counts by object kind for 12,330,282 objects, dimensions and format IDs for 212,497 texture entries, 1,535 distinct layout hashes and a script binding view. A parsed object table does not establish successful pixel decoding, animation playback or equivalent execution. The 12 incomplete bindings contain null script references.
- 11,376 bundles have identified game-script bindings, or 19.94% of all bundles. Many other bundles contain only media or standard components. The join establishes a name and layout match. Executable code lives outside these bundles.
- [Scene index](.local/dmm/recovery/scenes.sqlite3) covers all 70 scenes. The decoder uses a matching Unity serialization hash from the asset index, script registry and scene object. It also checks the owner and script pointers. Of the other 566 components, 107 have only a verified 32-byte header and 459 still lack layouts. The database stores 174,782 references including event calls. Read a decoded component with `json.loads(zlib.decompress(fields_zlib))`.
- [Callbacks](.local/dmm/recovery/callbacks.csv) groups serialized events by scene, source, event, target and method with both `direct_declarations` and base-class `inherited_declarations`. Name matches leave overloads, runtime listeners, enabled states and actual invocation unverified.
- [Readable declarations](.local/dmm/recovery/declarations.txt) list 10,989 types and 73,079 methods. The existing extractor's exclusions for selected third-party, protection and payment namespaces still apply. The percentages use the full assembly denominators, including excluded entries. A tilde marks inferred field and signature types (`41,431` named fields, `10,807` inferred indices, `0` ambiguous, `0` excluded leaks). [Evidence](.local/dmm/recovery/field_evidence.csv) comes from all-assembly enums and auto-properties, compiler-generated `<>4__this` closure/state-machine references, `<>1__state`, `'closure cache'`, `'closure display'`, `'async builder'`, `'closure delegate'`, unique member-matching `'property field'` / `'ctor param field'` / `'method param field'` / `'getter field'` / `'self field'` rules, IL2CPP events, adjacent default records, unanimous parameter defaults, unambiguous top-level plus nested serialized layout types, and the verified IL2CPP v31 `'byval field span'` / `'byval param span'` pass. Ambiguous candidates (`UInt8`, `vector` containers, conflicting indices) stay unresolved. A declaration gives the method's shape, with no executable logic.
- [C# models](.local/dmm/recovery/csharp/Models.cs) and [enums](.local/dmm/recovery/csharp/Enums.cs) compile into a local [test assembly](.local/dmm/recovery/csharp/Recovery.dll). The 271 classes cover 263 distinct top-level storage layouts and eight nested types. Two tables share one layout. All 622 enum declarations compiled. Storage widths and arrays follow the serialized representation, which can differ from managed field types.
- The [verification log](.local/dmm/recovery/csharp/verified.json) covers 261 populated lists and three empty lists. Three of the 267 master bundles have no DataList. The new readers and writers reproduced 165,878,580 bytes across 1,444,743 rows, including row counts and padding. This excludes container headers and 13 separate game-text rows. These readers are independently generated code. The game executable and gameplay methods have not been rebuilt.
- Separately, [battle_calibration.py](battle_calibration.py) and [calibration_observations.json](.local/dmm/reports/calibration_observations.json) provide a clean-room workbench comparing candidate damage and Tower formulas against manually observed live battles with strict provenance separation (`observed`, `db_confirmed`, `jp_wiki_documented`, `inferred`). This workbench leaves `client/battle_sim.js` untouched and receives **zero** native execution or native rebuild credit.

## Recovery estimates

Pass 9 reached **78.54%** on Track A and **15.39%** on Track C2. Pass 10 reached **79.07%** on Track A (+0.53 percentage points) and **19.69%** on Track C2 (+4.30 percentage points) via `PrefabGraph.dll` across all 13,893 prefabs, clean-room C# `AudioVideoRuntime.dll`, and 430 strongly-typed `T[]` arrays in `Protocol.dll`, with verified original native method bodies still at **0 / 82,515 (0%)**. The [audit](progress_and_recomp_audit.md) gives the weights, baseline, changes and remaining blockers.

## Reproduce

Use the project virtual environment with UnityPy 1.25.4, the local .NET 6 SDK and the matching DMM installation. First generate the baseline files listed in [the DMM guide](DMM_REVERSE_ENGINEERING.md#8-reproducible-commands--generated-local-artifacts). The asset and media scans read several GB and can take several minutes.

~~~powershell
$py = '.\.local\venv\Scripts\python.exe'
& $py asset_index.py --workers 5
& $py recover_models.py
& $py recover_declarations.py
& $py recover_scenes.py
& $py recover_scene_graph.py
& $py recover_gameplay.py
& $py recover_media_and_ui.py --workers 5
& $py recover_base_assets.py
& $py recover_audio_video.py --workers 5
& $py recover_audio_runtime.py
& $py recover_prefabs.py --workers 5
& $py recover_prefab_graph.py --workers 5
& $py recover_images_and_manifest.py --workers 5
& $py recover_resource_paths.py
& $py battle_programs.py --workers 5
& $py battle_trace.py --audit
& $py ui_trace.py --audit
& $py base_trace.py --audit
& $py recover_api_catalog.py
& $py recover_semantics.py
& $py recover_collections.py
& $py recover_protocol.py
& $py recover_ui_wiring.py
& $py recovery_progress.py
& $py check_progress.py
& $py battle_calibration.py --report
& $py -m unittest test_recovery test_declarations_pass7 test_declarations_pass9 test_dmm test_gameplay_recovery test_native_ranges test_media_recovery test_base_assets test_base_trace test_audio_video test_audio_runtime test_images_manifest test_resource_paths test_ui_trace test_prefab_recovery test_prefab_graph test_scene_graph test_api_catalog test_semantics test_collections test_protocol test_ui_wiring test_battle_calibration
~~~

Generated data stays in the ignored `.local/dmm/recovery/` folder. Run `recover_models.py` to rebuild and verify the C# assembly. It stages raw payloads in a temporary directory, checks the baseline hashes, compiles locally, runs the checks and removes temporary payloads. The published assembly alone lacks those inputs. The progress script refreshes the measured counts and callbacks for this build. Reassess the weighted estimates manually when the scope changes.
