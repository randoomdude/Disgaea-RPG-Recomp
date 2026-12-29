"""Town purchases, item growth, hospital milestones and Dark Assembly votes."""
from datetime import datetime, timedelta
from threading import Lock
from weakref import WeakKeyDictionary

from .. import battle_engine
from ..battle_engine import _number, _require
from ..save import _many, now_str
from .deck import character
from .equipment import _gear


_ITEM_PRICES = {301: 5000, 302: 2500, 401: 3000, 2301: 10000, 5501: 50000}
_HOSPITAL = 800_000_000
_ASSEMBLY = 900_000_000
_COUNTERS = {1: "damage_taken_total", 2: "killed_character_total", 3: "defeat_total"}
_PRESENT = ("present_type", "present_id", "present_rarity", "present_num")
_CACHE = WeakKeyDictionary()
_LOCK = Lock()


def _tables(master):
    with _LOCK:
        if master not in _CACHE:
            milestones = master._query("SELECT * FROM m_hospital ORDER BY id")
            bills = master._query("SELECT * FROM m_agenda WHERE agenda_type IN (2,4,5,7,8,11) "
                                  "ORDER BY id")
            _CACHE[master] = milestones, {b["id"]: b for b in bills}
        return _CACHE[master]


def _completed(conn, prefix):
    return {r[0] - prefix for r in conn.execute(
        "SELECT id FROM t_mission WHERE id >= ? AND id < ? AND status = 1",
        (prefix, prefix + 100_000_000))}


def _mark(save, conn, delta, key, progress):
    save._put(conn, delta, "t_mission", dict(id=key, status=1, now_num=progress))


def _bounded(value, maximum):
    _require(_number(value, 1) <= maximum, "Value exceeds limit")
    return value


def _balance(save, conn, mid=101):
    return (save.get_item(conn, mid) or {}).get("num", 0)


def _pay(save, conn, delta, cost):
    _require(_balance(save, conn) >= cost, "Insufficient HL")
    save.spend_item(conn, delta, 101, cost)


def _rank(status):
    return max(1, int(status["shop_rank"]))


def _gear_table(master, kind):
    _require(kind in ("weapon", "equipment"), "Invalid gear kind")
    return master.weapons if kind == "weapon" else master.equipments


def shop_index(ctx, params):
    low = _bounded(params.get("rank_min", 1), 500)
    high = _bounded(params.get("rank_max", 500), 500)
    limit = _bounded(params.get("limit", 500), 500)
    q = params.get("q", "")
    _require(isinstance(q, str) and low <= high, "Invalid shop filters")
    q = q.strip().casefold()
    with ctx.save.tx() as (conn, _):
        rank = _rank(ctx.save.get_status(conn))
        hl = _balance(ctx.save, conn)

    def matches(row):
        return q in row["name"].casefold() or q in str(row["id"])

    def stock(table):
        rows = [r for r in table.values() if low <= r["item_rank"] <= min(rank, high)
                and r["price"] > 0 and matches(r)]
        return sorted(rows, key=lambda r: (-r["item_rank"], r["id"]))[:limit]

    items = [dict(ctx.master.items[mid], price=price) for mid, price in _ITEM_PRICES.items()
             if mid in ctx.master.items and matches(ctx.master.items[mid])]
    return dict(shop_rank=rank, hl=hl, weapons=stock(ctx.master.weapons),
                equipments=stock(ctx.master.equipments), items=items[:limit])


def _rarity(rng):
    roll = rng.randrange(100)
    if roll < 75:
        return rng.randrange(40)
    return rng.randrange(40, 70) if roll < 95 else rng.randrange(70, 100)


def shop_buy(ctx, params):
    kind = params.get("kind")
    mid = _number(params.get("id"), 1)
    num = _bounded(params.get("num", 1), 50 if kind == "item" else 10)
    save = ctx.save
    with save.tx() as (conn, delta):
        if kind == "item":
            _require(mid in _ITEM_PRICES and mid in ctx.master.items, "Unknown shop item")
            price = _ITEM_PRICES[mid]
        else:
            base = _gear_table(ctx.master, kind).get(mid)
            _require(base and base["price"] > 0, "Unknown shop gear")
            _require(base["item_rank"] <= _rank(save.get_status(conn)), "Shop rank too low")
            price = base["price"]
        cost = price * num
        _pay(save, conn, delta, cost)
        if kind == "item":
            granted = [save.add_item(conn, delta, mid, num)]
        else:
            grant = battle_engine.grant_weapon if kind == "weapon" else battle_engine.grant_equipment
            granted = [grant(ctx, conn, delta, mid, rarity_value=_rarity(ctx.rng)) for _ in range(num)]
        return dict(hl_spent=cost, granted=granted, after_t_data=delta.to_update_player_data())


def sell_gear(ctx, params):
    kind = params.get("kind")
    table = _gear_table(ctx.master, kind)
    ids = params.get("ids")
    _require(isinstance(ids, list) and 1 <= len(ids) <= 200, "Invalid gear list")
    ids = [_number(i, 1) for i in ids]
    _require(len(set(ids)) == len(ids), "Duplicate gear ID")
    save = ctx.save
    places = (1, 3) if kind == "weapon" else (2, 4)
    with save.tx() as (conn, delta):
        socketed = {r["place_id"] for r in save.get_innocents(conn) if r["place"] in places}
        total = 0
        for iid in ids:
            row = _gear(save, conn, kind == "weapon", iid)
            _require(not row["lock_flg"], "Gear is locked")
            _require(not row["set_chara_id"], "Gear is equipped")
            _require(iid not in socketed, "Remove socketed innocents first")
            base = table.get(row[f"m_{kind}_id"])
            _require(base, "Unknown gear")
            total += max(100, base["price"] // 2)
        for iid in ids:
            save.delete_row(conn, delta, "t_" + kind, iid)
        save.add_item(conn, delta, 101, total)
        return dict(hl_gained=total, deleted_ids=ids, after_t_data=delta.to_update_player_data())


def level_up(ctx, params):
    kind = params.get("kind")
    table = _gear_table(ctx.master, kind)
    steps = _bounded(params.get("steps", 1), 100)
    save = ctx.save
    with save.tx() as (conn, delta):
        row = _gear(save, conn, kind == "weapon", params.get("id"))
        base = table.get(row[f"m_{kind}_id"])
        _require(base, "Unknown gear")
        steps = min(steps, row["lv_max"] - row["lv"])
        _require(steps > 0, "Gear already at max level")
        cost = 200 * max(1, base["item_rank"]) * steps
        _pay(save, conn, delta, cost)
        level = row["lv"] + steps
        stats = {stat: base[stat + "_min"] + base[stat + "_per_stage"] * (level - 1)
                 for stat in battle_engine._STATS}
        update = save.update_weapon if kind == "weapon" else save.update_equipment
        gear = update(conn, delta, row["id"], lv=level, stage=row["stage"] + steps, **stats)
        return dict(after_gear=gear, hl_spent=cost, steps=steps, after_t_data=delta.to_update_player_data())


def use_item(ctx, params):
    mid = _number(params.get("m_item_id"), 1)
    num = _bounded(params.get("num", 1), 50)
    _require(mid in (301, 302, 2301), "Unsupported item")
    cid = _number(params["t_character_id"], 1) if "t_character_id" in params else None
    save = ctx.save
    with save.tx() as (conn, delta):
        target = character(save, conn, cid) if mid == 2301 else None
        _require(_balance(save, conn, mid) >= num, "Insufficient items")
        save.spend_item(conn, delta, mid, num)
        if target:
            result = dict(after_t_character=save.update_character(
                conn, delta, cid, mana=target["mana"] + 500 * num))
        else:
            status = save.get_status(conn)
            maximum = status["act_max"]
            amount = maximum * num // (2 if mid == 302 else 1)
            result = dict(after_t_status=save.update_status(
                conn, delta, act=min(2 * maximum, status["act"] + amount)))
        return dict(result, after_t_data=delta.to_update_player_data())


def _milestones(ctx, conn, record):
    claimed = _completed(conn, _HOSPITAL)
    for row in _tables(ctx.master)[0]:
        hid = row["id"]
        progress = record[_COUNTERS[row["condition_type"]]]
        yield dict(id=hid, title=row["title"], condition_type=row["condition_type"],
                   condition_num=row["condition_num"], progress=progress, claimed=hid in claimed,
                   eligible=hid not in claimed and progress >= row["condition_num"],
                   reward={key: row[key] for key in _PRESENT})


def hospital_index(ctx, params):
    with ctx.save.tx() as (conn, _):
        record = ctx.save.get_record(conn)
        status = ctx.save.get_status(conn)
        return dict(record=record, act=status["act"], act_max=status["act_max"],
                    milestones=list(_milestones(ctx, conn, record)))


def hospital_claim(ctx, params):
    all_ready = params.get("claim_all", False)
    _require(type(all_ready) is bool and all_ready != ("m_hospital_id" in params),
             "Specify a milestone or claim_all")
    hid = None if all_ready else _number(params["m_hospital_id"], 1)
    claimed, rewards = [], []
    with ctx.save.tx() as (conn, delta):
        for row in _milestones(ctx, conn, ctx.save.get_record(conn)):
            if all_ready and not row["eligible"] or not all_ready and row["id"] != hid:
                continue
            _require(not row["claimed"], "Milestone already claimed")
            _require(row["eligible"], "Milestone not reached")
            _mark(ctx.save, conn, delta, _HOSPITAL + row["id"], row["progress"])
            reward = battle_engine.grant_present_reward(ctx, conn, delta, **row["reward"])
            _require(reward["granted"], "Unsupported hospital reward")
            claimed.append(row["id"])
            rewards.append(reward)
        _require(all_ready or claimed, "Unknown milestone")
        return dict(claimed_ids=claimed, rewards=rewards, after_t_data=delta.to_update_player_data())


def heal_ap(ctx, params):
    save = ctx.save
    with save.tx() as (conn, delta):
        status = save.get_status(conn)
        cost = 0
        if status["act"] < status["act_max"]:
            if _balance(save, conn) >= 100:
                cost = 100
                _pay(save, conn, delta, cost)
            status = save.update_status(conn, delta, act=status["act_max"])
            save.update_record(conn, delta, last_healed_at=now_str())
        return dict(after_t_status=status, hl_spent=cost, after_t_data=delta.to_update_player_data())


def _available(bill, passed):
    prereq = bill["appear_m_agenda_id"]
    return prereq == 0 or prereq in passed


def _default_customizes(master):
    return {r["id"] for r in master._query("SELECT id FROM m_homecustomize WHERE default_flg = 1")}


def agenda_index(ctx, params):
    with ctx.save.tx() as (conn, _):
        status = ctx.save.get_status(conn)
        passed = _completed(conn, _ASSEMBLY)
        unlocked = _default_customizes(ctx.master) | {
            r["m_home_customize_id"] for r in _many(conn, "t_home_customize")
        }
        now = now_str()
        boosts = [r for r in _many(conn, "t_boost") if r["close_at"] > now]
        bills = []
        for aid, row in _tables(ctx.master)[1].items():
            bill = {k: row[k] for k in ("id", "agenda_type", "title", "point", "base_rate", "effect_value")}
            if row["agenda_type"] in (4, 5):
                bill["unlocked"] = int(row["effect_value"]) in unlocked
            bills.append(dict(bill, passed=aid in passed, available=_available(row, passed),
                              prereq_id=row["appear_m_agenda_id"]))
        return dict(agenda_point=status["agenda_point"], shop_rank=_rank(status),
                    act_max=status["act_max"], active_boosts=boosts, bills=bills)


def _vote(rng, rate):
    passed = rng.randrange(100) < rate
    ayes = rng.randint(3, 5) if passed else rng.randint(0, 2)
    votes = ["aye"] * ayes + ["nay"] * (5 - ayes)
    rng.shuffle(votes)
    senators = ("Prinny", "Orc", "Slime", "Imp", "Dragon")
    return passed, [dict(name=name, vote=vote) for name, vote in zip(senators, votes)]


def _apply_bill(ctx, conn, delta, bill, status):
    save = ctx.save
    kind = bill["agenda_type"]
    value = bill["effect_value"]
    if kind == 2:
        rank = max(_rank(status), int(value))
        save.update_status(conn, delta, shop_rank=rank)
        return f"Shop rank {rank}"
    if kind in (4, 5):
        mid = int(value)
        _require(mid in ctx.master.home_customize_ids, "Unknown home customization")
        save.upsert_home_customize(conn, delta, dict(m_home_customize_id=mid, new_flg=1))
        return f"Unlocked home customization {mid}"
    if kind == 7:
        end = (datetime.now() + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        for boost in value.split(","):
            save._merge_row(conn, delta, "t_boost",
                            dict(m_boost_id=bill["id"], m_boost_type=int(boost)),
                            dict(boost_title=bill["title"], effect_value=200, close_at=end))
        return f"Boost active until {end}"
    if kind == 8:
        maximum = status["act_max"] + 10
        save.update_status(conn, delta, act_max=maximum, act=max(status["act"], maximum))
        return f"Max AP {maximum}"
    _require(kind == 11, "Unsupported bill")
    present = dict(zip(_PRESENT, map(int, value.split(",")), strict=True))
    reward = battle_engine.grant_present_reward(ctx, conn, delta, **present)
    _require(reward["granted"], "Unsupported bill reward")
    return f"Granted {reward['present_num']} × item {reward['present_id']}"


def agenda_pass(ctx, params):
    aid = _number(params.get("m_agenda_id"), 1)
    bribe = params.get("bribe", False)
    _require(type(bribe) is bool, "Invalid bribe")
    bill = _tables(ctx.master)[1].get(aid)
    _require(bill, "Unknown or unsupported bill")
    save = ctx.save
    with save.tx() as (conn, delta):
        completed = _completed(conn, _ASSEMBLY)
        _require(_available(bill, completed), "Missing prerequisite bill")
        repeatable = bill["agenda_type"] == 7
        _require(repeatable or aid not in completed, "Bill already passed")
        if bill["agenda_type"] in (4, 5):
            mid = int(bill["effect_value"])
            unlocked = _default_customizes(ctx.master) | {
                r["m_home_customize_id"] for r in _many(conn, "t_home_customize")
            }
            _require(mid not in unlocked, "Home customization already unlocked")
        status = save.get_status(conn)
        points = status["agenda_point"]
        _require(ctx.config.gacha.mode == "unlimited" or points >= bill["point"],
                 "Insufficient assembly points")
        save.update_status(conn, delta, agenda_point=max(0, points - bill["point"]))
        if bribe:
            if _balance(save, conn, 401):
                save.spend_item(conn, delta, 401, 1)
            else:
                _pay(save, conn, delta, 5000)
        rate = 100 if bribe else max(1, min(100, bill["base_rate"]))
        passed, votes = _vote(ctx.rng, rate)
        effect = ""
        if passed:
            effect = _apply_bill(ctx, conn, delta, bill, status)
            if not repeatable:
                _mark(save, conn, delta, _ASSEMBLY + aid, 1)
        return dict(passed=passed, rate=rate, votes=votes, effect=effect,
                    after_t_status=save.get_status(conn), after_t_data=delta.to_update_player_data())


def agenda_recharge(ctx, params):
    with ctx.save.tx() as (conn, delta):
        status = ctx.save.get_status(conn)
        points = status["agenda_point"]
        if points >= 100:
            return dict(after_t_status=status, hl_spent=0, after_t_data=delta.to_update_player_data())
        cost = 0 if ctx.config.gacha.mode == "unlimited" else 1000
        if cost:
            _pay(ctx.save, conn, delta, cost)
        status = ctx.save.update_status(conn, delta, agenda_point=100)
        return dict(after_t_status=status, hl_spent=cost, after_t_data=delta.to_update_player_data())


HANDLERS = {
    "shop/index": shop_index,
    "shop/buy": shop_buy,
    "shop/sell_gear": sell_gear,
    "equipment/level_up": level_up,
    "item/use": use_item,
    "hospital/index": hospital_index,
    "hospital/claim": hospital_claim,
    "hospital/heal_ap": heal_ap,
    "agenda/index": agenda_index,
    "agenda/pass": agenda_pass,
    "agenda/recharge": agenda_recharge,
}
