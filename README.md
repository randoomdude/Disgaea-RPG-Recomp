<img src="assets/icon.svg" width="64" height="64" alt="">

# Disgaea Mobile Gatcha Project

Read-only tools for inspecting the Disgaea RPG JP download on LDPlayer 11. See the
[inspection notes](INSPECTION.md) for the findings, setup, and refresh commands.

| Tool | Output |
| --- | --- |
| `inventory.py` | Local bundle sizes and a cross-reference to two public projects |
| `unity_report.py` | Scene list, manifest validation and bundle dependencies |
| `compare_fields.py`, `coverage_refs.py` | Pinned reference schemas and translator IDs |
| `track.py` | Incremental master table inspection, download history and local Markdown report |
| `check_links.py` | Counts of resolved and unresolved table references |
| `translation_audit.py` | Record IDs and reasons for translation review |

The scripts expect a local game installation. The XAPK, reference caches and generated
reports stay outside Git. The tracker runs once by default. It never starts the game or
interacts with its menus.

Created in [T3 Code](https://t3.codes).
