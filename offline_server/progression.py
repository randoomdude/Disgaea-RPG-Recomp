"""Shared character progression and equipment effects for offline play."""
import json
import re

STATS = ("hp", "atk", "def", "inte", "res", "spd")
_RETROFIT_STATS = {3: STATS[:-1], 6: ("atk",), 8: ("inte",), 14: ("hp",)}
_INNOCENT_STAT = re.compile(r"(HP|ATK|DEF|INT|RES|SPD)\+?\{([0-5])\}([%％]?)")


def level_cap_for_character(char, *, unlimited=True) -> int:
    if unlimited:
        return 9999
    return min(9999, 100 * (1 + max(0, int(char.get("rebirth_num", 0)))))


def _array(value):
    if isinstance(value, str) and len(value) <= 4096:
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return []
    return value if isinstance(value, list) else []


def retrofit_ids(char) -> list[int]:
    ids = _array(char.get("m_character_retrofit_ids"))
    return [i for i in ids if type(i) is int and i > 0]


def _unlocked(master, char):
    ids = set(retrofit_ids(char))
    if ids:
        for row in master.character_retrofits.get(char["m_character_id"], ()):
            if row["id"] in ids:
                yield row


def recalculate_character_stats(master, char) -> dict[str, int]:
    """Clean-room stat model grounded in master tables in disgaea.sqlite3.

    This is not proven original native code (0 / 82,515 original native method bodies verified).
    """
    base = master.characters[char["m_character_id"]]
    awake = 1.0 + 0.10 * max(0, char.get("rarity", base["base_rare"]) - base["base_rare"])
    rebirth = 1.0 + 0.02 * min(50, max(0, char.get("rebirth_num", 0)))
    bonuses = dict.fromkeys(STATS, 0)
    for row in _unlocked(master, char):
        for stat in _RETROFIT_STATS.get(row["retrofit_type"], ()):
            bonuses[stat] += row["retrofit_value"]

    stats = {}
    for stat in STATS:
        value = base[stat + "_min"] + base[stat + "_per_lv"] * (char["lv"] - 1)
        mana = master.mana_ranks.get(char.get("mana_rank_" + stat, 0), {})
        if stat == "spd":
            value = round(value + mana.get("up_spd", 0))
        else:
            pct = bonuses[stat] + mana.get("up_param", 0)
            value = round(value * awake * rebirth * (1.0 + pct / 100.0))
            value += int(char.get("status_up_" + stat, 0))
        stats[stat] = max(1, value)
    return stats


def _eligible_commands(master, char):
    mid = char["m_character_id"]
    for skill in sorted(master.character_commands.get(mid, ()), key=lambda r: (r["lv"], r["id"])):
        if skill["learn_type"] == 1 and skill["lv"] <= char["lv"]:
            yield skill["m_command_id"]
    for row in _unlocked(master, char):
        if row["retrofit_type"] == 1:
            yield row["retrofit_value"]
    for wt in range(1, 10):
        for skill in master.weapon_type_commands.get(wt, ()):
            if skill["weapon_mastery_lv"] <= char.get(f"weapon_mastery_rank_{wt}", 0):
                yield skill["m_command_id"]
    for skill in master.character_magic_commands.get(mid, ()):
        if skill["weapon_mastery_lv"] <= char.get("weapon_mastery_rank_7", 0):
            yield skill["m_command_id"]


def sync_learned_commands(save, master, conn, delta, char) -> tuple[list[dict], dict]:
    cid = char["id"]
    known = {r["m_command_id"] for r in save.get_character_commands(conn, cid)}
    new = []
    for cmd in _eligible_commands(master, char):
        if cmd > 0 and cmd not in known and cmd in master.command_ids:
            known.add(cmd)
            new.append(dict(t_character_id=cid, m_command_id=cmd, lv=1))
    learned = save.insert_character_commands(conn, delta, new)
    slots = [f"m_command_id_{i}" for i in range(1, 5)]
    equipped = {char[k] for k in slots}
    changes = dict(zip((k for k in slots if not char[k]),
                       (r["m_command_id"] for r in learned if r["m_command_id"] not in equipped)))
    if changes:
        char = save.update_character(conn, delta, cid, **changes)
    return learned, char


def retrofit_element_resists(master, char) -> tuple[int, int, int, int]:
    values = [0, 0, 0, 0]
    for row in _unlocked(master, char):
        index = row["retrofit_type"] - 10
        if 0 <= index < 4:
            values[index] += row["retrofit_value"]
    return tuple(values)


def innocent_stat_bonuses(master, gear_row, innocents) -> dict[str, int]:
    """Read only stat placeholders. INT maps to inte, and SPD{0}増加 is flat."""
    places = (1, 3) if "m_weapon_id" in gear_row else (2, 4)
    totals = dict.fromkeys(STATS, 0)
    for row in innocents:
        if row.get("place") not in places or row.get("place_id") != gear_row["id"]:
            continue
        base = master.innocents.get(row.get("m_innocent_id"), {})
        values = _array(row.get("effect_values"))
        if not values or len(values) > 6:
            continue
        for name, index, percent in _INNOCENT_STAT.findall((base.get("description_format") or "")[:256]):
            if int(index) >= len(values):
                continue
            value = values[int(index)]
            # Master effects range up to 168,000. Reject non-finite and implausible inputs.
            if type(value) not in (int, float) or not 0 <= value <= 1_000_000:
                continue
            stat = "inte" if name == "INT" else name.lower()
            totals[stat] += gear_row.get(stat, 0) * value / 100 if percent else value
    return {stat: round(value) for stat, value in totals.items()}
