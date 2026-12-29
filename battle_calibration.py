"""Offline damage diagnostics. No candidate is an established game formula."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
import math
from pathlib import Path
import sqlite3
from statistics import mean
import sys

ROOT = Path(__file__).resolve().parent
DB = ROOT / ".local/database/disgaea.sqlite3"
OBS = ROOT / ".local/dmm/reports/calibration_observations.json"

ALLOWED_KINDS = frozenset({"normal", "skill", "zero_damage", "tower_attack", "tower", "throw"})
FORBIDDEN_OBSERVED_KEYS = frozenset({"A", "D", "power", "attr", "resist", "variance_rates"})


def _is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_nonneg_number(value):
    return _is_finite_number(value) and value >= 0


def _is_nonneg_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _fmt_num(value, width, digits=2):
    return f"{'n/a':>{width}}" if value is None else f"{value:{width}.{digits}f}"


def _fmt_pct(value, width, digits=2):
    return f"{'n/a':>{width + 1}}" if value is None else f"{value:{width}.{digits}f}%"


def _fmt_signed_pct(value, width=7, digits=2):
    return f"{'n/a':>{width + 1}}" if value is None else f"{value:+{width}.{digits}f}%"


def _fmt_ratio_pct(value, width=7):
    return f"{'n/a':>{width}}" if value is None else f"{value:{width}.0%}"


def _fmt_pct_inline(value, digits=1):
    return "n/a" if value is None else f"{value:.{digits}f}%"


def verify_against_db(data, path=DB):
    """Return field-level differences, including missing rows, using a read-only URI."""
    spec = data["db_confirmed"]
    errors = []

    def compare(label, actual, expected):
        if actual != expected:
            errors.append(f"{label}: expected {expected!r}, found {actual!r}")

    def check(label, row, fields):
        if row is None:
            errors.append(f"{label}: missing")
            return
        for key, value in fields.items():
            if key in ("min", "per_lv"):
                actual = [row[f"{stat}_{key}"] for stat in data["stat_order"]]
            elif key == "effect_values_min":
                actual = json.loads(row["effect_values_min"])
            elif key == "v_min":
                actual = json.loads(row["effect_values_min"])[0]
            elif key == "variance_rates":
                actual = json.loads(row[key])
            else:
                actual = row["relational_param" if key == "rel" else key]
            compare(f"{label}.{key}", actual, value)

    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row

        def lookup(table, fields):
            row = db.execute(f"SELECT * FROM {table} WHERE id=?", (fields["id"],)).fetchone()
            check(f"{table}[{fields['id']}]", row, fields)

        lookup("m_stage", spec["stage"])
        lookup("m_area", spec["area"])
        stage = data["observed"]["stage"]
        matches = db.execute(
            "SELECT id FROM m_stage WHERE name=? AND act=? AND no=?",
            (stage["name"], stage["ap"], stage["number"]))
        compare("unique stage by title/AP/number", [r["id"] for r in matches],
                [spec["stage"]["id"]])
        positions = [[wave, ord(slot)-64] for wave, slots in enumerate(stage["waves"], 1)
                     for slot in slots]
        compare("observed layout", positions, spec["positions"])
        for fields in spec["characters"].values():
            lookup("m_character", fields)
        for variant in spec["pixie_variants"]:
            lookup("m_character", dict(spec["characters"]["pixie"], id=variant))
        for fields in spec["commands"].values():
            lookup("m_command", fields)
        rows = db.execute("""
            SELECT g.wave,p.position,e.* FROM m_stageenemygroup g
            JOIN m_enemygroupposition p ON p.m_enemy_group_id=g.id
            JOIN m_enemy e ON e.id=p.m_enemy_id
            WHERE g.m_stage_id=? ORDER BY g.wave,p.position
        """, (spec["stage"]["id"],)).fetchall()
        compare("layout", [[r["wave"], r["position"]] for r in rows], spec["positions"])
        for row in rows:
            check(f"m_enemy[{row['id']}]", row, spec["enemy"])
        enemy_cols = {r["name"] for r in db.execute("PRAGMA table_info(m_enemy)").fetchall()}
        if "m_enemy_has_lv_column" in spec:
            compare("m_enemy_has_lv_column", "lv" in enemy_cols, spec["m_enemy_has_lv_column"])
        if "stage2" in spec:
            s2_spec = spec["stage2"]
            lookup("m_stage", s2_spec["stage"])
            s2_matches = db.execute(
                "SELECT id FROM m_stage WHERE name=? AND act=? AND no=?",
                (s2_spec["stage"]["name"], s2_spec["stage"]["act"], s2_spec["stage"]["no"]))
            compare("unique stage2 by title/AP/number", [r["id"] for r in s2_matches],
                    [s2_spec["stage"]["id"]])
            for enemy_spec in s2_spec["enemies"].values():
                lookup("m_enemy", enemy_spec)
            s2_rows = db.execute("""
                SELECT g.wave,p.position,e.* FROM m_stageenemygroup g
                JOIN m_enemygroupposition p ON p.m_enemy_group_id=g.id
                JOIN m_enemy e ON e.id=p.m_enemy_id
                WHERE g.m_stage_id=? ORDER BY g.wave,p.position
            """, (s2_spec["stage"]["id"],)).fetchall()
            compare("stage2 layout", [[r["wave"], r["position"]] for r in s2_rows],
                    s2_spec["positions"])
            compare("stage2 enemy ids", [r["id"] for r in s2_rows],
                    [e["id"] for e in s2_spec["enemies"].values()])
    return errors


def _validate_tower_inputs_entry(sample_id, ref, samples_by_id):
    if not isinstance(ref, dict):
        raise ValueError(f"Tower sample '{sample_id}' missing valid inferred.tower_inputs entry")
    members = ref.get("members")
    if not isinstance(members, list) or not members:
        raise ValueError(f"Tower sample '{sample_id}' requires non-empty members list")
    for m in members:
        if not isinstance(m, dict):
            raise ValueError(f"Tower sample '{sample_id}' member must be a dict")
        actor = m.get("actor")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError(f"Tower sample '{sample_id}' member requires actor name")
        solo_id = m.get("solo_sample_id")
        if not isinstance(solo_id, str) or solo_id not in samples_by_id:
            raise ValueError(f"Tower sample '{sample_id}' references unknown solo_sample_id '{solo_id}'")
        solo_totals = samples_by_id[solo_id].get("totals")
        if not isinstance(solo_totals, list) or not solo_totals or any(not _is_nonneg_int(t) for t in solo_totals):
            raise ValueError(f"Tower sample '{sample_id}' member solo sample '{solo_id}' needs non-empty nonnegative integer totals")
        if not _is_nonneg_number(m.get("A")):
            raise ValueError(f"Tower sample '{sample_id}' member '{actor}' has invalid A")
    if not _is_nonneg_number(ref.get("D")):
        raise ValueError(f"Tower sample '{sample_id}' has invalid D")
    if not _is_nonneg_number(ref.get("power", 100.0)):
        raise ValueError(f"Tower sample '{sample_id}' has invalid power")
    if not _is_nonneg_number(ref.get("attr", 0)):
        raise ValueError(f"Tower sample '{sample_id}' has invalid attr")
    if not _is_finite_number(ref.get("resist", 0.0)):
        raise ValueError(f"Tower sample '{sample_id}' has invalid resist")


def _validate_clean_tower_sample(sample, tower_inputs, samples_by_id):
    key = sample["id"]
    totals = sample.get("totals")
    if not isinstance(totals, list) or not totals or any(not _is_nonneg_int(t) for t in totals):
        raise ValueError(f"Clean tower sample '{key}' requires non-empty nonnegative integer totals")
    split = sample.get("split")
    if not isinstance(split, list) or len(split) != 2 or any(not _is_nonneg_number(x) for x in split):
        raise ValueError(f"Clean tower sample '{key}' requires a 2-element finite nonnegative numeric split")
    if key not in tower_inputs:
        raise ValueError(f"Clean tower sample '{key}' missing inferred.tower_inputs entry")
    _validate_tower_inputs_entry(key, tower_inputs[key], samples_by_id)


def validate_sample(sample, data):
    """Validate a single observed sample and its inferred inputs against dataset rules."""
    if not isinstance(sample, dict):
        raise ValueError("Sample must be a dict")
    key = sample.get("id")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("A non-empty string sample id is required")
    forbidden = sorted(FORBIDDEN_OBSERVED_KEYS.intersection(sample))
    if forbidden:
        raise ValueError(f"Sample '{key}' contains forbidden modeling keys in observed.samples: {forbidden}")
    kind = sample.get("kind")
    if not isinstance(kind, str) or kind not in ALLOWED_KINDS:
        raise ValueError(f"Sample '{key}' has invalid kind {kind!r}; expected one of {sorted(ALLOWED_KINDS)}")
    clean = sample.get("clean")
    if type(clean) is not bool:
        raise ValueError("Provide clean (boolean) and kind")
    totals = sample.get("totals", [])
    if not isinstance(totals, list) or any(not _is_nonneg_int(t) for t in totals):
        raise ValueError("Expected a list of nonnegative integer totals")
    if not clean:
        if not str(sample.get("reason") or "").strip():
            raise ValueError("Excluded samples require a reason")
        return

    if kind == "tower":
        raise ValueError(f"Clean tower sample '{key}' must use kind='tower_attack'")
    if not totals:
        raise ValueError("Clean samples need totals and inputs")

    samples_by_id = {s["id"]: s for s in data["observed"]["samples"] if isinstance(s, dict) and isinstance(s.get("id"), str)}
    samples_by_id[key] = sample
    inferred = data.get("inferred", {})

    if kind == "tower_attack":
        _validate_clean_tower_sample(sample, inferred.get("tower_inputs", {}), samples_by_id)
        if "crit" in sample and type(sample["crit"]) is not bool:
            raise ValueError("crit must be a boolean")
        return

    if kind == "throw":
        if "crit" in sample and type(sample["crit"]) is not bool:
            raise ValueError("crit must be a boolean")
        return

    # Clean solo sample (normal, skill, zero_damage)
    inputs_map = inferred.get("inputs", {})
    if key not in inputs_map or not isinstance(inputs_map[key], dict):
        raise ValueError("Clean samples need totals and inputs")
    raw_inputs = inputs_map[key]

    sample_crit = sample.get("crit", False)
    if type(sample_crit) is not bool:
        raise ValueError("crit must be a boolean")
    if "crit" in raw_inputs and type(raw_inputs["crit"]) is not bool:
        raise ValueError("inputs crit must be a boolean")
    input_crit = raw_inputs.get("crit", False)
    if sample_crit != input_crit:
        raise ValueError(f"Sample '{key}' crit={sample_crit} does not match inputs crit={input_crit}")
    if sample_crit:
        if "crd" not in sample or "crd" not in raw_inputs:
            raise ValueError(f"Clean crit sample '{key}' requires explicit crd in both sample and inputs")
        sample_crd = sample["crd"]
        input_crd = raw_inputs["crd"]
        if not _is_finite_number(sample_crd) or sample_crd <= 0:
            raise ValueError(f"Clean crit sample '{key}' requires positive finite sample crd")
        if not _is_finite_number(input_crd) or input_crd <= 0:
            raise ValueError(f"Clean crit sample '{key}' requires positive finite inputs crd")
        if sample_crd != input_crd:
            raise ValueError(f"Sample '{key}' crd={sample_crd} must match inputs crd={input_crd}")
    else:
        if "crd" in sample and (not _is_finite_number(sample["crd"]) or sample["crd"] <= 0):
            raise ValueError(f"Sample '{key}' has invalid crd")
        if "crd" in raw_inputs and (not _is_finite_number(raw_inputs["crd"]) or raw_inputs["crd"] <= 0):
            raise ValueError(f"Sample '{key}' inputs has invalid crd")
        if "crd" in sample and "crd" in raw_inputs and sample["crd"] != raw_inputs["crd"]:
            raise ValueError(f"Sample '{key}' crd={sample['crd']} must match inputs crd={raw_inputs['crd']}")

    if kind == "zero_damage" and any(totals):
        raise ValueError("Expected zero damage")
    try:
        p = inputs_for(data, sample)
    except KeyError as exc:
        raise ValueError("Unknown command") from exc
    for name in ("A", "D", "power", "resist", "attr"):
        x = p.get(name)
        valid = _is_finite_number(x) if name == "resist" else _is_nonneg_number(x)
        if not valid:
            raise ValueError(f"Invalid {name}")
    weights = p.get("variance_rates", [100])
    if not isinstance(weights, list) or any(not _is_nonneg_int(w) for w in weights):
        raise ValueError("Invalid variance_rates")


def validate_dataset(data):
    """Validate structure, uniqueness, and per-sample rules across a calibration dataset."""
    if not isinstance(data, dict):
        raise ValueError("Dataset must be a dict")
    observed = data.get("observed")
    inferred = data.get("inferred")
    if not isinstance(observed, dict) or not isinstance(observed.get("samples"), list):
        raise ValueError("Dataset requires observed.samples list")
    if not isinstance(inferred, dict) or not isinstance(inferred.get("inputs"), dict):
        raise ValueError("Dataset requires inferred.inputs dict")
    seen_ids = set()
    for sample in observed["samples"]:
        if not isinstance(sample, dict):
            raise ValueError("Sample must be a dict")
        key = sample.get("id")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("A non-empty string sample id is required")
        if key in seen_ids:
            raise ValueError(f"Duplicate sample id: {key!r}")
        seen_ids.add(key)
    for sample in observed["samples"]:
        validate_sample(sample, data)


def load_observations(path=OBS, db_path=DB):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    errors = verify_against_db(data, db_path)
    if errors:
        raise ValueError("DB mismatch: " + " | ".join(errors))
    validate_dataset(data)
    return data


def inputs_for(data, sample):
    params = data["inferred"]["inputs"][sample["id"]].copy()
    if "command" in params:
        cmd = data["db_confirmed"]["commands"][params.pop("command")]
        params.update(power=cmd["v_min"], attr=cmd["attr"], variance_rates=cmd["variance_rates"])
    return params


def add_observation(data, sample, inputs=None):
    """Return a new in-memory dataset. Never write to the source file."""
    result = deepcopy(data)
    if not isinstance(sample, dict):
        raise ValueError("Sample must be a dict")
    samples = result["observed"]["samples"]
    key = sample.get("id")
    if not isinstance(key, str) or not key.strip() or any(s["id"] == key for s in samples):
        raise ValueError("A unique sample id is required")
    if sample.get("clean") is True:
        kind = sample.get("kind")
        if kind == "tower_attack":
            if not isinstance(inputs, dict):
                raise ValueError("Clean tower_attack samples need tower inputs")
            result["inferred"].setdefault("tower_inputs", {})[key] = deepcopy(inputs)
        elif kind in ("normal", "skill", "zero_damage"):
            if not isinstance(inputs, dict):
                raise ValueError("Clean samples need totals and inputs")
            result["inferred"]["inputs"][key] = deepcopy(inputs)
    sample_copy = deepcopy(sample)
    samples.append(sample_copy)
    validate_sample(sample_copy, result)
    return result


def hatena(a, d):
    r = a / max(1, d)
    return max(0, 0.6 * a * (0.8 * r**2 + r - 0.3) / (r + 0.1))


def hybrid(a, d):
    """Unproven diagnostic hypothesis. Join equal values/slopes at A/D=1."""
    d = max(1, d)
    return a*a/d if a < d else 2*a - d


def jp_wiki_expr(a, d, power=100.0, resist=0.0):
    """Unproven JP WikiWiki empirical formula (power- and resist-aware)."""
    r = a / max(1, d)
    if r == 0:
        return 0.0
    p = power / 100.0
    k = p / 4.0
    base = max(0.0, 0.5 * a * (r**2 + (1.0 - k) * r - k) / r)
    return base * p * max(0.0, 1.0 - resist / 100.0)


def _wrap_standard(fn):
    def wrapped(a, d, power=100.0, resist=0.0):
        return fn(a, d) * (power / 100.0) * max(0.0, 1.0 - resist / 100.0)
    return wrapped


MODELS = {
    "current_battle_sim": lambda a, d: a*a / max(1, a+d),
    "jp_wiki_simple": lambda a, d: 0.5*a*a / max(1, d),
    "jp_wiki_expr": jp_wiki_expr,
    "jp_hatena_rational": hatena,
    "linear_2a_minus_d": lambda a, d: max(0, 2*a-d),
    "candidate_hybrid_piecewise": hybrid,
}

POWER_MODELS = {
    name: (fn if name == "jp_wiki_expr" else _wrap_standard(fn))
    for name, fn in MODELS.items()
}


def evaluate_model(name, a, d, power=100.0, resist=0.0, crit=False, crd=100.0):
    """Evaluate a model with power (%), elemental resist (%), and optional crit CRD (%)."""
    raw = POWER_MODELS[name](a, d, power=power, resist=resist)
    if crit:
        raw *= crd / 100.0
    return raw


def distribute(raw, weights=None):
    """battle_sim.js expected mode normalizes weights (11 x 9 sums to 99)."""
    weights = weights or [100]
    denom = sum(max(0, w) for w in weights)
    return [max(1, math.floor(raw*w/denom)) if raw > 0 and w > 0 else 0 for w in weights]


def score_models(data):
    """Score solo/single-target clean samples only (excludes Tower and Throw kinds)."""
    scores = {}
    for name in MODELS:
        rows = []
        for sample in data["observed"]["samples"]:
            if not sample["clean"] or sample["kind"] in ("tower_attack", "tower", "throw"):
                continue
            p = inputs_for(data, sample)
            resist = p["resist"] if p["attr"] else 0
            crit = bool(p.get("crit", False))
            crd = p.get("crd", 100.0) if crit else 100.0
            raw = evaluate_model(name, p["A"], p["D"], power=p["power"], resist=resist,
                                 crit=crit, crd=crd)
            hits = distribute(raw, p.get("variance_rates"))
            predicted = sum(hits)
            for actual in sample["totals"]:
                delta = predicted - actual
                pct = 100*delta/actual if actual else None
                row = dict(id=sample["id"], observed=actual, raw=raw, hits=hits,
                           predicted=predicted, error_pct=pct,
                           within_5_pct=abs(delta)*100 <= 5*actual)
                if crit:
                    row["crit"] = True
                    row["crd"] = crd
                rows.append(row)
        percentages = [abs(r["error_pct"]) for r in rows if r["observed"]]
        zeros = [r["predicted"] == 0 for r in rows if not r["observed"]]
        scores[name] = dict(
            predictions=rows, n=len(rows), within_5=sum(r["within_5_pct"] for r in rows),
            mae=mean(abs(r["observed"]-r["predicted"]) for r in rows) if rows else None,
            mape=mean(percentages) if percentages else None,
            max_abs_pct=max(percentages, default=None),
            zero_accuracy=mean(zeros) if zeros else None, zero_count=len(zeros))
    return scores


def _build_tower_group(ref, towers, samples_by_id):
    members = ref["members"]
    D = ref["D"]
    power = ref.get("power", 100.0)
    resist = ref.get("resist", 0.0) if ref.get("attr", 0) else 0.0
    group_avg = mean(t["total"] for t in towers)
    observed_members = []
    for m in members:
        s = samples_by_id[m["solo_sample_id"]]
        avg = mean(s["totals"])
        observed_members.append(dict(
            actor=m["actor"], solo_sample_id=m["solo_sample_id"],
            A=m["A"], totals=s["totals"], avg=avg,
        ))
    observed_solo_sum = sum(m["avg"] for m in observed_members)
    observed_delta = observed_solo_sum - group_avg
    observed_err_pct = (100.0 * observed_delta / group_avg) if group_avg else None
    total_atk = sum(m["A"] for m in members)
    model_rows = {}
    for name in MODELS:
        member_raws = [
            evaluate_model(name, m["A"], D, power=power, resist=resist)
            for m in members
        ]
        sum_of_solos = sum(member_raws)
        sum_atk_first = evaluate_model(name, total_atk, D, power=power, resist=resist)
        delta_solos = sum_of_solos - group_avg
        delta_atk = sum_atk_first - group_avg
        model_rows[name] = dict(
            member_raws=member_raws,
            sum_of_solos=sum_of_solos,
            delta_sum_of_solos=delta_solos,
            err_pct_sum_of_solos=(100.0 * delta_solos / group_avg) if group_avg else None,
            sum_atk_first=sum_atk_first,
            delta_sum_atk_first=delta_atk,
            err_pct_sum_atk_first=(100.0 * delta_atk / group_avg) if group_avg else None,
        )
    return dict(
        clean_towers=towers,
        clean_tower_avg=group_avg,
        observed_members=observed_members,
        observed_solo_sum=observed_solo_sum,
        observed_solo_sum_delta=observed_delta,
        observed_solo_sum_err_pct=observed_err_pct,
        models=model_rows,
        inputs=dict(D=D, power=power, resist=resist, total_atk=total_atk),
    )


def tower_analysis(data):
    """Analyze clean and confounded Tower attacks separately (unproven hypotheses)."""
    samples_by_id = {s["id"]: s for s in data["observed"]["samples"]}
    tower_inputs = data["inferred"].get("tower_inputs", {})

    def _tower_entry(sample):
        totals = sample.get("totals") or []
        total = totals[0] if totals else None
        split = sample.get("split") or []
        first_share = (split[0] / total) if (split and total) else None
        first_pct = (100.0 * split[0] / total) if (split and total) else None
        return dict(
            id=sample["id"], run=sample.get("run"), wave=sample.get("wave"),
            clean=sample["clean"], split=split, total=total,
            first_popup_share=first_share,
            first_popup_pct=first_pct,
            reason=sample.get("reason"),
        )

    clean_towers = []
    grouped = {}
    for sample in data["observed"]["samples"]:
        if sample["clean"] and sample["kind"] == "tower_attack":
            _validate_clean_tower_sample(sample, tower_inputs, samples_by_id)
            ref = tower_inputs[sample["id"]]
            eff_resist = float(ref.get("resist", 0.0)) if ref.get("attr", 0) else 0.0
            members_key = tuple(
                (m["actor"], m["solo_sample_id"], float(m["A"]))
                for m in ref["members"]
            )
            group_key = (
                members_key,
                float(ref["D"]),
                float(ref.get("power", 100.0)),
                eff_resist,
            )
            entry = _tower_entry(sample)
            clean_towers.append(entry)
            if group_key not in grouped:
                grouped[group_key] = (ref, [])
            grouped[group_key][1].append(entry)

    confounded_towers = [
        _tower_entry(s) for s in data["observed"]["samples"]
        if not s["clean"] and s["kind"] in ("tower", "tower_attack")
    ]
    groups = [
        _build_tower_group(ref, towers, samples_by_id)
        for ref, towers in grouped.values()
    ]
    clean_avg = mean(t["total"] for t in clean_towers) if clean_towers else None

    if len(groups) == 1:
        g0 = groups[0]
        observed_members = g0["observed_members"]
        observed_solo_sum = g0["observed_solo_sum"]
        observed_delta = g0["observed_solo_sum_delta"]
        observed_err_pct = g0["observed_solo_sum_err_pct"]
        model_rows = g0["models"]
        top_inputs = g0["inputs"]
    else:
        observed_members = []
        observed_solo_sum = None
        observed_delta = None
        observed_err_pct = None
        model_rows = {}
        top_inputs = None

    return dict(
        hypothesis_status="unproven",
        caveat="Popup split behavior is not documented online. Clean Run 3 and confounded Run 1 Towers are reported separately; Throw actions are excluded.",
        filter="Solo MAE/MAPE excludes Tower and Throw kinds; 2-unit Tower totals are analyzed here only.",
        clean_towers=clean_towers,
        clean_tower_avg=clean_avg,
        observed_members=observed_members,
        observed_solo_sum=observed_solo_sum,
        observed_solo_sum_delta=observed_delta,
        observed_solo_sum_err_pct=observed_err_pct,
        models=model_rows,
        confounded_towers=confounded_towers,
        inputs=top_inputs,
        groups=groups,
    )


def sheet_checks(data):
    checks = []
    for entry in data["unit_sheets"]:
        sheet = entry["observed"]
        char = data["db_confirmed"]["characters"][entry["db_confirmed"]]
        factor = entry["inferred"]["factor"]
        base = [v + (sheet["level"]-1)*step
                for v, step in zip(char["min"], char.get("per_lv", [0]*6))]
        expected = [math.ceil(x*factor) for x in base[:5]] + base[5:]
        checks.append(dict(**sheet, base=base, factor=factor, expected=expected,
                           match=expected == sheet["stats"]))
    return checks


def report(result):
    print("DB verified. Expected noncritical damage unless marked CRIT (scaled by CRD/100). Hybrid is an unproven diagnostic hypothesis.")
    print("Hybrid uses A^2/D below A/D=1, then 2A-D. Probe lower ratios to distinguish.")
    print("Eleven equal weights produce multiples of 11, so cannot yield the observed 48.")
    print("Scoring uses simulator hit floors for all candidates. Zero requires exact match,")
    print("included in MAE and within 5%, excluded from percentage errors. Companion D is a lower bound.")
    print("Solo table filter: clean=true and kind not in ('tower_attack', 'tower', 'throw') (Towers and Throws reported below).")
    print(f"{'Model':28} {'MAE':>7} {'MAPE':>8} {'Max abs':>9} {'Within 5%':>10} {'Zero':>7}")
    for name, s in result["models"].items():
        print(f"{name:28} {_fmt_num(s['mae'], 7, 2)} {_fmt_pct(s['mape'], 7, 2)} "
              f"{_fmt_pct(s['max_abs_pct'], 8, 2)} "
              f"{s['within_5']:7}/{s['n']} {_fmt_ratio_pct(s['zero_accuracy'], 7)}")
    for name, s in result["models"].items():
        print(f"\n{name}       observed    raw   floored   error   within 5%")
        if not s["predictions"]:
            print("  (no solo predictions)")
            continue
        for r in s["predictions"]:
            pct = "n/a" if r["error_pct"] is None else f"{r['error_pct']:+.2f}%"
            tags = []
            if r.get("crit"):
                tags.append(f"CRIT (crd={r['crd']:g}%)")
            if len(r["hits"]) > 1:
                tags.append(str(r["hits"]))
            suffix = (" " + " ".join(tags)) if tags else ""
            print(f"{r['id']:23} {r['observed']:5} {r['raw']:9.3f} {r['predicted']:5} "
                  f"{pct:>9} {str(r['within_5_pct']):>6}{suffix}")
    tower = result["tower_analysis"]
    print("\nTower analysis (unproven hypotheses; clean Run 3 separated from confounded Run 1)")
    print(tower["caveat"])

    def _print_tower_line(prefix, t):
        if len(t["split"]) == 2:
            split_text = f"{t['split'][0]} + {t['split'][1]}"
        else:
            split_text = str(t["split"])
        total_text = "n/a" if t["total"] is None else str(t["total"])
        wave_text = f" W{t['wave']}" if t["wave"] is not None else ""
        extra = f" — {t['reason']}" if prefix.startswith("    confounded") else ""
        print(f"{prefix} {t['id']} (Run {t['run']}{wave_text}): "
              f"{split_text} = {total_text} "
              f"(first popup {_fmt_pct_inline(t['first_popup_pct'], 1)}){extra}")

    def _print_group_comparison(group, indent="  "):
        if group["observed_members"]:
            parts = " + ".join(
                f"{m['actor']} avg {m['avg']:.2f}" for m in group["observed_members"]
            )
            delta_text = "n/a" if group["observed_solo_sum_delta"] is None else f"{group['observed_solo_sum_delta']:+.2f}"
            err_text = _fmt_signed_pct(group["observed_solo_sum_err_pct"], 0, 2)
            print(f"{indent}Observed solo sum: {parts} = {group['observed_solo_sum']:.2f} "
                  f"(delta {delta_text}, {err_text})")
        if group["inputs"] and group["models"]:
            d_val = group["inputs"]["D"]
            atk_sum = group["inputs"]["total_atk"]
            atk_list = " + ".join(str(m["A"]) for m in group["observed_members"])
            print(f"{indent}Model comparison (sum_of_solos [{atk_list}] vs sum_atk_first [{atk_sum}], D={d_val})")
            print(f"{indent}{'Model':28} {'Sum solos':>10} {'err%':>8} {'Sum ATK':>10} {'err%':>8}")
            for name, m in group["models"].items():
                print(f"{indent}{name:28} {m['sum_of_solos']:10.2f} {_fmt_signed_pct(m['err_pct_sum_of_solos'], 7, 2)} "
                      f"{m['sum_atk_first']:10.2f} {_fmt_signed_pct(m['err_pct_sum_atk_first'], 7, 2)}")

    groups = tower.get("groups", [])
    if len(groups) > 1:
        for idx, group in enumerate(groups, 1):
            print(f"  Group {idx} (D={group['inputs']['D']}, power={group['inputs']['power']}, resist={group['inputs']['resist']}):")
            for t in group["clean_towers"]:
                _print_tower_line("    clean", t)
            print(f"    Group Tower average: {group['clean_tower_avg']:.2f}")
            _print_group_comparison(group, indent="    ")
    else:
        for t in tower["clean_towers"]:
            _print_tower_line("  clean", t)
        if tower["clean_tower_avg"] is not None:
            print(f"  Clean Tower average: {tower['clean_tower_avg']:.2f}")
        _print_group_comparison(tower, indent="  ")

    if tower["confounded_towers"]:
        print("  Confounded Towers (excluded from clean Tower avg):")
        for t in tower["confounded_towers"]:
            _print_tower_line("    confounded", t)
    print("\nExcluded diagnostics")
    for row in result["excluded"]:
        kind_tag = f"[{row['kind']}]" if "kind" in row else ""
        print(row["id"], kind_tag, row.get("split", ""), row.get("totals", ""), row["reason"])
    print("\nUnit sheets (ceil factor on first five stats, SPD unchanged)")
    for row in result["unit_sheets"]:
        print(row["name"], "Lv", row["level"], row["base"], "x", row["factor"],
              "expected", row["expected"], "observed", row["stats"], "match", row["match"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true")
    mode.add_argument("--report", action="store_true")
    args = parser.parse_args()
    data = load_observations()
    result = dict(db_verified=True, models=score_models(data),
                  tower_analysis=tower_analysis(data),
                  unit_sheets=sheet_checks(data),
                  excluded=[s for s in data["observed"]["samples"] if not s["clean"]],
                  caveat="Hybrid and jp_wiki_expr are unproven diagnostic hypotheses. All models use simulator hit floors. Solo scores exclude Tower and Throw kinds; CRIT samples scale raw damage by CRD/100.")
    if args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        report(result)


if __name__ == "__main__":
    main()
