"""Check the published Pass 12 snapshot without requiring local game data."""

from pathlib import Path


def verify_docs(root):
    scenes = 152110 / 152676
    fields_pass8 = 38225 / 54874
    fields = 41431 / 54874
    baseline = 30185 / 54874
    pass7 = 68.29 + .20 + .69 + 3.91 + 1.15 + .23 + 1.332 * (fields_pass8 - baseline)
    pass8 = pass7 + (
        6 * (.78 - .60)
        + 5.5 * (.90 - .85) * scenes
        + 6.29 * (.75 - .6236)
        + 3.70 * (.35 - .20)
    )
    pass9 = pass8 + (
        2 * (.97 - .95)
        + 2.5 * (.98 - .90)
        + 1.332 * (fields - fields_pass8)
        + 6.29 * (.85 - .75)
        + 3.70 * (.41 - .35)
    )
    pass10 = pass9 + (
        2.5 * (.99 - .98)
        + 2.30 * (.97 - .95)
        + 6.29 * (.90 - .85)
        + 3.70 * (.45 - .41)
    )
    previous = pass10 + (
        2.5 * (1.00 - .99)
        + 5.75 * (.96 - .93)
        + 2.30 * (.99 - .97)
        + 6.29 * (.93 - .90)
    )
    gains = (
        2 * (.99 - .97),
        6 * (.82 - .78),
        2.30 * (.93 - .85),
        2.30 * (1.00 - .99),
        3.70 * (.48 - .45),
    )
    categories = (
        5 + 3 + 2 * .99,
        6 + 6 + 6 * .82,
        2 + 2.5 * 1.00 + 5.5 * .90 * scenes,
        3.45 + 4.60 * .95 + 2.30 * .93 + 5.75 * .96 + 4.60 * .95 + 2.30 * 1.00,
        6.66 * (.70 + .20 * fields) + 3.33 + 6.29 * .93 + 4.995 + 3.70 * .48,
    )
    current = sum(categories)
    native_prev = 5 * (.90 + .05 * baseline) + 5 * .95 + 12 * .60 + 5 * .55 + 8 * .57
    native_parts = (
        5 * (.90 + .05 * baseline),
        0.0,
        5 * 1.00,
        12 * .74,
        5 * .75,
        8 * .57,
        0.0,
    )
    native = sum(native_parts)
    native_gain = native - native_prev
    if round(previous + sum(gains), 2) != round(current, 2):
        raise SystemExit("Historical and category totals disagree")
    if round(round(current, 2) - round(previous, 2), 2) != round(sum(gains), 2):
        raise SystemExit("Displayed Track A delta disagrees with gain sum")
    if round(round(native, 2) - round(native_prev, 2), 2) != round(native_gain, 2):
        raise SystemExit("Displayed Track C2 delta disagrees with gain sum")
    audit = "progress_and_recomp_audit.md"
    for name in ("README.md", "RECOVERY.md", audit):
        full_doc = (root / name).read_text(encoding="utf-8")
        doc = full_doc.split("## Recovery estimates", 1)[-1] if name == "RECOVERY.md" else full_doc
        headline = doc.split("###", 1)[0]
        expected = [
            f"{previous:.2f}%",
            f"{current:.2f}%",
            f"{native_prev:.2f}%",
            f"{native:.2f}%",
            f"+{sum(gains):.2f} percentage points",
            f"+{native_gain:.2f} percentage points",
        ]
        if name == audit:
            expected[-2] = expected[-2].lstrip("+")
            expected[-1] = expected[-1].lstrip("+")
            expected.extend(f"| {value:.6f} |" for value in (*gains, *categories, native_parts[0],
                                                             native_parts[2], native_parts[3],
                                                             native_parts[4], native_parts[5]))
            expected.append(f"| **{native:.6f}** |")
            expected.append(f"| **{current:.6f}** |")
            headline += doc.split("## 2. Exact Arithmetic Tables", 1)[-1]
        else:
            expected.append(f"]({audit})")
        missing = [value for value in expected if value not in headline]
        if missing:
            raise SystemExit(f"{name} missing {missing}")
        if name == "RECOVERY.md":
            required = (
                "(Decomp Expansion Pass 12)",
                "[Pass 12 progress and recompilation audit](progress_and_recomp_audit.md)",
                "4,187,415,374", "2,641,339", "19,463", "HcaDecoder.cs",
                "UiSceneRuntime.dll", "121,027", "119,677", "52,695,141", "1,367", "27,870", "59,444",
                "AssetCatalogRuntime.dll", "311,125", "165,828", "40,382", "21,889,767",
                "MasterRuntime.dll", "1,587,385", "30,812,025",
            )
            missing_metrics = [value for value in required if value not in full_doc]
            if missing_metrics:
                raise SystemExit(f"RECOVERY.md missing Pass 12 metrics {missing_metrics}")
            forbidden = (
                "(Decomp Expansion Pass 11)",
                "[Pass 11 progress and recompilation audit]",
                "| Pure C# CRIWARE + UnityFS runtime (`AudioVideoRuntime.dll` v2) | 2,865 bundles / 1,471 sheets / 19,472 HCA CRCs / 6,345 USM CRCs / 4,059 VP9 headers | 100% |",
                "AudioVideoRuntime.dll` v2",
                "87,314 edges (`1,367` reachable)",
            )
            stale = [value for value in forbidden if value in full_doc]
            if stale:
                raise SystemExit(f"RECOVERY.md contains stale Pass 11 strings {stale}")
    return f"Pass 11 {previous:.2f}% -> Pass 12 {current:.2f}% (+{sum(gains):.2f}) | C2 {native_prev:.2f}% -> {native:.2f}% (+{native_gain:.2f})"


def main(root=None):
    base = Path(__file__).resolve().parent if root is None else Path(root)
    print(verify_docs(base))


if __name__ == "__main__":
    main()
