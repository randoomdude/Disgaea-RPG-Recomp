"""Read-only master data and startup indexes."""
import json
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

    def _load(self):
        def rows(name):
            table = self._table(name).replace('"', '""')
            for row in self._conn.execute(f'SELECT * FROM "{table}"'):
                yield dict(row)

        def indexed(name):
            return {r["id"]: r for r in rows(name)}

        def grouped(name, key="m_gacha_id"):
            groups = {}
            for row in rows(name):
                groups.setdefault(row[key], []).append(row)
            return groups

        self.gachas = indexed("m_gacha")
        for g in self.gachas.values():
            g["_prices"] = _numbers(g["prices"])
            g["_gacha_nums"] = _numbers(g["gacha_nums"])
            g["_fix_group_ids"] = _numbers(g["fix_m_gacha_group_ids"], skip_zero=True)
            g["_count_bonus_intervals"] = _numbers(g["count_bonus_intervals"], skip_zero=True)
            g["_count_bonus_group_ids"] = _numbers(g["count_bonus_m_gacha_group_ids"], skip_zero=True)
        self.gacha_lots = grouped("m_gachalot")
        self.gacha_groups = indexed("m_gachagroup")
        self.gacha_group_items = grouped("m_gachagroupitem", "m_gacha_group_id")
        self.gacha_selection_chars = grouped("m_gachaselectioncharacter")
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
        self.character_levels = list(rows("m_characterlevel"))
        self.sub_tutorial_ids = list(indexed("m_subtutorial")) if "m_subtutorial" in self.allowed_tables else []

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
