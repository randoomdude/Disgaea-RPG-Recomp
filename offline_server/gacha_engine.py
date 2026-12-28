"""Master-driven draws. The caller owns the transaction and request lock."""
import random
from fractions import Fraction
from math import lcm
from uuid import uuid4

from .rpc import ApiError
from .save import now_str


def _require(condition, message):
    if not condition:
        raise ApiError(400, 400, message)


def grant_character(ctx, conn, delta, m_character_id: int, *, rarity: int | None = None,
                    level: int = 1, max_level: int = 0, color_variation: int = 0
                    ) -> tuple[dict, list[dict], dict]:
    master, save = ctx.master, ctx.save
    char = master.characters.get(m_character_id)
    _require(char, "Unknown character")
    lv = max(1, level)
    row = dict(m_character_id=m_character_id, m_character_name_id=m_character_id,
               rarity=char["base_rare"] if rarity is None else rarity, lv=lv,
               color_variation=color_variation, m_leader_skill_lv=1)
    for stat in ("hp", "atk", "def", "inte", "res", "spd"):
        row[stat] = char[stat + "_min"] + char[stat + "_per_lv"] * (lv - 1)
    row.update({k: v for k, v in char.items()
                if k.startswith(("weapon_mastery_rank_", "m_leader_skill_id"))})
    skills = sorted((c for c in master.character_commands.get(m_character_id, ())
                     if c["learn_type"] == 1 and c["lv"] <= lv),
                    key=lambda c: (c["lv"], c["id"]))
    commands = list(dict.fromkeys(c["m_command_id"] for c in skills))
    row.update({f"m_command_id_{i}": cid for i, cid in enumerate(commands[:4], 1)})
    owned = save.insert_character(conn, delta, row)
    learned = save.insert_character_commands(conn, delta, [
        dict(t_character_id=owned["id"], m_command_id=cid, lv=1) for cid in commands])
    collection = save.upsert_character_collection(conn, delta, m_character_id, lv)
    return owned, learned, collection


def _banner(ctx, gid):
    _require(type(gid) is int and gid in ctx.master.gachas, "Unknown banner")
    return ctx.master.gachas[gid]


def _series_counts(ctx, sums):
    counts = {}
    for row in sums:
        sid = ctx.master.gachas.get(row["m_gacha_id"], {}).get("m_gacha_series_id")
        if sid:
            counts[sid] = max(counts.get(sid, 0), row["series_draw_count"])
    return counts


def _available(ctx, g, row, series_count, stamp, num: int = 1):
    cfg = ctx.config.gacha
    if cfg.mode == "unlimited":
        return True
    if not cfg.ignore_open_close and not g["open_at"] <= stamp < g["close_at"]:
        return False
    if not cfg.ignore_limits and g["limit_type"] and row.get("sum", 0) + num > g["limit_num"]:
        return False
    series = ctx.master.gacha_series.get(g["m_gacha_series_id"])
    return (cfg.ignore_series_limits or not series or not series["limit_type"]
            or series_count + num <= series["limit_num"])


def list_available_gachas(ctx, conn) -> dict:
    ids = sorted(ctx.master.gachas)
    cfg = ctx.config.gacha
    if cfg.mode != "unlimited" and not cfg.all_gachas_available:
        sums = {s["m_gacha_id"]: s for s in ctx.save.get_gacha_sums(conn)}
        counts = _series_counts(ctx, sums.values())
        stamp = now_str()
        ids = [i for i in ids if _available(ctx, ctx.master.gachas[i], sums.get(i, {}),
               counts.get(ctx.master.gachas[i]["m_gacha_series_id"], 0), stamp)]
    keep = conn.execute("SELECT id FROM t_gacha_keep WHERE selected_m_gacha_group_item_ids != '[]' "
                        "ORDER BY id LIMIT 1").fetchone()
    return dict(ids=ids, private_gachas=[], drawable_gachas=ids,
                not_kept_m_gacha_id=keep[0] if keep else 0)


def _selection(ctx, g, ids):
    rows = ctx.master.gacha_selection_chars.get(g["id"], [])
    by_id = {c["m_character_id"]: c for c in rows}
    by_id.update({c["id"]: c for c in rows})
    _require(isinstance(ids, list) and len(ids) <= g["selectable_count"]
             and all(type(i) is int and i in by_id for i in ids), "Invalid selection")
    selected = [by_id[i] for i in ids]
    _require(len({c["m_character_id"] for c in selected}) == len(ids), "Duplicate selection")
    return selected or rows[:g["selectable_count"]]


def select_gacha_items(ctx, conn, delta, m_gacha_id: int, selection_ids: list[int]) -> dict:
    g = _banner(ctx, m_gacha_id)
    _require(g["selectable_count"] > 0, "Banner does not support selection")
    _selection(ctx, g, selection_ids)
    row = ctx.save.upsert_gacha_sum(conn, delta, dict(
        m_gacha_id=m_gacha_id, m_gacha_selection_character_ids=selection_ids))
    return {"after_gacha_sum": row}


def _charge(ctx, conn, delta, g, idx, num, free, item_id, count):
    cfg, save = ctx.config.gacha, ctx.save
    if free and cfg.mode != "unlimited":
        _require(g["gacha_type"] in (2, 4) or (idx < len(g["_prices"]) and g["_prices"][idx] == 0),
                 "Banner is not free")
    if free:
        save.update_status(conn, delta, last_free_gacha_at=now_str())
    if free or cfg.mode == "unlimited" or not cfg.price_multiplier:
        return {}, []
    if g["price_type"] == 4:
        _require(type(item_id) is int and item_id > 0 and item_id in ctx.master.items,
                 "Valid ticket item ID required")
        _require((save.get_item(conn, item_id) or {}).get("num", 0) >= num, "Insufficient tickets")
        return {"ticket_item_id": item_id}, [save.spend_item(conn, delta, item_id, num)]
    _require(idx < len(g["_prices"]), "Missing price")
    unit = ctx.master.gacha_specific_prices.get(g["id"], {}).get(count, g["_prices"][idx])
    price = round(unit * cfg.price_multiplier)
    stones = {s["stone_type"]: s["num"] for s in save.get_stones(conn)}
    first = min(price, stones.get(0, 0)) if g["price_type"] == 2 else 0
    paid = price - first
    _require(stones.get(1, 0) >= paid, "Insufficient stones")
    for kind, amount in enumerate((first, paid)):
        if amount:
            save.spend_stones(conn, delta, kind, amount)
    return dict(price_paid_free=first, price_paid_paid=paid), []


def _pick(rng, rows, weights):
    # Scale fractional configuration values to exact integer intervals.
    scale = lcm(*(w.denominator for w in weights))
    units = [int(w * scale) for w in weights]
    total = sum(units)
    _require(total > 0, "Empty or zero-weight draw pool")
    ticket = rng.randrange(total)
    for row, weight in zip(rows, units):
        ticket -= weight
        if ticket < 0:
            return row


def _lot(ctx, g, rng, misses):
    master, cfg = ctx.master, ctx.config.gacha
    lots = master.gacha_lots.get(g["id"], [])
    _require(lots, "Missing lots")
    ranks = [master.gacha_groups[lot["m_gacha_group_id"]]["rarity"] for lot in lots]
    rates, pity = cfg.rates, cfg.pity
    overrides = rates["override_lot_weights"] if rates["source"] == "override" else {}
    weights = [Fraction(str(overrides.get(str(rank), overrides.get(rank, lot["rate"]))))
               for rank, lot in zip(ranks, lots)]
    top = max(ranks)
    hard = (pity["mode"] == "hard" and pity["hard_r4_every"] > 0
            and misses >= pity["hard_r4_every"])
    if hard:
        weights = [lot["rate"] if rank == top else 0 for lot, rank in zip(lots, ranks)]
    elif pity["mode"] == "soft" and misses >= pity["soft_start"]:
        total = sum(weights)
        high = sum(w for w, rank in zip(weights, ranks) if rank == top)
        low = total - high
        gain = min(low, total * (misses - pity["soft_start"] + 1)
                   * pity["soft_step_permille"] / 1000)
        if gain:
            weights = [((w * (high + gain) / high if high else gain / ranks.count(top))
                        if rank == top else w * (low - gain) / low)
                       for w, rank in zip(weights, ranks)]
    return _pick(rng, lots, weights), "pity" if hard else "lot"


def _draw(ctx, g, row, rng, pity, group=None, source="lot"):
    master, gid = ctx.master, g["id"]
    lot = {}
    if group is None:
        lot, source = _lot(ctx, g, rng, pity["since_r4"])
        group = lot["m_gacha_group_id"]
    if lot.get("selection_flg"):
        pool = _selection(ctx, g, row.get("m_gacha_selection_character_ids", []))
        _require(pool, "Empty selection pool")
        sc = rng.choice(pool)
        item = dict(sc, item_type=2, item_id=sc["m_character_id"], color_variation=0,
                    effect_rank=0)
        source = "selection"
    else:
        pool = master.gacha_group_items.get(group, [])
        pickup = master.gacha_pickups.get(gid, ())
        boost = Fraction(str(ctx.config.gacha.rates["pickup_boost"]))
        item = _pick(rng, pool, [i["rate"] * (boost if i["item_id"] in pickup else 1)
                                 for i in pool])
    result = {k: item[k] for k in ("id", "item_type", "item_id", "rarity", "level",
                                    "max_level", "effect_rank", "color_variation")}
    for key, rarity in (("since_r4", 4), ("since_r3plus", 3)):
        pity[key] = 0 if item["rarity"] >= rarity else pity[key] + 1
    return result, dict(source=source, m_gacha_group_id=group, m_gacha_lot_id=lot.get("id"),
                        m_gacha_group_item_id=None if source == "selection" else item["id"])


def _bonus_groups(master, g, before, after):
    for interval, group in zip(g["_count_bonus_intervals"], g["_count_bonus_group_ids"]):
        for n in range(before // interval + 1, after // interval + 1):
            if g["count_bonus_loop_max"] and n > g["count_bonus_loop_max"]:
                break
            if g["count_bonus_max"] and n * interval > g["count_bonus_max"]:
                break
            yield group, "count_bonus"
    for bonus in master.gacha_specific_counts.get(g["id"], ()):
        if before < bonus["bonus_count"] <= after:
            yield bonus["m_gacha_group_id"], "specific_bonus"


def _presents(ctx, conn, delta, g, rng, before, after):
    master = ctx.master
    awarded = []
    for cat in master.gacha_bonus_categories.get(g["id"], ()):
        groups = master.gacha_bonus_groups.get(cat["id"], ())
        interval, mode = cat["loop_interval"], cat["loop_type"]
        if mode == -1:
            continue
        # Step zero is a single weighted reward per purchase.
        for count in range(before + 1, after + 1):
            step = count
            if interval and mode == 1:
                step = (count - 1) % interval + 1
            elif interval and mode == 2:
                step = min(count, interval)
            choices = [r for r in groups if r["step"] == step or
                       (r["step"] == 0 and count == after)]
            if not choices:
                continue
            group = _pick(rng, choices, [r["rate"] for r in choices])
            awarded.append(group["id"])
            for bonus in master.gacha_bonuses.get(group["id"], ()):
                gift = {k: bonus[k] for k in ("present_type", "present_id", "present_num",
                                               "present_rarity")}
                ctx.save.insert_present(conn, delta, dict(gift, message=g["name"],
                                                          option_value=bonus["effect_rank"]))
    return awarded


def _prepare(ctx, conn, delta, gid, num, free, item_id, count, rng):
    g, save = _banner(ctx, gid), ctx.save
    nums = g["_gacha_nums"]
    _require(type(num) is int and 0 <= num <= 100 and
             ((nums == [0] and num in (0, 1)) or (num > 0 and num in nums)),
             "Unsupported draw count")
    idx = 0 if nums == [0] else nums.index(num)
    num = num or 1
    save.ensure_seeded(conn, delta, ctx.master)
    row = save.get_gacha_sum(conn, gid) or {"m_gacha_id": gid}
    stamp = now_str()
    sid = g["m_gacha_series_id"]
    series = (_series_counts(ctx, save.get_gacha_sums(conn)).get(sid, 0)
              if sid else row.get("series_draw_count", 0))
    _require(_available(ctx, g, row, series, stamp, num), "Banner closed or limit reached")
    before = row.get("total_draw_count", 0)
    pricing_count = before if (ctx.config.gacha.mode != "unlimited" or count is None) else count
    payment, items = _charge(ctx, conn, delta, g, idx, num, free, item_id, pricing_count)
    fixed = [i for i in g["_fix_group_ids"] if ctx.master.gacha_group_items.get(i)]
    slots = [None] * num
    if num > 1:
        for i, group in enumerate(fixed[:num], 1):
            slots[-i] = group
    pity = save.get_pity(conn, "gacha", gid)
    draws = [_draw(ctx, g, row, rng, pity, group, "fixed") for group in slots]
    counter = row.get("count_bonus_draw_count", 0)
    for group, source in _bonus_groups(ctx.master, g, counter, counter + num):
        # Some event banners reference bonus groups absent from this master dump.
        if group not in ctx.master.gacha_groups:
            continue
        draws.append(_draw(ctx, g, row, rng, pity, group, source))
    save.upsert_pity(conn, "gacha", gid, pity["since_r4"], pity["since_r3plus"])
    row.update(sum=row.get("sum", 0) + num, total_draw_count=before + num,
               count_bonus_draw_count=counter + num, series_draw_count=series + num,
               last_draw_at=stamp)
    row = save.upsert_gacha_sum(conn, delta, row)
    rewards = _presents(ctx, conn, delta, g, rng, before, before + num)
    return draws, row, payment, items, rewards


def _grant_result(ctx, conn, delta, result):
    char, commands, collection = grant_character(
        ctx, conn, delta, result["item_id"], rarity=result["rarity"], level=result["level"],
        max_level=result["max_level"], color_variation=result["color_variation"])
    result["id"] = char["id"]
    return char, commands, collection


def execute_gacha(ctx, conn, delta, *, m_gacha_id: int, num: int, is_gacha_free: bool = False,
                  item_type: int = 0, item_id: int = 0, total_draw_count: int | None = None,
                  source_override: str | None = None, rng: random.Random | None = None) -> dict:
    draws, row, payment, items, rewards = _prepare(
        ctx, conn, delta, m_gacha_id, num, is_gacha_free, item_id, total_draw_count, rng or ctx.rng)
    batch = uuid4().hex
    characters, commands, collections = [], [], {}
    for index, (result, meta) in enumerate(draws):
        char, learned, collection = _grant_result(ctx, conn, delta, result)
        characters.append(char)
        commands.extend(learned)
        collections[collection["id"]] = collection
        if source_override:
            meta["source"] = source_override
        # Record the purchase once so SUM(price_paid_*) equals the actual debit.
        ctx.save.insert_gacha_history(conn, dict(
            meta, **(payment if index == 0 else {}), batch_id=batch, slot_index=index,
            m_gacha_id=m_gacha_id, item_type=result["item_type"], item_id=result["item_id"],
            rarity=result["rarity"], t_character_id=char["id"],
            total_draw_count_after=row["total_draw_count"],
            series_draw_count_after=row["series_draw_count"]))
    return dict(gacha_result=[r for r, _ in draws], after_t_characters=characters,
                after_t_character_commands=commands, after_t_weapons=[], after_t_equipments=[],
                after_t_innocents=[], after_stone_sum=ctx.save.get_stones(conn), after_t_item=items,
                after_t_character_collections=list(collections.values()),
                after_t_status=ctx.save.get_status(conn), after_gacha_sum=row, after_t_ad_view=None,
                m_gacha_bonus_group_ids=rewards, review_flg=False, overflow_exchange_ticket=False,
                t_potential_kinds=[], t_potential_kind_conditions=[], after_t_gacha_bingo=None)


_KEEP = "selected_m_gacha_group_item_ids"


def execute_keep_lottery(ctx, conn, delta, *, m_gacha_id: int, num: int, item_type: int = 0,
                         item_id: int = 0, rng: random.Random | None = None) -> dict:
    g = _banner(ctx, m_gacha_id)
    _require(g["keep_gacha_count"] > 0, "Banner does not support keep gacha")
    draws, row, _, _, _ = _prepare(ctx, conn, delta, m_gacha_id, num, False, item_id,
                                   None, rng or ctx.rng)
    results = [r for r, _ in draws]
    keep = ctx.save.upsert_gacha_keep(conn, delta, {"id": m_gacha_id, _KEEP: results,
                                                   "selected_count": len(results)})
    return dict(gacha_result=results, after_gacha_sum=row, after_stone_sum=ctx.save.get_stones(conn),
                after_t_gacha_keep=keep, after_t_data=delta.to_update_player_data())


def execute_keep_resume(ctx, conn, *, m_gacha_id: int) -> dict:
    _banner(ctx, m_gacha_id)
    row = ctx.save.get_gacha_keep(conn, m_gacha_id)
    return dict(gacha_result=row[_KEEP] if row else [], t_gacha_keep=row)


def execute_keep_confirm(ctx, conn, delta, *, m_gacha_id: int, select_count: int,
                         select_group_item_ids: list[int]) -> dict:
    g = _banner(ctx, m_gacha_id)
    _require(g["keep_gacha_count"] > 0, "Banner does not support keep gacha")
    pool = execute_keep_resume(ctx, conn, m_gacha_id=m_gacha_id)["gacha_result"]
    ids = select_group_item_ids
    _require(type(select_count) is int and isinstance(ids, list)
             and 0 < len(ids) <= min(select_count, g["keep_gacha_count"])
             and len(ids) <= len(pool)
             and all(type(i) is int for i in ids), "Select pending candidates")
    chosen = {}
    for key in ids:
        match = next((i for i, r in enumerate(pool) if r["id"] == key and i not in chosen), None)
        _require(match is not None, "Invalid keep selection")
        chosen[match] = pool[match]
    for result in chosen.values():
        _grant_result(ctx, conn, delta, result)
    conn.execute("DELETE FROM t_gacha_keep WHERE id=?", (m_gacha_id,))
    delta.delete("t_gacha_keep", m_gacha_id)
    return dict(gacha_result=list(chosen.values()), after_t_gacha_keep=None,
                after_t_data=delta.to_update_player_data())

