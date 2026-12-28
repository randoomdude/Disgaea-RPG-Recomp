"""Equipment assignments, party presets and innocent management."""
from ..battle_engine import _number, _require
from .deck import character, deck_number


def _weapon(kind):
    _require(_number(kind, 1) <= 4, "Invalid equipment type")
    return kind in (1, 3)


def _gear(save, conn, weapon, item):
    lookup = save.get_weapon if weapon else save.get_equipment
    row = lookup(conn, _number(item, 1))
    # Both gear tables use a JSON empty list as their default deletion flag.
    _require(row and row["del_flg"] in (0, []), "Item not owned or deleted")
    return row


def _ids(values):
    _require(isinstance(values, list), "Expected item list")
    return [_number(value) for value in values]


def _assign(save, conn, delta, assignments):
    # Plan final owners first so a swap cannot clear an item moved earlier.
    for weapon, lookup, update in ((True, save.get_weapons, save.update_weapon),
                                   (False, save.get_equipments, save.update_equipment)):
        targets = {}
        for cid, (weapons, equipment) in assignments.items():
            values = _ids(weapons if weapon else equipment)
            _require(len(values) <= (1 if weapon else 3), "Too many items")
            for slot, item in enumerate(values, 1):
                if item:
                    _require(item not in targets, "Duplicate item")
                    _gear(save, conn, weapon, item)
                    targets[item] = (cid, slot)
        for row in lookup(conn):
            item = row["id"]
            if item in targets or row["set_chara_id"] in assignments:
                owner, slot = targets.get(item, (0, 0))
                update(conn, delta, item, set_chara_id=owner, set_no=slot)
    return (list(delta.rows.get("t_weapon", {}).values()),
            list(delta.rows.get("t_equipment", {}).values()))


def change(ctx, params):
    with ctx.save.tx() as (conn, delta):
        char = character(ctx.save, conn, params.get("t_character_id"))
        weapons = params.get("set_weapon_id_list", [params.get("t_weapon_id", 0)])
        equipment = params.get("set_equipment_id_list", params.get("t_equipment_ids", []))
        w, e = _assign(ctx.save, conn, delta, {char["id"]: (weapons, equipment)})
        return dict(t_weapons=w, t_equipments=e, t_characters=[char])


_PRESET_KEYS = ("t_weapon_ids", "t_equipment_ids1", "t_equipment_ids2", "t_equipment_ids3")


def update_preset(ctx, params):
    no = _number(params.get("equipment_deck_no"), 1)
    pos = _number(params.get("character_position"), 1)
    _require(pos <= 5, "Invalid character position")
    fields = {}
    if "name" in params:
        _require(isinstance(params["name"], str), "Invalid preset name")
        fields["name"] = params["name"]
    data = dict(character_position=pos, deck_no=_number(params.get("deck_no", 0)),
                t_character_id=_number(params.get("t_character_id", 0)))
    with ctx.save.tx() as (conn, delta):
        for key in _PRESET_KEYS:
            data[key] = _ids(params.get(key, []))
            for item in data[key]:
                if item:
                    _gear(ctx.save, conn, key == "t_weapon_ids", item)
        fields[f"position{pos}"] = data
        row = ctx.save.upsert_equipment_deck(conn, delta, no, **fields)
        return dict(after_t_equipment_decks=[row])


def _slot(values, pos):
    # Accept a single-position list or a column indexed by party position.
    if len(values) == 1:
        return values[0]
    return values[pos - 1] if len(values) >= pos else 0


def apply_preset(ctx, params):
    no = deck_number(ctx, params.get("deck_no"))
    preset_no = _number(params.get("equipment_deck_no"), 1)
    with ctx.save.tx() as (conn, delta):
        deck = ctx.save.get_deck(conn, no)
        preset = ctx.save.get_equipment_deck(conn, preset_no)
        _require(deck and preset, "Unknown deck or equipment preset")
        assignments = {}
        chars = []
        for pos in range(1, 6):
            cid = deck[f"pos{pos}"]
            if not cid:
                continue
            chars.append(character(ctx.save, conn, cid))
            data = preset[f"position{pos}"] or {}
            weapon, *equipment = [_slot(data.get(k, []), pos) for k in _PRESET_KEYS]
            assignments[cid] = ([weapon], equipment)
        w, e = _assign(ctx.save, conn, delta, assignments)
        return dict(after_t_weapons=w, after_t_equipments=e, after_t_characters=chars,
                    after_t_character_commands=[])


def _innocent(save, conn, iid, *, unlocked=True):
    row = save.get_innocent(conn, _number(iid, 1))
    _require(row, "Unknown innocent")
    _require(not unlocked or not row["lock_flg"], "Innocent is locked")
    return row


def _move(save, conn, delta, changes, target=None):
    _require(isinstance(changes, list), "Invalid innocent changes")
    planned = []
    seen = set()
    used_slots = set()
    for i, change in enumerate(changes, 1):
        if type(change) is int:
            change = {"t_innocent_id": change}
        _require(isinstance(change, dict), "Invalid innocent")
        iid = change.get("t_innocent_id")
        _innocent(save, conn, iid)
        _require(iid not in seen, "Duplicate innocent")
        seen.add(iid)
        if target is None:
            place = _number(change.get("place", 0))
            item = _number(change.get("place_id", 0))
            if item:
                _gear(save, conn, _weapon(place), item)
            else:
                place = 0
        else:
            place, item = target
        slot = _number(change.get("place_no", i if target else 0)) if item else 0
        if item and slot:
            dest = (place, item, slot)
            _require(dest not in used_slots, "Duplicate innocent slot")
            used_slots.add(dest)
        planned.append((iid, place, item, slot))
    if used_slots:
        for row in save.get_innocents(conn):
            if row["id"] not in seen and row["place_id"] and row["place_no"]:
                _require((row["place"], row["place_id"], row["place_no"]) not in used_slots,
                         "Innocent slot already occupied")
    return [save.update_innocent(conn, delta, iid, place=place, place_id=item, place_no=slot)
            for iid, place, item, slot in planned]


def detail(ctx, params):
    kind = params.get("equip_type")
    weapon = _weapon(kind)
    item = params.get("t_equip_id")
    flags = {}
    for key in ("lock_flg", "innocent_auto_obey_flg"):
        if key in params:
            value = params[key]
            _require(type(value) in (bool, int) and value in (0, 1), "Invalid flag")
            flags[key] = int(value)
    with ctx.save.tx() as (conn, delta):
        row = _gear(ctx.save, conn, weapon, item)
        if flags:
            update = ctx.save.update_weapon if weapon else ctx.save.update_equipment
            row = update(conn, delta, item, **flags)
        moved = _move(ctx.save, conn, delta, params.get("change_innocent_list", []), (kind, item))
        return dict(t_weapon=row if weapon else None, t_equipment=None if weapon else row,
                    t_innocents=moved)


def replace(ctx, params):
    changes = params.get("change_innocent_list", [params])
    _require(changes, "Missing innocent changes")
    with ctx.save.tx() as (conn, delta):
        return dict(after_t_innocents=_move(ctx.save, conn, delta, changes))


def _batch(values):
    ids = _ids(values)
    _require(ids and len(ids) == len(set(ids)), "Expected unique innocent ids")
    return ids


def remove(ctx, params):
    ids = _batch(params.get("t_innocent_ids", [params.get("t_innocent_id")]))
    with ctx.save.tx() as (conn, delta):
        updated = []
        for iid in ids:
            _innocent(ctx.save, conn, iid)
            updated.append(ctx.save.update_innocent(conn, delta, iid, place=0, place_id=0, place_no=0))
        return dict(after_t_innocents=updated, remove_innocent_ids=ids)


def sell(ctx, params):
    ids = _batch(params.get("t_innocent_ids"))
    with ctx.save.tx() as (conn, delta):
        amount = sum(100 * max(1, _innocent(ctx.save, conn, iid)["effect_rank"]) for iid in ids)
        removed = ctx.save.delete_innocents(conn, delta, ids)
        ctx.save.add_item(conn, delta, 101, amount)
        return dict(remove_innocent_ids=removed,
                    after_t_items=list(delta.rows.get("t_player_item", {}).values()),
                    after_t_data=delta.to_update_player_data())


HANDLERS = {
    "player/change_chara_equipment": change,
    "weapon_equipment/update_equipment_deck": update_preset,
    "weapon_equipment/change_deck_equipments": apply_preset,
    "player/update_equip_detail": detail,
    "innocent/remove": remove, "innocent/replace": replace, "innocent/sell": sell,
}
