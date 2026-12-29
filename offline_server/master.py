"""Read-only master data and startup indexes."""
from bisect import bisect_right
from functools import cached_property, lru_cache
import json
from operator import itemgetter
from threading import Lock
from pathlib import Path
import sqlite3


def _numbers(raw, *, skip_zero=False):
    try:
        values = json.loads(raw)
        if isinstance(values, list):
            return [n for n in map(int, values) if n or not skip_zero]
    except (TypeError, ValueError, OverflowError):
        pass
    return []


def _check_page(page, page_size):
    if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= 5000:
        raise ValueError("Invalid page or page size")


class MasterData:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path).resolve()
        self._conn = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True,
                                     check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self.allowed_tables = {r[0] for r in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND (name GLOB 'm_*' OR name GLOB 'gt_*')")}
            self._load()
        except Exception:
            self.close()
            raise

    def _table(self, name):
        if not isinstance(name, str):
            raise ValueError("Invalid master table")
        if name not in self.allowed_tables:
            name = "m_" + name
        if name not in self.allowed_tables:
            raise ValueError("Unknown master table")
        return name

    def _rows(self, name):
        table = self._table(name).replace('"', '""')
        cursor = self._conn.execute(f'SELECT * FROM "{table}"')
        cursor.row_factory = None
        names = tuple(col[0] for col in cursor.description)
        for row in cursor:
            yield dict(zip(names, row))

    def _indexed(self, name):
        return {r["id"]: r for r in self._rows(name)}

    def _grouped(self, name, key="m_gacha_id", order=None):
        groups = {}
        for row in self._rows(name):
            groups.setdefault(row[key], []).append(row)
        if order:
            sort_key = itemgetter(order, "id")
            for group in groups.values():
                group.sort(key=sort_key)
        return groups

    def _load(self):
        rows, indexed, grouped = self._rows, self._indexed, self._grouped

        self.gacha_pickups = {}
        for r in rows("m_gachapickup"):
            self.gacha_pickups.setdefault(r["m_gacha_id"], set()).add(r["item_id"])
        self.gacha_series = indexed("m_gachaseries")
        self.gacha_specific_counts = grouped("m_gachaspecificcountbonus")
        self.gacha_specific_prices = {}
        for r in rows("m_gachaspecificprice"):
            self.gacha_specific_prices.setdefault(r["m_gacha_id"], {})[r["target_count"]] = r["price"]
        self.gacha_bonus_categories = grouped("m_gachabonuscategory")
        self.gacha_bonus_groups = grouped("m_gachabonusgroup", "m_gacha_bonus_category_id")
        self.gacha_bonuses = grouped("m_gachabonus", "m_gacha_bonus_group_id")
        self.gacha_bingos = grouped("m_gachabingo")
        self.characters = indexed("m_character")
        self.character_commands = grouped("m_charactercommand", "m_character_id")
        self.items = indexed("m_item")
        self.weapons = indexed("m_weapon")
        self.equipments = indexed("m_equipment")
        self.player_ranks = indexed("m_playerrank")
        self.sub_tutorial_ids = list(indexed("m_subtutorial")) if "m_subtutorial" in self.allowed_tables else []

        self.area_rewards = grouped("m_areareward", "m_area_id")
        self.episodes = indexed("m_episode")
        self.memories = indexed("m_memory")
        self.memory_stories = grouped("m_memorystory", "m_memory_id")
        self.character_stories = indexed("m_characterstory")
        self.character_stories_by_char = {}
        for row in self.character_stories.values():
            self.character_stories_by_char.setdefault(row["m_character_id"], []).append(row)
        self.home_customize_ids = {r[0] for r in self._conn.execute("SELECT id FROM m_homecustomize")}
        self.award_ids = {r[0] for r in self._conn.execute("SELECT id FROM m_award")}
        self.innocents = indexed("m_innocent")
        self.innocent_effect_values = grouped("m_innocenteffectvalue", "effect_type")
        self.player_ranks_sorted = sorted(self.player_ranks.values(), key=itemgetter("need_exp", "rank"))
        self._enemy_cache = {}
        self._enemy_lock = Lock()
        # Bind caches to this database, so reopening another database cannot reuse old rows.
        self._query = lru_cache(maxsize=256)(self._query)

    @cached_property
    def gachas(self):
        gachas = self._indexed("m_gacha")
        for g in gachas.values():
            g["_prices"] = _numbers(g["prices"])
            g["_gacha_nums"] = _numbers(g["gacha_nums"])
            g["_fix_group_ids"] = _numbers(g["fix_m_gacha_group_ids"], skip_zero=True)
            g["_count_bonus_intervals"] = _numbers(g["count_bonus_intervals"], skip_zero=True)
            g["_count_bonus_group_ids"] = _numbers(g["count_bonus_m_gacha_group_ids"], skip_zero=True)
        return gachas

    @cached_property
    def gacha_groups(self):
        return self._indexed("m_gachagroup")

    @cached_property
    def gacha_lots(self):
        return self._grouped("m_gachalot")

    @cached_property
    def gacha_selection_chars(self):
        return self._grouped("m_gachaselectioncharacter")

    @cached_property
    def areas(self):
        return self._indexed("m_area")

    @cached_property
    def character_levels(self):
        return list(self._rows("m_characterlevel"))

    @cached_property
    def character_levels_sorted(self):
        return sorted(self.character_levels, key=itemgetter("need_exp", "lv"))

    @cached_property
    def gacha_group_items(self):
        return self._grouped("m_gachagroupitem", "m_gacha_group_id")

    @cached_property
    def character_retrofits(self):
        return self._grouped("m_characterretrofit", "m_character_id", "order_no")

    @cached_property
    def mana_ranks(self):
        return {r["mana_rank"]: r for r in self._rows("m_manarank")}

    @cached_property
    def weapon_mastery_ranks(self):
        return {(r["character_type"], r["rank"]): r for r in self._rows("m_weaponmasteryrank")}

    @cached_property
    def weapon_type_commands(self):
        return self._grouped("m_weapontypecommand", "weapon_type", "weapon_mastery_lv")

    @cached_property
    def character_magic_commands(self):
        return self._grouped("m_charactermagiccommand", "m_character_id", "weapon_mastery_lv")

    @cached_property
    def command_ids(self):
        # Some type-1 retrofits point to commands absent from this master release.
        return {r[0] for r in self._conn.execute("SELECT id FROM m_command")}

    def _query(self, sql, *args):
        return [dict(r) for r in self._conn.execute(sql, args)]

    @staticmethod
    def _stage(row):
        types, ids, rarities, nums = (_numbers(row["present_" + key])
                                     for key in ("types", "ids", "rarities", "nums"))
        presents = [dict(present_type=t, present_id=i, present_num=n,
                         present_rarity=rarities[j] if j < len(rarities) else 0)
                    for j, (t, i, n) in enumerate(zip(types, ids, nums)) if t and n]
        return dict(row, _presents=presents)

    def get_stage(self, stage_id: int) -> dict | None:
        rows = self._query("SELECT * FROM m_stage WHERE id=?", stage_id)
        return self._stage(rows[0]) if rows else None

    def get_area_stages(self, area_id: int) -> list[dict]:
        return self._query("SELECT * FROM m_stage WHERE m_area_id=? ORDER BY no, sort, id", area_id)

    def get_episode_areas(self, episode_id: int) -> list[dict]:
        return self._query("SELECT * FROM m_area WHERE m_episode_id=? ORDER BY sort, id", episode_id)

    def list_stages(self, q: str = "", limit: int = 50, offset: int = 0) -> tuple[int, list[dict]]:
        if type(limit) is not int or type(offset) is not int or min(limit, offset) < 0:
            raise ValueError("Invalid limit or offset")
        where = " WHERE name LIKE ? OR id=?" if q else ""
        args = (f"%{q}%", q) if q else ()
        total = self._conn.execute("SELECT count(*) FROM m_stage" + where, args).fetchone()[0]
        rows = self._conn.execute("SELECT * FROM m_stage" + where + " ORDER BY id LIMIT ? OFFSET ?",
                                  (*args, limit, offset))
        return total, [dict(row) for row in rows]

    def get_stage_enemy_groups(self, stage_id: int) -> list[dict]:
        return self._query("SELECT * FROM m_stageenemygroup WHERE m_stage_id=? ORDER BY wave,id", stage_id)

    def get_enemy_group_positions(self, group_id: int) -> list[dict]:
        return self._query("SELECT * FROM m_enemygroupposition WHERE m_enemy_group_id=? "
                           "ORDER BY position,id", group_id)

    def get_enemies(self, enemy_ids: list[int]) -> dict[int, dict]:
        with self._enemy_lock:
            cache = self._enemy_cache
            ids = dict.fromkeys(enemy_ids)
            missing = [i for i in ids if i not in cache]
            for start in range(0, len(missing), 500):
                batch = missing[start:start + 500]
                marks = ",".join("?" for _ in batch)
                rows = self._conn.execute(f"SELECT * FROM m_enemy WHERE id IN ({marks})", batch)
                cache.update(dict.fromkeys(batch))
                cache.update((r["id"], dict(r)) for r in rows)
            result = {i: cache[i] for i in ids if cache[i] is not None}
            if len(cache) > 512:
                self._enemy_cache = dict(list(cache.items())[-512:])
            return result

    def get_stage_missions(self, stage_id: int) -> list[dict]:
        return self._query("SELECT * FROM m_stagemission WHERE m_stage_id=? ORDER BY sort,id", stage_id)

    def get_story(self, story_id: int) -> dict | None:
        rows = self._query("SELECT * FROM m_story WHERE id=?", story_id)
        return rows[0] if rows else None

    def get_story_talks(self, story_id: int) -> list[dict]:
        return self._query("SELECT * FROM m_storytalk WHERE m_story_id=? ORDER BY no,id", story_id)

    def all_story_stages(self) -> list[dict]:
        return self._query("SELECT id,m_area_id,rank,m_story_id FROM m_stage WHERE m_story_id>0 ORDER BY id")

    def compute_rank_for_exp(self, exp_total: int) -> dict:
        rows = self.player_ranks_sorted
        return rows[max(0, bisect_right(rows, exp_total, key=itemgetter("need_exp")) - 1)]

    def compute_level_for_exp(self, exp_total: int) -> int:
        rows = self.character_levels_sorted
        return rows[max(0, bisect_right(rows, exp_total, key=itemgetter("need_exp")) - 1)]["lv"]

    def read_table_page(self, table_name: str, page: int = 1, page_size: int = 1000) -> dict:
        name = self._table(table_name)
        _check_page(page, page_size)
        table = name.replace('"', '""')
        count = self._conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        max_page = (count + page_size - 1) // page_size
        rows = []
        if page <= max_page:
            rows = [dict(r) for r in self._conn.execute(
                f'SELECT * FROM "{table}" ORDER BY rowid LIMIT ? OFFSET ?',
                (page_size, (page - 1) * page_size))]
        return {"table_name": name, "page": page, "max_page": max_page,
                "updated_at": "", "rows": rows}

    def close(self):
        self._conn.close()
