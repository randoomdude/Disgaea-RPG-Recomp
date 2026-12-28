"""Transactional single-player save and wire deltas."""
from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Iterator

from .config import ServerConfig
from .master import MasterData, _check_page


_SCHEMA = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")


def _schema_info():
    # Derive trusted identifiers exclusively from the bundled DDL, never the save file.
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(_SCHEMA)
        return {name: db.execute("SELECT name, dflt_value, pk FROM pragma_table_info(?) "
                                 "ORDER BY pk, cid", (name,)).fetchall()
                for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        db.close()


_INFO = _schema_info()
SAVE_TABLES: set[str] = {t for t in _INFO if t.startswith("t_")}
_COLUMNS = {t: {name for name, _, _ in info} for t, info in _INFO.items()}
_KEYS = {t: [name for name, _, pk in info if pk] for t, info in _INFO.items()}
_JSON = {t: {name for name, default, _ in info if default in ("'[]'", "'{}'")}
         for t, info in _INFO.items()}


PLAYER_PULL_TABLE_MAP: dict[str, str] = {
    "player/abyss_gates": "t_abyss_gate",
    "player/ad_views": "",
    "player/agendas": "",
    "player/awakening": "",
    "player/badge_homes": "",
    "player/badges": "",
    "player/boosts": "t_boost",
    "player/campaigns": "",
    "player/character_collections": "t_character_collection",
    "player/character_commands": "t_character_command",
    "player/character_mana_potions": "",
    "player/characters": "t_character",
    "player/clear_areas": "t_clear_areas",
    "player/clear_episodes": "t_clear_episodes",
    "player/clear_stages": "t_clear_stage",
    "player/deck_groups": "t_deck_group",
    "player/decks": "t_deck",
    "player/equipment_collections": "t_equipment_collection",
    "player/equipment_decks": "t_equipment_deck",
    "player/equipment_effects": "t_equipment_effect",
    "player/equipments": "t_equipment",
    "player/gates": "t_gate",
    "player/home_customizes": "t_home_customize",
    "player/index": "",
    "player/innocents": "t_innocent",
    "player/items": "t_player_item",
    "player/profile": "t_player_profile",
    "player/record": "t_player_record",
    "player/stage_currents": "t_stage_current",
    "player/stage_missions": "t_stage_mission",
    "player/sub_tutorials": "t_sub_tutorial",
    "player/tag_names": "t_tag_name",
    "player/tower": "t_tower",
    "player/weapon_collections": "t_weapon_collection",
    "player/weapon_effects": "t_weapon_effect",
    "player/weapons": "t_weapon",
}

RECEIVE_REWARD_UPDATE_MAPPING = {
    "items": ("t_player_item", "list"),
    "stones": ("t_player_stone_sum", "list"),
    "character": ("t_character", "one"),
    "characters": ("t_character", "list"),
    "weapons": ("t_weapon", "list"),
    "weapon_effects": ("t_weapon_effect", "list"),
    "equipments": ("t_equipment", "list"),
    "equipment_effects": ("t_equipment_effect", "list"),
    "remove_innocent_ids": ("t_innocent", "delete_ids"),
    "innocents": ("t_innocent", "list"),
    "character_commands": ("t_character_command", "list"),
    "character_collection": ("t_character_collection", "one"),
    "t_character_collections": ("t_character_collection", "list"),
    "t_weapon_collections": ("t_weapon_collection", "list"),
    "t_equipment_collections": ("t_equipment_collection", "list"),
    "status": ("t_player_status", "one"),
    "t_home_customizes": ("t_home_customize", "list"),
    "t_events": ("t_event", "list"),
    "t_potential_kinds": ("t_potential_kind", "list"),
    "t_potential_kind_conditions": ("t_potential_condition", "list"),
    "innocent_kingdom_entries": ("t_kingdom_innocent_entry", "list"),
    "weapon_equipment_kingdom_entries": ("t_kingdom_weapon_equipment_entry", "list"),
    "record": ("t_player_record", "one"),
    "memories": ("t_memory", "list"),
    "item_world_survey": ("", "one"),
    "item": ("t_player_item", "one"),
    "abyss_gate": ("t_abyss_gate", "one"),
    "progress_management": ("t_progress_management", "one"),
}


def _table(table):
    if not isinstance(table, str) or table not in SAVE_TABLES or table not in _INFO:
        raise ValueError("Unknown save table")
    return table


def _decode(table, row):
    if row is None:
        return None
    data = dict(row)
    for key in _JSON[table]:
        if isinstance(data.get(key), str):
            data[key] = json.loads(data[key])
    return data


class Delta:
    def __init__(self):
        self.rows: dict[str, dict[int, dict]] = {}
        self.deleted: dict[str, set[int]] = {}
        self.touched_tables: set[str] = set()

    def upsert(self, table: str, row: dict):
        keys = _KEYS[_table(table)]
        pk = row[keys[0]] if len(keys) == 1 else tuple(row[k] for k in keys)
        self.deleted.get(table, set()).discard(pk)
        self.rows.setdefault(table, {})[pk] = _decode(table, row)
        self.touched_tables.add(table)

    def delete(self, table: str, pk: int):
        self.rows.get(_table(table), {}).pop(pk, None)
        self.deleted.setdefault(table, set()).add(pk)
        self.touched_tables.add(table)

    def to_after(self, mapping: dict[str, tuple[str, str]]) -> dict:
        result = {}
        for field, (table, kind) in mapping.items():
            rows = self.rows.get(table, {}).values()
            if kind == "one":
                result[field] = next(iter(rows), None)
            elif kind == "list":
                result[field] = list(rows)
            elif kind == "delete_ids":
                result[field] = sorted(self.deleted.get(table, ()))
            else:
                raise ValueError("Unknown delta kind")
        return result

    def to_update_player_data(self) -> dict:
        return self.to_after(RECEIVE_REWARD_UPDATE_MAPPING)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _many(conn, table, **filters):
    _table(table)
    if not filters.keys() <= _COLUMNS[table]:
        raise ValueError("Invalid filter")
    where = " AND ".join(f'"{k}"=?' for k in filters) or "1"
    sql = f'SELECT * FROM "{table}" WHERE {where} ORDER BY rowid'
    return [_decode(table, r) for r in conn.execute(sql, tuple(filters.values()))]


def _one(conn, table, **filters):
    return next(iter(_many(conn, table, **filters)), None)


def _write(conn, table, row, *, upsert=False):
    if table != "gacha_history":
        _table(table)
    if not row or not row.keys() <= _COLUMNS[table]:
        raise ValueError(f"Invalid columns for {table}: {row.keys() - _COLUMNS[table]}")
    names = ",".join(f'"{k}"' for k in row)
    placeholders = ",".join("?" for k in row)
    values = [json.dumps(v) if k in _JSON[table] and isinstance(v, (list, dict)) else v
              for k, v in row.items()]
    sql = f'INSERT INTO "{table}" ({names}) VALUES ({placeholders})'
    if upsert:
        keys = ",".join(_KEYS[table])
        updates = ",".join(f'"{k}"=excluded."{k}"' for k in row if k not in _KEYS[table])
        sql += f" ON CONFLICT ({keys}) DO UPDATE SET " + (updates or f"{keys}=excluded.{keys}")
    return _decode(table, conn.execute(sql + " RETURNING *", values).fetchone())


class SaveStore:
    now_str = staticmethod(now_str)

    def __init__(self, db_path: Path, config: ServerConfig):
        self.db_path = Path(db_path)
        self.config = config
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError(f"Unsupported save version {version}")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=OFF")
            if version == 0:
                ddl = _SCHEMA[_SCHEMA.index("PRAGMA user_version"):]
                self._conn.executescript("BEGIN IMMEDIATE; " + ddl + "\nCOMMIT;")
        except Exception:
            self.close()
            raise

    @contextmanager
    def tx(self) -> Iterator[tuple[sqlite3.Connection, Delta]]:
        with self._lock:
            conn, delta = self._conn, Delta()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn, delta
                stamp = now_str()
                for table in delta.touched_tables:
                    _table(table)
                    conn.execute(f'INSERT OR REPLACE INTO table_cursor(table_name,updated_at,row_count) '
                                 f'SELECT ?,?,count(*) FROM "{table}"', (table, stamp))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def next_id(self, conn, table_name: str) -> int:
        table = _table(table_name)
        if "id" not in _COLUMNS[table]:
            raise ValueError("Table does not use generated IDs")
        return conn.execute(
            f'INSERT INTO id_sequence(name,next_id) VALUES (?,(SELECT coalesce(max(id),0)+2 FROM "{table}")) '
            'ON CONFLICT(name) DO UPDATE SET next_id=max(next_id+1,excluded.next_id) '
            'RETURNING next_id-1', (table,)).fetchone()[0]

    def _put(self, conn, delta, table, row, *, insert=False):
        columns = _COLUMNS[_table(table)]
        data = dict(row)
        if "id" in columns and "id" not in data:
            data["id"] = self.next_id(conn, table)
        if "t_player_id" in columns:
            data.setdefault("t_player_id", 1)
        if "updated_at" in columns:
            data["updated_at"] = now_str()
        if insert and "created_at" in columns:
            data.setdefault("created_at", now_str())
        result = _write(conn, table, data, upsert=not insert)
        delta.upsert(table, result)
        return result

    def ensure_seeded(self, conn, delta, master: MasterData | None = None) -> dict:
        profile = self.get_profile(conn)
        if profile:
            return profile
        player = self.config.player
        stamp = now_str()

        def seed(table, **fields):
            return self._put(conn, delta, table, fields, insert=True)

        profile = seed("t_player_profile", id=1, install_date=stamp,
                       public_id=str(100000000 + secrets.randbelow(900000000)))
        seed("t_player_status", id=1, rank=1, act=player.act_max, act_max=player.act_max,
             act_at=stamp, character_max=player.caps, weapon_max=player.caps,
             equipment_max=player.caps, innocent_store_max=player.caps, deck_no=1)
        for kind, amount in enumerate((player.start_free_stones, player.start_paid_stones)):
            seed("t_player_stone_sum", id=kind + 1, stone_type=kind, num=amount)
        self.add_item(conn, delta, 101, player.start_hl)
        seed("t_player_record", t_player_id=1)
        seed("t_player_setting", id=1)
        seed("t_progress_management", id=1)
        for number in range(1, player.deck_count + 1):
            seed("t_deck", id=number, deck_no=number)
        seed("t_deck_group", id=1, deck_group_no=1)
        if self.config.tutorial.skip and master:
            for tutorial in master.sub_tutorial_ids:
                seed("t_sub_tutorial", m_sub_tutorial_id=tutorial, status=1)
        meta = {"schema_version": "1", "created_at": stamp, "player_public_id": profile["public_id"],
                "server_config_json": json.dumps(self.config.to_dict()),
                "master_db_sha256": getattr(master, "sha256", "")}
        conn.executemany("INSERT OR REPLACE INTO save_meta(key,value) VALUES (?,?)", meta.items())
        return profile

    def reset_save(self, master: MasterData | None = None) -> dict:
        with self.tx() as (conn, delta):
            for table in SAVE_TABLES:
                conn.execute(f'DELETE FROM "{_table(table)}"')
            for table in ("gacha_history", "gacha_pity", "battle_session", "id_sequence",
                          "table_cursor", "save_meta"):
                conn.execute(f'DELETE FROM "{table}"')
            return self.ensure_seeded(conn, delta, master)

    def get_profile(self, conn):
        return _one(conn, "t_player_profile", id=1)

    def update_profile(self, conn, delta, **fields):
        return self._put(conn, delta, "t_player_profile", {**fields, "id": 1})

    def get_status(self, conn):
        return _one(conn, "t_player_status", id=1)

    def update_status(self, conn, delta, **fields):
        return self._put(conn, delta, "t_player_status", {**fields, "id": 1})

    def get_stones(self, conn):
        return _many(conn, "t_player_stone_sum")

    def get_items(self, conn):
        return _many(conn, "t_player_item")

    def get_item(self, conn, m_item_id: int):
        return _one(conn, "t_player_item", m_item_id=m_item_id)

    def _balance(self, conn, delta, amount, spend, **key):
        if type(amount) is not int or amount < 0:
            raise ValueError("Amount must be a non-negative integer")
        stones = "stone_type" in key
        if stones and key["stone_type"] not in (0, 1):
            raise ValueError("Invalid stone type")
        table = "t_player_stone_sum" if stones else "t_player_item"
        row = _one(conn, table, **key) or {**key, "num": 0}
        if spend and row["num"] < amount:
            raise ValueError("Insufficient balance")
        row["num"] += -amount if spend else amount
        if stones and spend:
            row["num_used"] = row.get("num_used", 0) + amount
        if not stones and not spend:
            row["num_total"] = row.get("num_total", 0) + amount
        return self._put(conn, delta, table, row)

    def add_stones(self, conn, delta, stone_type: int, amount: int):
        return self._balance(conn, delta, amount, False, stone_type=stone_type)

    def spend_stones(self, conn, delta, stone_type: int, amount: int):
        return self._balance(conn, delta, amount, True, stone_type=stone_type)

    def add_item(self, conn, delta, m_item_id: int, amount: int):
        return self._balance(conn, delta, amount, False, m_item_id=m_item_id)

    def spend_item(self, conn, delta, m_item_id: int, amount: int):
        return self._balance(conn, delta, amount, True, m_item_id=m_item_id)

    def get_characters(self, conn):
        return _many(conn, "t_character")

    def get_character(self, conn, char_id: int):
        return _one(conn, "t_character", id=char_id)

    def insert_character(self, conn, delta, row: dict):
        return self._put(conn, delta, "t_character", row, insert=True)

    def update_character(self, conn, delta, char_id: int, **fields):
        if not self.get_character(conn, char_id):
            raise ValueError("Character does not exist")
        return self._put(conn, delta, "t_character", {**fields, "id": char_id})

    def delete_characters(self, conn, delta, char_ids: list[int]):
        removed = []
        for char_id in char_ids:
            commands = conn.execute("DELETE FROM t_character_command WHERE t_character_id=? RETURNING id",
                                    (char_id,))
            for command in commands:
                delta.delete("t_character_command", command[0])
            if conn.execute("DELETE FROM t_character WHERE id=?", (char_id,)).rowcount:
                delta.delete("t_character", char_id)
                removed.append(char_id)
        return removed

    def get_character_commands(self, conn, char_id: int | None = None):
        filters = {} if char_id is None else {"t_character_id": char_id}
        return _many(conn, "t_character_command", **filters)

    def insert_character_commands(self, conn, delta, rows: list[dict]):
        return [self._put(conn, delta, "t_character_command", row, insert=True) for row in rows]

    def upsert_character_collection(self, conn, delta, m_character_id: int, lv: int):
        table = "t_character_collection"
        row = _one(conn, table, m_character_id=m_character_id) or {"m_character_id": m_character_id}
        row["max_lv"] = max(lv, row.get("max_lv", 0))
        return self._put(conn, delta, table, row)

    def get_gacha_sums(self, conn):
        return _many(conn, "t_gacha_sum")

    def get_gacha_sum(self, conn, m_gacha_id: int):
        return _one(conn, "t_gacha_sum", m_gacha_id=m_gacha_id)

    def upsert_gacha_sum(self, conn, delta, row: dict):
        if "m_gacha_id" not in row:
            raise ValueError("Missing m_gacha_id")
        return self._put(conn, delta, "t_gacha_sum", row)

    def get_gacha_keep(self, conn, m_gacha_id: int):
        return _one(conn, "t_gacha_keep", id=m_gacha_id)

    def upsert_gacha_keep(self, conn, delta, row: dict):
        # The blueprint uses id as the banner key for keep data.
        data = dict(row)
        if "m_gacha_id" in data:
            data["id"] = data.pop("m_gacha_id")
        if "id" not in data:
            raise ValueError("Missing keep ID")
        return self._put(conn, delta, "t_gacha_keep", data)

    def get_gacha_bingos(self, conn):
        return _many(conn, "t_gacha_bingo")

    def get_presents(self, conn, status: int | None = 0):
        return _many(conn, "t_present", **({} if status is None else {"status": status}))

    def insert_present(self, conn, delta, row: dict):
        return self._put(conn, delta, "t_present", row, insert=True)

    def mark_presents_received(self, conn, delta, present_ids: list[int]):
        received = []
        for pk in present_ids:
            if _one(conn, "t_present", id=pk, status=0):
                row = {"id": pk, "status": 1, "received_at": now_str()}
                received.append(self._put(conn, delta, "t_present", row))
        return received

    def get_pity(self, conn, scope: str, scope_id: int):
        row = conn.execute("SELECT * FROM gacha_pity WHERE scope=? AND scope_id=?",
                           (scope, scope_id)).fetchone()
        return dict(row) if row else {"scope": scope, "scope_id": scope_id, "since_r4": 0,
                                      "since_r3plus": 0, "updated_at": ""}

    def upsert_pity(self, conn, scope: str, scope_id: int, since_r4: int, since_r3plus: int):
        return dict(conn.execute(
            "INSERT OR REPLACE INTO gacha_pity(scope,scope_id,since_r4,since_r3plus,updated_at) "
            "VALUES(?,?,?,?,?) RETURNING *", (scope, scope_id, since_r4, since_r3plus, now_str())
        ).fetchone())

    def insert_gacha_history(self, conn, row: dict):
        return _write(conn, "gacha_history", {"drawn_at": now_str(), **row})

    def get_gacha_history(self, conn, limit: int = 100, m_gacha_id: int | None = None):
        if type(limit) is not int or limit < 0:
            raise ValueError("Invalid history limit")
        sql = "SELECT * FROM gacha_history WHERE (? IS NULL OR m_gacha_id=?) ORDER BY seq DESC LIMIT ?"
        return [dict(r) for r in conn.execute(sql, (m_gacha_id, m_gacha_id, limit))]

    def pull_table(self, table_name: str, page: int = 1, updated_at: str | None = None,
                   page_size: int = 1000) -> list[dict]:
        table = _table(table_name)
        _check_page(page, page_size)
        sql = f'SELECT * FROM "{table}"'
        args = []
        if updated_at:
            if "updated_at" in _COLUMNS[table]:
                sql += " WHERE updated_at > ?"
                args.append(updated_at)
            else:
                sql += " WHERE EXISTS (SELECT 1 FROM table_cursor WHERE table_name=? AND updated_at>?)"
                args.extend((table, updated_at))
        sql += " ORDER BY rowid LIMIT ? OFFSET ?"
        args.extend((page_size, (page - 1) * page_size))
        with self._lock:
            return [_decode(table, r) for r in self._conn.execute(sql, args)]

    def log_request(self, method: str, req_id, params, ok: bool, error_code: int | None = None):
        with self._lock:
            self._conn.execute(
                "INSERT INTO request_log(at,method,id,params_json,ok,error_code) VALUES(?,?,?,?,?,?)",
                (now_str(), method, None if req_id is None else str(req_id),
                 json.dumps(params, ensure_ascii=False), int(ok), error_code))

    def close(self):
        with self._lock:
            self._conn.close()
