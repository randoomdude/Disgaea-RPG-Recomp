"""Check the published Pass 9 snapshot without requiring local game data."""

from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    scenes = 152110 / 152676
    fields_pass8 = 38225 / 54874
    fields = 41431 / 54874
    baseline = 30185 / 54874
    pass7 = 68.29 + .20 + .69 + 3.91 + 1.15 + .23 + 1.332 * (fields_pass8 - baseline)
    pass8_gains = (
        6 * (.78 - .60),
        5.5 * (.90 - .85) * scenes,
        6.29 * (.75 - .6236),
        3.70 * (.35 - .20),
    )
    previous = pass7 + sum(pass8_gains)
    gains = (
        2 * (.97 - .95),
        2.5 * (.98 - .90),
        1.332 * (fields - fields_pass8),
        6.29 * (.85 - .75),
        3.70 * (.41 - .35),
    )
    categories = (
        5 + 3 + 2 * .97,
        6 + 6 + 6 * .78,
        2 + 2.5 * .98 + 5.5 * .90 * scenes,
        3.45 + 4.60 * .95 + 2.30 * .85 + 5.75 * .93 + 4.60 * .95 + 2.30 * .95,
        6.66 * (.70 + .20 * fields) + 3.33 + 6.29 * .85 + 4.995 + 3.70 * .41,
    )
    current = sum(categories)
    native_prev = 5 * (.90 + .05 * baseline) + 5 * .95 + 8 * .06
    native_parts = (
        5 * (.90 + .05 * baseline),
        0.0,
        5 * .95,
        12 * .20,
        0.0,
        8 * .45,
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
        doc = (root / name).read_text(encoding="utf-8")
        if name == "RECOVERY.md":
            doc = doc.split("## Recovery estimates", 1)[-1]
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
                                                             native_parts[5]))
            expected.append(f"| **{native:.6f}** |")
            expected.append(f"| **{current:.6f}** |")
            headline += doc.split("## 2. Exact Arithmetic Tables", 1)[-1]
        else:
            expected.append(f"]({audit})")
        missing = [value for value in expected if value not in headline]
        if missing:
            raise SystemExit(f"{name} missing {missing}")
    print(f"Pass 8 {previous:.2f}% -> Pass 9 {current:.2f}% (+{sum(gains):.2f}) | "
          f"C2 {native_prev:.2f}% -> {native:.2f}% (+{native_gain:.2f})")


if __name__ == "__main__":
    main()
