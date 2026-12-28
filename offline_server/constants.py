"""Runtime constants loader for Defines.SyncConstDefineData.SyncDefineData.

Loads the 1,084-field default mapping from
``offline_server/data/sync_define_defaults.json`` (stdlib only).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path(__file__).resolve().parent / "data" / "sync_define_defaults.json"

VERIFIED_KEYS: frozenset[str] = frozenset(
    {
        # Gacha types
        "gacha_type_character",
        "gacha_type_tutorial",
        "gacha_type_limit_num",
        "gacha_type_daily_free",
        "gacha_type_beginner",
        # Gacha price types
        "gacha_price_type_stone_or_ticket",
        "gacha_price_type_paid_stone",
        "gacha_price_type_ticket",
        # Gacha limit types
        "gacha_limit_type_none",
        "gacha_limit_type_day",
        "gacha_limit_type_month",
        "gacha_limit_type_total",
        # Gacha campaign types
        "gacha_campaign_type_none",
        "gacha_campaign_type_random_item_bonus",
        "gacha_campaign_type_stepup_item_bonus",
        # Present types (value 5 is skipped across all 54 DB tables)
        "present_type_item",
        "present_type_character",
        "present_type_weapon",
        "present_type_equipment",
        "present_type_home_customize",
        "present_type_equip_innocent",
        "present_type_innocent",
        "present_type_memory",
        "present_type_award",
        # Character types & gender
        "char_type_human",
        "char_type_monster",
        "character_special_type_none",
        "character_special_type_purinny",
        "male",
        "female",
        # Weapon types (0..9)
        "weapon_type_empty",
        "weapon_type_sword",
        "weapon_type_knuckle",
        "weapon_type_spear",
        "weapon_type_arrow",
        "weapon_type_gun",
        "weapon_type_ax",
        "weapon_type_wand",
        "weapon_type_monster_atk",
        "weapon_type_monster_int",
        # Equipment types (11..17)
        "equipment_type_armor",
        "equipment_type_belt",
        "equipment_type_shoes",
        "equipment_type_orb",
        "equipment_type_glass",
        "equipment_type_muscle",
        "equipment_type_treasure",
        # Command categories (1..3)
        "command_category_weapon",
        "command_category_magic",
        "command_category_character",
        # Command icon types (1..9)
        "command_icon_type_sword",
        "command_icon_type_knuckle",
        "command_icon_type_spear",
        "command_icon_type_arrow",
        "command_icon_type_gun",
        "command_icon_type_ax",
        "command_icon_type_wand",
        "command_icon_type_monster",
        "command_icon_type_character",
        # Element attributes (0..4)
        "attr_none",
        "attr_fire",
        "attr_water",
        "attr_wind",
        "attr_star",
        # Command ranks (1..18)
        "command_rank_g",
        "command_rank_g_plus",
        "command_rank_f",
        "command_rank_f_plus",
        "command_rank_e",
        "command_rank_e_plus",
        "command_rank_d",
        "command_rank_d_plus",
        "command_rank_c",
        "command_rank_c_plus",
        "command_rank_b",
        "command_rank_b_plus",
        "command_rank_a",
        "command_rank_a_plus",
        "command_rank_s",
        "command_rank_s_plus",
        "command_rank_ss",
        "command_rank_ss_plus",
        # Battle types (DB-verified subset)
        "battle_type_normal",
        "battle_type_tower",
        # Boost types (1..12)
        "boost_type_exp",
        "boost_type_hl",
        "boost_type_drop",
        "boost_type_event_point",
        "boost_type_act",
        "boost_type_free_release",
        "boost_type_retrofit",
        "boost_type_drop_num",
        "boost_type_arena_coin",
        "boost_type_village_passport",
        "boost_type_mile",
        "boost_type_custom_battle",
        # Stage ranks (1..6)
        "stage_rank_normal",
        "stage_rank_hard",
        "stage_rank_very_hard",
        "stage_rank_shura_normal",
        "stage_rank_shura_hard",
        "stage_rank_shura_very_hard",
        # Episode types (0..9)
        "episode_type_empty",
        "episode_type_main",
        "episode_type_digest",
        "episode_type_gate",
        "episode_type_event",
        "episode_type_event_archive",
        "episode_type_another_event",
        "episode_type_abyss_gate",
        "episode_type_custom_battle",
        "episode_type_metal_battle",
        # Enemy types (DB-verified subset)
        "enemy_type_normal",
        "enemy_type_boss",
        # Area special types (0..3)
        "area_special_type_none",
        "area_special_type_purinny",
        "area_special_type_chara_gate",
        "area_special_type_story",
        # Campaign types (1..4)
        "campaign_type_login_bonus",
        "campaign_type_mission",
        "campaign_type_add_effects",
        "campaign_type_update_effect",
        # Item types (63 DB-verified from m_item)
        "item_type_point",
        "item_type_stone",
        "item_type_act",
        "item_type_bribe",
        "item_type_character_max",
        "item_type_weapon_max",
        "item_type_equipment_max",
        "item_type_innocent_store_max",
        "item_type_garapon",
        "item_type_gate_open",
        "item_type_weapon_mastery_powerup",
        "item_type_retrofit_material",
        "item_type_command_powerup",
        "item_type_rebirth_material",
        "item_type_gacha_ticket",
        "item_type_event_point",
        "item_type_character_shard",
        "item_type_mana_potion",
        "item_type_skip_ticket",
        "item_type_act_point",
        "item_type_reminiscence_sphere",
        "item_type_character_material",
        "item_type_soul",
        "item_type_makult",
        "item_type_mavas",
        "item_type_ritual_material",
        "item_type_equipment_rarity_up",
        "item_type_equipment_pop_up",
        "item_type_event_ticket",
        "item_type_innocent_trainer",
        "item_type_grazing_area",
        "item_type_grazing_personal",
        "item_type_innocent_combine",
        "item_type_breeding_obey",
        "item_type_prinny",
        "item_type_equipment_add_effects",
        "item_type_equipment_update_effect",
        "item_type_another_event_point",
        "item_type_awaken",
        "item_type_memory_piece",
        "item_type_magic_element",
        "item_type_another_event_ticket",
        "item_type_super_awaken",
        "item_type_arena_coin",
        "item_type_arena_recovery",
        "item_type_abyss_gate",
        "item_type_character_growth_all",
        "item_type_super_mana_potion",
        "item_type_ampoule",
        "item_type_select_ticket",
        "item_type_step_up_medal",
        "item_type_renew_story_event_key",
        "item_type_custom_parts",
        "item_type_equipment_relief_effect",
        "item_type_vote_ticket",
        "item_type_equipment_reinforce_hp",
        "item_type_equipment_reinforce_def",
        "item_type_equipment_reinforce_res",
        "item_type_transplant",
        "item_type_mile",
        "item_type_magic_stone",
        "item_type_super_rebirth",
        "item_type_metal_battle_point",
        # Retrofit types (1..14)
        "retrofit_type_acquire_command",
        "retrofit_type_acquire_sub_mability",
        "retrofit_type_acquire_power_up",
        "retrofit_type_acquire_character_commands_sp",
        "retrofit_type_acquire_hp",
        "retrofit_type_acquire_atk",
        "retrofit_type_acquire_def",
        "retrofit_type_acquire_int",
        "retrofit_type_acquire_res",
        "retrofit_type_acquire_fire",
        "retrofit_type_acquire_water",
        "retrofit_type_acquire_wind",
        "retrofit_type_acquire_star",
        "retrofit_type_acquire_durability_up",
    }
)

_CACHED_DEFAULTS: dict[str, Any] | None = None


def _get_cached_defaults() -> dict[str, Any]:
    global _CACHED_DEFAULTS
    if _CACHED_DEFAULTS is None:
        raw = json.loads(DEFAULT_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Expected JSON object in {DEFAULT_PATH}")
        _CACHED_DEFAULTS = raw
    return _CACHED_DEFAULTS


def load_sync_constants(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return a fresh copy of the 1,084-key SyncDefineData defaults.

    If ``overrides`` is provided, its entries are overlaid onto the returned copy
    without mutating the cached defaults.
    """
    result = copy.deepcopy(_get_cached_defaults())
    if overrides:
        result.update(overrides)
    return result


__all__ = ["DEFAULT_PATH", "VERIFIED_KEYS", "load_sync_constants"]
