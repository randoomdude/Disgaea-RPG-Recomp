# Disgaea RPG JP 4.6.4 inspection

The finished download is available for [offline research](OFFLINE.md). Use the
[database catalog](.local/database/catalog.md) and [relationship guide](.local/database/relationships.md)
for the completed snapshot. The earlier inventory below describes the live download at different stages.

Inspection of LDPlayer 11 instance 0 on 2026-12-27. The tools use the local LDPlayer command interface for read-only checks. During the download I confirmed the game's 6.919 GB additional-data prompt once. The game writes its own downloads. The tools do not change ADB settings, account files or game binaries. No traffic or process memory was captured.

## Continuing the inspection

### Verified against the downloaded master bundles

All 267 master bundles arrived on December 27. UnityPy found 264 DataList arrays, including three empty lists. The other three bundles (eventsheetrewarddaily, productitem and weaponequipmentrestriction) contained only the standard MonoBehaviour fields in their serialized type trees. A missing list is different from a zero-row list.

The 1,381 gacha rows are configuration records across the catalog. They cannot be used as a count of active banners. All 4,010 lot rows resolved to both a banner and a group. All 178,298 group-item rows resolved to groups. One of 643 count-bonus rows refers to a missing banner and group. Both unresolved references belong to the same row. It may be a placeholder. No behavior on the game server was tested.

The installed character table has 971 IDs. All 967 IDs in the pinned translation reference are present. The five extra character fields described below were also present locally. Across 20 sampled historical schemas, every historical field name appeared in the installed table. The gacha configuration grew from 21 to 27 fields.

### Translation review

Run `.local/venv/Scripts/python.exe translation_audit.py` for the text comparison and `.local/venv/Scripts/python.exe check_links.py` for reference integrity. Both read the downloaded tables on instance 0. The audit also fetches pinned public translator JSON files. These commands write separate dated reports and do not patch the game.

| Field | Installed rows | No reference ID | Unchanged with kana or CJK | Changed without kana or CJK |
| --- | ---: | ---: | ---: | ---: |
| Character names | 971 | 4 | 16 | 951 |
| Character class names | 4,710 | 12 | 117 | 4,566 |
| Story titles | 3,414 | 4 | 64 | 3,343 |
| Character dialogue | 1,130 | 0 | 0 | 1,130 |
| Main dialogue | 60,586 | 73 | 21,494 | 37,241 |

These columns show selected categories. Main dialogue also had 1,480 blank source fields, 216 unchanged fields without CJK, 67 changed fields retaining CJK and 15 nonempty source fields paired with blank translations. Comparisons ignore leading and trailing whitespace. A changed value does not prove a correct translation. The five reviewed fields do not represent all UI text. The review CSV includes IDs and reasons only.

See the [review list](.local/translation_review.csv), [complete counts](.local/translation_summary.json) and [relationship checks](.local/relationships.json).

### Running the tracker

The [live report](.local/tracking/report.md) and [table inventory](.local/tracking/tables.csv) update after each successful pass. The [latest attempt](.local/tracking/latest.json) records UTC time, deadline, process ID and any scan error. The history is stored in .local/tracking/history.jsonl. These are local files, excluded from Git. A stopped emulator cannot supply new data. If the count stops moving, check the game's download screen. The tracker never taps buttons or starts LDPlayer.

The tracker reuses the local catalog when its digest matches the device, checks the on-device SHA-256 of previously parsed bundles and retries changed or incomplete tables. It samples the cache over several seconds while the game may still be writing. "Matched" only compares path and size for the full catalog. For inspected tables, transfer hashes check consistency with local files. They do not authenticate a publisher.

The tracker processes all available master tables, the two Japanese text bundles and a reference set of 20 historical schemas and six translator tables. Historical comparisons use the union of row keys in DataList. ID counts exclude duplicates and non-integer IDs, which are counted separately. The script check marks kana or CJK ideographs for review. It cannot judge accuracy. The tracker saves schema and count summaries only.

For a fresh setup, run the commands below under **Refresh after downloading** first. Then run these commands from PowerShell for an initial comparison. Only the first uses GitHub.

~~~powershell
python coverage_refs.py
.local/venv/Scripts/python.exe track.py
~~~

For an extended run, use `--hours 48 --seconds 120` on the tracker. Run only one tracker per checkout. It stops when all listed sizes match and all masters have parsed, or at the time limit. An in-progress pass can finish after the deadline. Creating an empty file named .local/tracking/stop requests a stop before the next pass. Remove that marker before restarting. The worker does not survive a reboot. The standalone inventory and Unity reports are separate dated snapshots.

## Initial findings before downloading the master tables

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
.local/venv/Scripts/python.exe -m unittest -q
~~~

Run each step after the previous one succeeds. The last comparison reads selected GitHub JSON files via curl.exe and saves field summaries only. The two capture scripts accept --index and --ld. Use the same instance for both. The Unity report samples selected tables, compares the first DataList row's keys via compare_fields.py and accepts an alternate list with --tables. A missing entry means the inventory did not find a complete file at that path. Run python inventory.py --offline to regenerate CSV files without the emulator.

Local reports under .local are excluded from Git. Start with summary.json, masters.csv, unity.json and schemas.json. The larger bundles.csv and dependencies.csv list the full catalog and direct dependency pairs. Repeated runs replace the reports. The original XAPK is also ignored.

