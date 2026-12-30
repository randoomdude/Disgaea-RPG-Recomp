"""Check the published Pass 8 snapshot without requiring local game data."""

from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    scenes = 152110 / 152676
    fields = 38225 / 54874
    baseline = 30185 / 54874
    previous = 68.29 + .20 + .69 + 3.91 + 1.15 + .23 + 1.332 * (fields - baseline)
    gains = (
        6 * (.78 - .60),
        5.5 * (.90 - .85) * scenes,
        6.29 * (.75 - .6236),
        3.70 * (.35 - .20),
    )
    categories = (
        5 + 3 + 2 * .95,
        6 + 6 + 6 * .78,
        2 + 2.5 * .90 + 5.5 * .90 * scenes,
        3.45 + 4.60 * .95 + 2.30 * .85 + 5.75 * .93 + 4.60 * .95 + 2.30 * .95,
        6.66 * (.70 + .20 * fields) + 3.33 + 6.29 * .75 + 4.995 + 3.70 * .35,
    )
    current = sum(categories)
    native = 5 * (.90 + .05 * baseline) + 5 * .95 + 8 * .06
    if round(previous + sum(gains), 2) != round(current, 2):
        raise SystemExit("Historical and category totals disagree")
    audit = "progress_and_recomp_audit.md"
    for name in ("README.md", "RECOVERY.md", audit):
        doc = (root / name).read_text(encoding="utf-8")
        if name == "RECOVERY.md":
            doc = doc.split("## Recovery estimates", 1)[-1]
        headline = doc.split("###", 1)[0]
        expected = [f"{previous:.2f}%", f"{current:.2f}%", f"{native:.2f}%",
                    f"+{sum(gains):.2f} percentage points"]
        if name == audit:
            expected[-1] = expected[-1].lstrip("+")
            expected.extend(f"| {value:.6f} |" for value in (*gains, *categories))
            headline += doc.split("## 2. Exact Arithmetic Tables", 1)[-1]
        else:
            expected.append(f"]({audit})")
        missing = [value for value in expected if value not in headline]
        if missing:
            raise SystemExit(f"{name} missing {missing}")
    print(f"Pass 7 {previous:.2f}% -> Pass 8 {current:.2f}% | C2 {native:.2f}%")


if __name__ == "__main__":
    main()
