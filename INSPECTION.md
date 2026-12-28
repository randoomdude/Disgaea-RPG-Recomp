# Disgaea RPG JP 4.6.4 inspection

Read-only inspection of LDPlayer 11 instance 0 on 2026-12-27. The tools use the local LDPlayer command interface. No ADB settings, account files, app data or game binaries were changed. Process inspection was limited to Android activity, process and memory statistics. No traffic or process memory was captured.

## Findings

The foreground activity was jp.cloverlab.OverrideUnityActivity under com.disgaearpg.forwardworks. The base APK's Unity BuildSettings lists Unity 2022.3.62f2 and 70 scenes, including gacha_scene, gacha_ef_scene, tutorial_select_characters_scene and battle_scene. The ARM64 split includes libunity.so and libil2cpp.so.

The gzip JSON catalog and Unity AssetBundleManifest agreed on all 57,040 names and hashes. The manifest contains 311,125 dependency entries. Total listed bundle size is 11,290,339,834 bytes (10.51 GiB). This is a catalog total. The client may only need a subset to play.

At 19:49:55 Arizona time, 10,846 local files matched their catalog sizes (952,383,772 bytes). No master bundles had arrived yet. Cache entries are checked by size only. The catalog and manifest themselves are checked against SHA-256 values computed on the device during transfer.

The two small Japanese gametext bundles already on disk contain MonoBehaviour lists named contents with guid and text fields, one row in extend and twelve in update. They need a separate reader from the DataList layout in the translator's master exporter.

## Summon data

The catalog includes 267 master bundles totaling 21,414,676 bytes. Eighteen names contain gacha, including two event tables. The 2022 dump has filename matches for 14 of those 18. The four without matching data filenames are gachabingo, gachapotentialbonuses, gachaselectioncharacter and gachaspecialeffect. Absence from that directory does not date a feature.

The historical MasterGachaData schema includes prices, pull counts, fixed group IDs, bonus intervals and opening and closing times. MasterGachaLotData links a banner ID to a group ID and a rate. MasterGachaGroupItemData links a group ID to item type, item ID, rarity, effect rank and a rate. These fields suggest two levels of selection. Their units, guarantees and the current build's actual behavior are unverified. Scene and table names do not establish where rolls are decided, where inventory is persisted or whether offline play is possible.

## Comparison with previous projects

- [K0lb3's historical master data](https://github.com/K0lb3/Disgaea-RPG-Mine/tree/465747be86d4667f3e6910b3a3144286f8ba8026/master_data) matched 146 names after removing the leading M and numeric shard suffixes. The [historical field definitions](https://github.com/K0lb3/Disgaea-RPG-Mine/tree/465747be86d4667f3e6910b3a3144286f8ba8026/structs) are useful for comparison.
- [Ritxarin's translated exports](https://github.com/Ritxarin/DisgaeaRPG-Translator/tree/5777a6381135375ecd8f75c5cdf0f0b33474a344/Source_Translated) matched 62 names. Forty overlapped, leaving 168 distinct matches across both projects. This measures filenames only.
- All 967 character rows in the translator snapshot include the 67 historical keys plus five leader-skill keys. All 1,454 character-command rows retain the six historical keys. All 3,410 story rows add m_memory_id to the original two keys. These counts describe the public snapshot, not the live Japanese roster.

## Refresh after downloading

Run from the project root in PowerShell. The local environment and reference lists are already present. On a fresh checkout, install Python 3.11, create the environment with python -m venv .local/venv and install UnityPy with .local/venv/Scripts/python.exe -m pip install UnityPy==1.25.4. Use python inventory.py --references once to fetch the two pinned GitHub filename lists.

~~~powershell
python inventory.py
.local/venv/Scripts/python.exe unity_report.py disgaea-rpg-jp-4-6-4.xapk
python compare_fields.py
python -m unittest -q
~~~

Run each step after the previous one succeeds. The last comparison reads selected GitHub JSON files via curl.exe and saves field summaries only. The two capture scripts accept --index and --ld. Use the same instance for both. The Unity report samples selected tables, compares the first DataList row's keys via compare_fields.py and accepts an alternate list with --tables. A missing entry means the inventory did not find a complete file at that path. Run python inventory.py --offline to regenerate CSV files without the emulator.

Local reports under .local are excluded from Git. Start with summary.json, masters.csv, unity.json and schemas.json. The larger bundles.csv and dependencies.csv list the full catalog and direct dependency pairs. Repeated runs replace the reports. The original XAPK is also ignored.

