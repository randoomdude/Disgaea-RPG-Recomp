"""Party and deck group updates."""
from ..battle_engine import _number, _require


def character(save, conn, cid):
    row = save.get_character(conn, _number(cid, 1))
    _require(row and not row["del_flg"], "Character not owned")
    return row


def deck_number(ctx, value):
    _require(_number(value, 1) <= max(20, ctx.config.player.deck_count), "Invalid deck number")
    return value


def _entries(params, selected):
    if "deck_data" in params:
        data = params["deck_data"]
        if isinstance(data, dict):
            data = [data]
        _require(isinstance(data, list) and data and all(isinstance(d, dict) for d in data),
                 "Invalid deck_data")
        return data

    parties = params.get("charaIdList")
    names = params.get("names", [])
    memories = params.get("t_memory_ids_list", [])
    _require(all(isinstance(v, list) for v in (parties, names, memories)), "Expected deck lists")
    multi = parties and isinstance(parties[0], list)
    if not multi:
        _require(selected is not None, "Missing selected deck")
        parties = [parties]
        if memories and type(memories[0]) is int:
            memories = [memories]
    entries = {}
    for key, values in (("t_character_ids", parties), ("name", names), ("t_memory_ids", memories)):
        for i, value in enumerate(values, 1):
            no = i if multi or len(values) > 1 else selected
            entries.setdefault(no, {"deck_no": no})[key] = value
    return list(entries.values())


def _save_deck(ctx, conn, delta, entry, no):
    save = ctx.save
    old = save.get_deck(conn, no) or {}
    slots = [f"pos{i}" for i in range(1, 6)]
    _require(all(not k.startswith("pos") or k in slots for k in entry), "Invalid deck slot")
    positions = entry.get("t_character_ids", entry.get("chara_ids"))
    if "t_character_ids" not in entry and "chara_ids" not in entry:
        positions = [entry.get(k, old.get(k, 0)) for k in slots]
    _require(isinstance(positions, list) and len(positions) <= 5, "Invalid party")
    members = {}
    for cid in positions:
        if _number(cid):
            _require(cid not in members, "Duplicate character")
            members[cid] = character(save, conn, cid)
    leader = _number(entry.get("leader_t_character_id", 0)) or next(iter(members), 0)
    _require(not leader or leader in members, "Leader must be in party")
    memories = entry.get("t_memory_ids")
    if memories is not None:
        _require(isinstance(memories, list), "Invalid memory list")
        owned_mems = {r["id"] for r in save.get_memories(conn)} if memories else set()
        for mid in memories:
            val = _number(mid)
            if val:
                _require(val in ctx.master.memories or val in owned_mems, "Unknown memory")
    name = entry.get("name")
    _require(name is None or isinstance(name, str), "Invalid deck name")
    return save.upsert_deck(conn, delta, no, name=name, positions=positions,
                            leader_t_character_id=leader,
                            leader_m_character_id=members[leader]["m_character_id"] if leader else 0,
                            t_memory_ids=memories)


def update_deck(ctx, params):
    selected = params.get("selectDeckNo", params.get("deck_no"))
    if "selectDeckNo" in params or "deck_no" in params:
        deck_number(ctx, selected)
    entries = _entries(params, selected)
    with ctx.save.tx() as (conn, delta):
        decks = []
        for entry in entries:
            no = deck_number(ctx, entry.get("deck_no", selected))
            decks.append(_save_deck(ctx, conn, delta, entry, no))
        if selected is None and len(entries) == 1:
            selected = decks[0]["deck_no"]
        status = (ctx.save.update_status(conn, delta, deck_no=selected)
                  if selected else ctx.save.get_status(conn))
        return dict(after_t_decks=decks, after_t_status=status)


def update_group(ctx, params):
    no = _number(params.get("deck_group_no"), 1)
    name = params.get("name")
    _require(no <= 100 and isinstance(name, str) and name.strip() and len(name) <= 32,
             "Invalid deck group")
    with ctx.save.tx() as (conn, delta):
        return dict(after_t_deck_group=ctx.save.upsert_deck_group(conn, delta, no, name))


HANDLERS = {"player/update_deck": update_deck, "player/update_deck_group": update_group}
