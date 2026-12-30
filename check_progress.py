"""Check the published Pass 11 snapshot without requiring local game data."""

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
    previous = pass9 + (
        2.5 * (.99 - .98)
        + 2.30 * (.97 - .95)
        + 6.29 * (.90 - .85)
        + 3.70 * (.45 - .41)
    )
    gains = (
        2.5 * (1.00 - .99),
        5.75 * (.96 - .93),
        2.30 * (.99 - .97),
        6.29 * (.93 - .90),
    )
    categories = (
        5 + 3 + 2 * .97,
        6 + 6 + 6 * .78,
        2 + 2.5 * 1.00 + 5.5 * .90 * scenes,
        3.45 + 4.60 * .95 + 2.30 * .85 + 5.75 * .96 + 4.60 * .95 + 2.30 * .99,
        6.66 * (.70 + .20 * fields) + 3.33 + 6.29 * .93 + 4.995 + 3.70 * .45,
    )
    current = sum(categories)
    native_prev = 5 * (.90 + .05 * baseline) + 5 * .95 + 12 * .40 + 5 * .30 + 8 * .50
    native_parts = (
        5 * (.90 + .05 * baseline),
        0.0,
        5 * .95,
        12 * .60,
        5 * .55,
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
                "(Decomp Expansion Pass 11)",
                "[Pass 11 progress and recompilation audit](progress_and_recomp_audit.md)",
                "14,430", "402,341", "47,147,252", "2,865", "19,472", "6,345", "4,059",
                "90,477", "18,278", "8,764,500", "166 / 341", "1,425", "7,736", "6,350",
                "1,386", "525", "103", "202",
            )
            missing_metrics = [value for value in required if value not in full_doc]
            if missing_metrics:
                raise SystemExit(f"RECOVERY.md missing Pass 11 metrics {missing_metrics}")
            forbidden = (
                "(Decomp Expansion Pass 10)",
                "[Pass 10 progress and recompilation audit]",
                "| Non-excluded gameplay endpoint literals linked deterministically | 147 / 341 | 43.11% |",
                "| Compiled C# `Protocol.dll` DTO classes & JSON round-trip properties | 1,322 classes / 6,728 props (`5,259` typed incl. `430` `T[]`) | 100% |",
                "| Pure C# CRIWARE runtime (`AudioVideoRuntime.dll`) parity on `StreamingAssets` | 15 ACF / 33 sheets / 708 `plain_hca` / 10,416 USM chunks | 100% |",
                "`5,259` typed",
                "`1,469` opaque",
            )
            stale = [value for value in forbidden if value in full_doc]
            if stale:
                raise SystemExit(f"RECOVERY.md contains stale Pass 10 strings {stale}")
    return f"Pass 10 {previous:.2f}% -> Pass 11 {current:.2f}% (+{sum(gains):.2f}) | C2 {native_prev:.2f}% -> {native:.2f}% (+{native_gain:.2f})"


def main(root=None):
    base = Path(__file__).resolve().parent if root is None else Path(root)
    print(verify_docs(base))


if __name__ == "__main__":
    main()
