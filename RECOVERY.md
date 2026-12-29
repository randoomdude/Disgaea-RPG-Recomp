# DMM 4.6.4 recovery progress

Snapshot from December 28, 2026. Counts refer to the local Windows build. The bundle denominator excludes the base player files and duplicate Android assets. The [previous audit](.local/dmm/reports/progress_and_recomp_audit.md) predates the custom client and this pass. [Measured counts](.local/dmm/recovery/progress.json) are separate from estimates of overall work.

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
| Assembly-CSharp methods with named return and parameter types in the readable export | 64,695 / 82,515 | 78.40% |
| Assembly-CSharp fields with an inferred type name | 30,185 / 54,874 | 55.01% |
| Master DataList payloads rebuilt and round-tripped through C# | 264 / 264 | 100% |
| Reconstructed automatic accessors relative to Assembly-CSharp method declarations | 2,413 / 82,515 | 2.92% |
| Original method bodies recovered or recompiled, relative to all Assembly-CSharp declarations | 0 / 82,515 | 0% |

## Executable gameplay investigation

### Original native code

**No original gameplay body has been verified.** The [native audit](.local/dmm/recovery/native/audit.json) and [range index](.local/dmm/recovery/native/native.sqlite3) cover the installed DMM GameAssembly.dll and the arm64-v8a libil2cpp.so in the archived 4.6.4 XAPK. The audit checks both digests before parsing. It reads the files offline without loading either library.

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

### Earlier metadata and serialized program pass

The DMM and Android files examined here did not yield a verified mapping from native instructions to managed gameplay methods. The work below uses stock DMM metadata and serialized Unity programs. It leaves the game, local saves and custom simulator unchanged. The 2.92% measures the number of accessor tokens covered, with no implication about the fraction of logic, execution time or native code size.

### State access

[recover_gameplay.py](recover_gameplay.py) matches each property to its compiler-generated backing field and requires the same compiler attribute on every accessor. It checks method ownership, special-name flags, instance scope, argument counts and getter/setter type agreement. It skips static, abstract, ambiguous and unmarked implementations. The domain filter includes gameplay UI and excludes selected platform, account and third-party namespaces.

The [C# reconstruction](.local/dmm/recovery/gameplay/Accessors.cs) has 1,294 getters and 1,119 setters across 450 types. These include 64 properties on BattleCharacterParameter and 16 on BattleCommandData. Of the 2,413 accessors, 758 use concrete scalar or string types. The remaining 1,655 use generic placeholders. The test harness exposes storage and normalizes visibility to check reads, writes, reset and isolation across two instances. It does not reproduce constructors, original access restrictions or virtual dispatch. Each [property record](.local/dmm/recovery/gameplay/accessors.csv) links the reconstruction to the original metadata tokens. [Build verification](.local/dmm/recovery/gameplay/verified.json) covers this isolated assembly only.

The [196 numeric defaults](.local/dmm/recovery/gameplay/constants.csv) include BattleCharacter.kBattleMaxOrderPosition (1000), BattleCharaWeaknessParam.kMaxLvLimit (8), and BattleCharaLockOnParam.kBaseCrt (50) and kMinimumCrt (5). These are stored values. Their arithmetic, ordering and exact runtime application still require independent verification.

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
- [Callbacks](.local/dmm/recovery/callbacks.csv) groups serialized events by scene, source, event, target and method. Name matches leave overloads, runtime listeners, enabled states and inherited methods unverified.
- [Readable declarations](.local/dmm/recovery/declarations.txt) list 10,989 types and 73,079 methods. The existing extractor's exclusions for selected third-party, protection and payment namespaces still apply. The percentages use the full assembly denominators, including excluded entries. A tilde marks inferred field types. [Evidence](.local/dmm/recovery/field_evidence.csv) comes from backing properties, enums, default records and serialized pointers. Ambiguous candidates stay unresolved. A declaration gives the method's shape, with no executable logic.
- [C# models](.local/dmm/recovery/csharp/Models.cs) and [enums](.local/dmm/recovery/csharp/Enums.cs) compile into a local [test assembly](.local/dmm/recovery/csharp/Recovery.dll). The 271 classes cover 263 distinct top-level storage layouts and eight nested types. Two tables share one layout. All 622 enum declarations compiled. Storage widths and arrays follow the serialized representation, which can differ from managed field types.
- The [verification log](.local/dmm/recovery/csharp/verified.json) covers 261 populated lists and three empty lists. Three of the 267 master bundles have no DataList. The new readers and writers reproduced 165,878,580 bytes across 1,444,743 rows, including row counts and padding. This excludes container headers and 13 separate game-text rows. These readers are independently generated code. The game executable and gameplay methods have not been rebuilt.

## Estimates using the previous audit weights

These estimates are judgment calls for comparing milestones. They do not measure elapsed effort, remaining time or the fraction of a game executable produced.

| Track | Earlier | Updated | Basis |
|---|---:|---:|---|
| Files and assets understood (A) | 58.47% | 68.29% | Full inventory, scene field recovery, asset links, named field types and the earlier local audio work |
| Readiness for a native rebuild (C2) | 9.23% | 9.87% | Typed storage models now compile and reproduce the original rows. Original method bodies remain at zero. |

For reproducibility, let `s = 152110 / 152676` and `f = 30185 / 54874`. Keep all prior scores except the following. Weights are points out of 100.

| Prior item | Weight | Old fraction | Revised fraction and rationale |
|---|---:|---:|---|
| A3.3c | 5.50 | .05 | .85 × s for decoded fields and links, reserving runtime wiring |
| A4.4d | 5.75 | .10 | .25 for prefab object and script indexing, with animation reconstruction outstanding |
| A4.4e | 4.60 | .28 | .70 for the custom client's tested local audio parsing and playback pipeline, with video and exhaustive verification outstanding |
| A4.4f | 2.30 | .02 | .85 for all bundle object tables and texture metadata, leaving individual media details |
| A5.5a | 6.66 | .70 | .70 + .20 × f for inferred fields, leaving generic and signature gaps |
| C2.1 | 5.00 | .90 | .90 + .05 × f for improved declaration coverage |
| C2.3 | 5.00 | .85 | .95 for the compiled master data round trip, leaving text and runtime constants |

The custom browser client, simulated battle logic and Python audio bridge receive no native execution credit. The method count is a declaration denominator. Some declarations may be abstract or share an implementation. There is no verified count of unique native functions.

## Reproduce

Use the project virtual environment with UnityPy 1.25.4, the local .NET 6 SDK and the matching DMM installation. First generate the baseline files listed in [the DMM guide](DMM_REVERSE_ENGINEERING.md#8-reproducible-commands--generated-local-artifacts). The first step below reads about 10 GB and can take several minutes.

~~~powershell
$py = '.\.local\venv\Scripts\python.exe'
& $py asset_index.py --workers 5
& $py recover_models.py
& $py recover_declarations.py
& $py recover_scenes.py
& $py recovery_progress.py
& $py -m unittest test_recovery test_dmm
~~~

Generated data stays in the ignored `.local/dmm/recovery/` folder. Run `recover_models.py` to rebuild and verify the C# assembly. It stages raw payloads in a temporary directory, checks the baseline hashes, compiles locally, runs the checks and removes temporary payloads. The published assembly alone lacks those inputs. The progress script refreshes the measured counts and callbacks for this build. Reassess the weighted estimates manually when the scope changes.
