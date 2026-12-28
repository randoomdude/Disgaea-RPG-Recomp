PRAGMA journal_mode = WAL; PRAGMA foreign_keys = OFF; PRAGMA user_version = 1;

-- C# source: PlayerProfileData   | Single row (id=1). Player name/comment/home background. `inherit_code` = offline transfer code (unused).
CREATE TABLE t_player_profile (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL DEFAULT '',
  inherit_code TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  status INTEGER NOT NULL DEFAULT 0,
  home_bg_image_id INTEGER NOT NULL DEFAULT 0,
  home_bg_music_id INTEGER NOT NULL DEFAULT 0,
  install_date TEXT NOT NULL DEFAULT '',
  comment TEXT NOT NULL DEFAULT '',
  is_main_device INTEGER NOT NULL DEFAULT 0,
  beginner_boost_end_at TEXT NOT NULL DEFAULT ''
);

-- C# source: PlayerStatusData   | Single row. **Rank** = `rank/exp/exp_total` (curve in `m_playerrank`), **AP (stamina)** = `act/act_max/act_at`, roster/storage caps = `character_max/w
CREATE TABLE t_player_status (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  rank INTEGER NOT NULL DEFAULT 0,
  exp INTEGER NOT NULL DEFAULT 0,
  exp_total INTEGER NOT NULL DEFAULT 0,
  shop_rank INTEGER NOT NULL DEFAULT 0,
  survey_rank INTEGER NOT NULL DEFAULT 0,
  survey_exp INTEGER NOT NULL DEFAULT 0,
  survey_exp_total INTEGER NOT NULL DEFAULT 0,
  act INTEGER NOT NULL DEFAULT 0,
  act_max INTEGER NOT NULL DEFAULT 0,
  act_at TEXT NOT NULL DEFAULT '',
  character_max INTEGER NOT NULL DEFAULT 0,
  weapon_max INTEGER NOT NULL DEFAULT 0,
  equipment_max INTEGER NOT NULL DEFAULT 0,
  innocent_store_max INTEGER NOT NULL DEFAULT 0,
  deck_no INTEGER NOT NULL DEFAULT 0,
  m_award_id INTEGER NOT NULL DEFAULT 0,
  award_m_character_id INTEGER NOT NULL DEFAULT 0,
  t_award_id INTEGER NOT NULL DEFAULT 0,
  favorite_char_id INTEGER NOT NULL DEFAULT 0,
  favorite_m_char_id INTEGER NOT NULL DEFAULT 0,
  help_t_character_id INTEGER NOT NULL DEFAULT 0,
  help_m_character_id INTEGER NOT NULL DEFAULT 0,
  agenda_point INTEGER NOT NULL DEFAULT 0,
  mission_sheet_no INTEGER NOT NULL DEFAULT 0,
  training_mission_finished_at TEXT NOT NULL DEFAULT '',
  item_world_mission_finished_at TEXT NOT NULL DEFAULT '',
  toranomaki_mission_finished_at TEXT NOT NULL DEFAULT '',
  agenda_confirm_at TEXT NOT NULL DEFAULT '',
  last_free_gacha_at TEXT NOT NULL DEFAULT '',
  verify_age INTEGER NOT NULL DEFAULT 0,
  verify_age_date TEXT NOT NULL DEFAULT '',
  auto_rebirth INTEGER NOT NULL DEFAULT 0,
  kingdom_rank INTEGER NOT NULL DEFAULT 0,
  kingdom_innocent_exp INTEGER NOT NULL DEFAULT 0,
  kingdom_equipment_exp INTEGER NOT NULL DEFAULT 0,
  kingdom_desire_innocent_exp INTEGER NOT NULL DEFAULT 0,
  kingdom_desire_equipment_exp INTEGER NOT NULL DEFAULT 0
);

-- C# source: PlayerStoneSumData   | **Stones (premium currency)**: `stone_type` 0 = Free, 1 = Paid (enum `StoneSumRewardData+StoneType`). Two rows. `num_used` is the lifetime spent count
CREATE TABLE t_player_stone_sum (
  id INTEGER PRIMARY KEY,
  stone_type INTEGER NOT NULL DEFAULT 0,
  num INTEGER NOT NULL DEFAULT 0,
  num_used INTEGER NOT NULL DEFAULT 0,
  UNIQUE (stone_type)
);

-- C# source: PlayerItemData   | All consumables **including HL** (`m_item.id=101`, item_type 1) and gacha tickets (e.g. `m_item.id=1901` プレミアム召喚チケット). `num_total` = lifetime acquired
CREATE TABLE t_player_item (
  id INTEGER PRIMARY KEY,
  m_item_id INTEGER NOT NULL DEFAULT 0,
  num INTEGER NOT NULL DEFAULT 0,
  num_total INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE (m_item_id)
);

-- C# source: PlayerRecordData   | Lifetime statistics (single row).
CREATE TABLE t_player_record (
  t_player_id INTEGER PRIMARY KEY,
  play_day_num INTEGER NOT NULL DEFAULT 0,
  comeback_end_at TEXT NOT NULL DEFAULT '',
  character_lv_max INTEGER NOT NULL DEFAULT 0,
  damage_max INTEGER NOT NULL DEFAULT 0,
  damage_taken_total INTEGER NOT NULL DEFAULT 0,
  killed_character_total INTEGER NOT NULL DEFAULT 0,
  defeat_total INTEGER NOT NULL DEFAULT 0,
  kill_enemy_total INTEGER NOT NULL DEFAULT 0,
  rebirth_total INTEGER NOT NULL DEFAULT 0,
  awakening_total INTEGER NOT NULL DEFAULT 0,
  prinny_explosion_total INTEGER NOT NULL DEFAULT 0,
  tower_attack_total INTEGER NOT NULL DEFAULT 0,
  rank_damage_max INTEGER NOT NULL DEFAULT 0,
  rank_damage_taken_total INTEGER NOT NULL DEFAULT 0,
  rank_killed_character_total INTEGER NOT NULL DEFAULT 0,
  rank_defeat_total INTEGER NOT NULL DEFAULT 0,
  rank_kill_enemy_total INTEGER NOT NULL DEFAULT 0,
  rank_rebirth_total INTEGER NOT NULL DEFAULT 0,
  rank_awakening_total INTEGER NOT NULL DEFAULT 0,
  rank_prinny_explosion_total INTEGER NOT NULL DEFAULT 0,
  rank_tower_attack_total INTEGER NOT NULL DEFAULT 0,
  current_m_tower_no INTEGER NOT NULL DEFAULT 0,
  last_healed_at TEXT NOT NULL DEFAULT ''
);

-- C# source: PlayerSettingData   | Single row.
CREATE TABLE t_player_setting (
  id INTEGER PRIMARY KEY,
  push_act_flg INTEGER NOT NULL DEFAULT 0,
  push_doping_flg INTEGER NOT NULL DEFAULT 0,
  push_survey_flg INTEGER NOT NULL DEFAULT 0,
  push_admin_flg INTEGER NOT NULL DEFAULT 0,
  push_equipment_effect_campaign_flg INTEGER NOT NULL DEFAULT 0,
  push_drinkbar_liqueur_max_flg INTEGER NOT NULL DEFAULT 0,
  push_item_world_survey_end_flg INTEGER NOT NULL DEFAULT 0,
  friend_auto_accept_flg INTEGER NOT NULL DEFAULT 0,
  result_helper_check_flg INTEGER NOT NULL DEFAULT 0,
  inherit_code TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT ''
);

-- C# source: PlayerProgressManagementData   | Single row.
CREATE TABLE t_progress_management (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  equipment_effect_num INTEGER NOT NULL DEFAULT 0,
  total_equipment_effect_num INTEGER NOT NULL DEFAULT 0
);

-- C# source: CharacterUserData   | **Owned character roster.** One row per owned copy (duplicates allowed). `weapons/equipments/innocents/t_character_commands/...` lists on the C# objec
CREATE TABLE t_character (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_character_id INTEGER NOT NULL DEFAULT 0,
  rarity INTEGER NOT NULL DEFAULT 0,
  m_character_name_id INTEGER NOT NULL DEFAULT 0,
  nickname TEXT NOT NULL DEFAULT '',
  m_leader_skill_id INTEGER NOT NULL DEFAULT 0,
  m_leader_skill_lv INTEGER NOT NULL DEFAULT 0,
  m_leader_skill_id_sub_1 INTEGER NOT NULL DEFAULT 0,
  unlock_m_leader_skill_sub_1 INTEGER NOT NULL DEFAULT 0,
  m_leader_skill_id_sub_2 INTEGER NOT NULL DEFAULT 0,
  unlock_m_leader_skill_sub_2 INTEGER NOT NULL DEFAULT 0,
  m_leader_skill_id_sub_3 INTEGER NOT NULL DEFAULT 0,
  unlock_m_leader_skill_sub_3 INTEGER NOT NULL DEFAULT 0,
  lv INTEGER NOT NULL DEFAULT 0,
  exp INTEGER NOT NULL DEFAULT 0,
  exp_total INTEGER NOT NULL DEFAULT 0,
  rebirth_num INTEGER NOT NULL DEFAULT 0,
  m_character_retrofit_ids TEXT NOT NULL DEFAULT '[]',
  hp INTEGER NOT NULL DEFAULT 0,
  atk INTEGER NOT NULL DEFAULT 0,
  def INTEGER NOT NULL DEFAULT 0,
  inte INTEGER NOT NULL DEFAULT 0,
  res INTEGER NOT NULL DEFAULT 0,
  spd INTEGER NOT NULL DEFAULT 0,
  mana INTEGER NOT NULL DEFAULT 0,
  mana_used INTEGER NOT NULL DEFAULT 0,
  mana_reset_count INTEGER NOT NULL DEFAULT 0,
  m_command_id_1 INTEGER NOT NULL DEFAULT 0,
  m_command_id_2 INTEGER NOT NULL DEFAULT 0,
  m_command_id_3 INTEGER NOT NULL DEFAULT 0,
  m_command_id_4 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_1 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_1 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_2 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_2 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_3 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_3 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_4 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_4 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_5 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_5 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_6 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_6 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_7 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_7 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_8 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_8 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_rank_9 INTEGER NOT NULL DEFAULT 0,
  weapon_mastery_exp_9 INTEGER NOT NULL DEFAULT 0,
  mana_rank_hp INTEGER NOT NULL DEFAULT 0,
  mana_rank_atk INTEGER NOT NULL DEFAULT 0,
  mana_rank_def INTEGER NOT NULL DEFAULT 0,
  mana_rank_inte INTEGER NOT NULL DEFAULT 0,
  mana_rank_res INTEGER NOT NULL DEFAULT 0,
  mana_rank_spd INTEGER NOT NULL DEFAULT 0,
  lock_flg INTEGER NOT NULL DEFAULT 0,
  del_flg INTEGER NOT NULL DEFAULT 0,
  super_rebirth_num INTEGER NOT NULL DEFAULT 0,
  karma INTEGER NOT NULL DEFAULT 0,
  karma_used INTEGER NOT NULL DEFAULT 0,
  status_up_hp INTEGER NOT NULL DEFAULT 0,
  status_up_atk INTEGER NOT NULL DEFAULT 0,
  status_up_def INTEGER NOT NULL DEFAULT 0,
  status_up_inte INTEGER NOT NULL DEFAULT 0,
  status_up_res INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT '',
  visual_m_weapon_id INTEGER NOT NULL DEFAULT 0,
  color_variation INTEGER NOT NULL DEFAULT 0,
  ritual_training_status TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX ix_t_character_m_character_id ON t_character(m_character_id);
CREATE INDEX ix_t_character_t_player_id_del_flg ON t_character(t_player_id,del_flg);

-- C# source: CharacterCommandData   | Learned commands/skills per character.
CREATE TABLE t_character_command (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  t_character_id INTEGER NOT NULL DEFAULT 0,
  m_command_id INTEGER NOT NULL DEFAULT 0,
  lv INTEGER NOT NULL DEFAULT 0,
  exp INTEGER NOT NULL DEFAULT 0,
  mana_flg INTEGER NOT NULL DEFAULT 0,
  new_flg INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_t_character_command_t_character_id ON t_character_command(t_character_id);

-- C# source: PlayerCharacterCollectionData   | Picture-book (collection) entry per `m_character`; `story_status` JSON list = character story read state.
CREATE TABLE t_character_collection (
  id INTEGER PRIMARY KEY,
  m_character_id INTEGER NOT NULL DEFAULT 0,
  max_lv INTEGER NOT NULL DEFAULT 0,
  story_status TEXT NOT NULL DEFAULT '[]',
  ritual_training_status INTEGER NOT NULL DEFAULT 0,
  contest_stage INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE (m_character_id)
);

-- C# source: PlayerCharacterJunctionSkillData   | Junction (linked) skills.
CREATE TABLE t_character_junction_skill (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  t_character_id INTEGER NOT NULL DEFAULT 0,
  m_character_id INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT ''
);

-- C# source: PlayerPotentialKindData   | Potential board kinds.
CREATE TABLE t_potential_kind (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_potential_class_id INTEGER NOT NULL DEFAULT 0,
  m_potential_kind_id INTEGER NOT NULL DEFAULT 0,
  rank INTEGER NOT NULL DEFAULT 0,
  exp INTEGER NOT NULL DEFAULT 0
);

-- C# source: PlayerCharacterPotentialConditionData   | Potential unlock progress per character.
CREATE TABLE t_potential_condition (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_character_id INTEGER NOT NULL DEFAULT 0,
  m_potential_class_id INTEGER NOT NULL DEFAULT 0,
  m_potential_kind_id INTEGER NOT NULL DEFAULT 0,
  achieved_value INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT '',
  exp INTEGER NOT NULL DEFAULT 0
);

-- C# source: PlayerAmpouleData   | Ampoule inventory.
CREATE TABLE t_ampoule (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_character_id INTEGER NOT NULL DEFAULT 0,
  num INTEGER NOT NULL DEFAULT 0,
  num_total INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT ''
);

-- C# source: DeckData   | **Parties / decks.** C# `t_character_ids` is the nested struct `DeckData+DeckCharacterData{pos1..pos5}`; stored flattened (0 = empty slot).
CREATE TABLE t_deck (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  deck_no INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL DEFAULT '',
  leader_t_character_id INTEGER NOT NULL DEFAULT 0,
  leader_m_character_id INTEGER NOT NULL DEFAULT 0,
  t_memory_ids TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  pos1 INTEGER NOT NULL DEFAULT 0,
  pos2 INTEGER NOT NULL DEFAULT 0,
  pos3 INTEGER NOT NULL DEFAULT 0,
  pos4 INTEGER NOT NULL DEFAULT 0,
  pos5 INTEGER NOT NULL DEFAULT 0,
  UNIQUE (deck_no)
);

-- C# source: DeckGroupData   | Named deck groups.
CREATE TABLE t_deck_group (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  deck_group_no INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL DEFAULT '',
  UNIQUE (deck_group_no)
);

-- C# source: PlayerEquipmentDeckData   | Equipment presets; `position1..5` are structs (weapon/equipment id sets) stored as JSON.
CREATE TABLE t_equipment_deck (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  equipment_deck_no INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL DEFAULT '',
  position1 TEXT NOT NULL DEFAULT '[]',
  position2 TEXT NOT NULL DEFAULT '[]',
  position3 TEXT NOT NULL DEFAULT '[]',
  position4 TEXT NOT NULL DEFAULT '[]',
  position5 TEXT NOT NULL DEFAULT '[]',
  UNIQUE (equipment_deck_no)
);

-- C# source: WeaponUserData   | Owned weapons (`set_chara_id` = equipped `t_character.id`, 0 = unequipped).
CREATE TABLE t_weapon (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_weapon_id INTEGER NOT NULL DEFAULT 0,
  stage INTEGER NOT NULL DEFAULT 0,
  pop INTEGER NOT NULL DEFAULT 0,
  rarity_value INTEGER NOT NULL DEFAULT 0,
  remake_count INTEGER NOT NULL DEFAULT 0,
  lv INTEGER NOT NULL DEFAULT 0,
  lv_max INTEGER NOT NULL DEFAULT 0,
  hp INTEGER NOT NULL DEFAULT 0,
  atk INTEGER NOT NULL DEFAULT 0,
  def INTEGER NOT NULL DEFAULT 0,
  inte INTEGER NOT NULL DEFAULT 0,
  res INTEGER NOT NULL DEFAULT 0,
  spd INTEGER NOT NULL DEFAULT 0,
  reinforce_hp INTEGER NOT NULL DEFAULT 0,
  reinforce_def INTEGER NOT NULL DEFAULT 0,
  reinforce_res INTEGER NOT NULL DEFAULT 0,
  set_chara_id INTEGER NOT NULL DEFAULT 0,
  set_no INTEGER NOT NULL DEFAULT 0,
  lock_flg INTEGER NOT NULL DEFAULT 0,
  all_clear_flg INTEGER NOT NULL DEFAULT 0,
  breeding_stage INTEGER NOT NULL DEFAULT 0,
  item_world_survey_end_at TEXT NOT NULL DEFAULT '[]',
  tag_indexes TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL DEFAULT '',
  innocent_auto_obey_flg INTEGER NOT NULL DEFAULT 0,
  del_flg TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX ix_t_weapon_set_chara_id ON t_weapon(set_chara_id);
CREATE INDEX ix_t_weapon_m_weapon_id ON t_weapon(m_weapon_id);

-- C# source: EquipmentUserData   | Owned equipment (armor/accessory slots).
CREATE TABLE t_equipment (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_equipment_id INTEGER NOT NULL DEFAULT 0,
  stage INTEGER NOT NULL DEFAULT 0,
  pop INTEGER NOT NULL DEFAULT 0,
  rarity_value INTEGER NOT NULL DEFAULT 0,
  remake_count INTEGER NOT NULL DEFAULT 0,
  lv INTEGER NOT NULL DEFAULT 0,
  lv_max INTEGER NOT NULL DEFAULT 0,
  hp INTEGER NOT NULL DEFAULT 0,
  atk INTEGER NOT NULL DEFAULT 0,
  def INTEGER NOT NULL DEFAULT 0,
  inte INTEGER NOT NULL DEFAULT 0,
  res INTEGER NOT NULL DEFAULT 0,
  spd INTEGER NOT NULL DEFAULT 0,
  reinforce_hp INTEGER NOT NULL DEFAULT 0,
  reinforce_def INTEGER NOT NULL DEFAULT 0,
  reinforce_res INTEGER NOT NULL DEFAULT 0,
  set_chara_id INTEGER NOT NULL DEFAULT 0,
  set_no INTEGER NOT NULL DEFAULT 0,
  lock_flg INTEGER NOT NULL DEFAULT 0,
  all_clear_flg INTEGER NOT NULL DEFAULT 0,
  breeding_stage INTEGER NOT NULL DEFAULT 0,
  item_world_survey_end_at TEXT NOT NULL DEFAULT '[]',
  tag_indexes TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL DEFAULT '',
  innocent_auto_obey_flg INTEGER NOT NULL DEFAULT 0,
  del_flg TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX ix_t_equipment_set_chara_id ON t_equipment(set_chara_id);
CREATE INDEX ix_t_equipment_m_equipment_id ON t_equipment(m_equipment_id);

-- C# source: WeaponEffectUserData   | Weapon effect/ability slots.
CREATE TABLE t_weapon_effect (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  place_no INTEGER NOT NULL DEFAULT 0,
  m_equipment_effect_type_id INTEGER NOT NULL DEFAULT 0,
  effect_value INTEGER NOT NULL DEFAULT 0,
  effect_value_sub INTEGER NOT NULL DEFAULT 0,
  m_character_ids TEXT NOT NULL DEFAULT '[]',
  lock_flg INTEGER NOT NULL DEFAULT 0,
  t_weapon_id INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_t_weapon_effect_t_weapon_id ON t_weapon_effect(t_weapon_id);

-- C# source: EquipmentEffectUserData   | Equipment effect slots.
CREATE TABLE t_equipment_effect (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  place_no INTEGER NOT NULL DEFAULT 0,
  m_equipment_effect_type_id INTEGER NOT NULL DEFAULT 0,
  effect_value INTEGER NOT NULL DEFAULT 0,
  effect_value_sub INTEGER NOT NULL DEFAULT 0,
  m_character_ids TEXT NOT NULL DEFAULT '[]',
  lock_flg INTEGER NOT NULL DEFAULT 0,
  t_equipment_id INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_t_equipment_effect_t_equipment_id ON t_equipment_effect(t_equipment_id);

-- C# source: UserInnocentData   | Innocents; `place`/`place_id` = container (inventory / weapon / equipment id).
CREATE TABLE t_innocent (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  place INTEGER NOT NULL DEFAULT 0,
  place_id INTEGER NOT NULL DEFAULT 0,
  place_no INTEGER NOT NULL DEFAULT 0,
  innocent_type INTEGER NOT NULL DEFAULT 0,
  m_character_id INTEGER NOT NULL DEFAULT 0,
  effect_rank INTEGER NOT NULL DEFAULT 0,
  effect_values TEXT NOT NULL DEFAULT '[]',
  m_innocent_id INTEGER NOT NULL DEFAULT 0,
  appear_stage INTEGER NOT NULL DEFAULT 0,
  fav_rate_default INTEGER NOT NULL DEFAULT 0,
  status INTEGER NOT NULL DEFAULT 0,
  lock_flg INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_t_innocent_place_place_id ON t_innocent(place,place_id);

-- C# source: PlayerWeaponCollectionData   | Weapon picture book.
CREATE TABLE t_weapon_collection (
  id INTEGER PRIMARY KEY,
  max_stage INTEGER NOT NULL DEFAULT 0,
  got_flg_common INTEGER NOT NULL DEFAULT 0,
  got_flg_rare INTEGER NOT NULL DEFAULT 0,
  got_flg_legend INTEGER NOT NULL DEFAULT 0,
  all_clear_flg INTEGER NOT NULL DEFAULT 0,
  m_weapon_id INTEGER NOT NULL DEFAULT 0,
  UNIQUE (m_weapon_id)
);

-- C# source: PlayerEquipmentCollectionData   | Equipment picture book.
CREATE TABLE t_equipment_collection (
  id INTEGER PRIMARY KEY,
  max_stage INTEGER NOT NULL DEFAULT 0,
  got_flg_common INTEGER NOT NULL DEFAULT 0,
  got_flg_rare INTEGER NOT NULL DEFAULT 0,
  got_flg_legend INTEGER NOT NULL DEFAULT 0,
  all_clear_flg INTEGER NOT NULL DEFAULT 0,
  m_equipment_id INTEGER NOT NULL DEFAULT 0,
  UNIQUE (m_equipment_id)
);

-- C# source: WeaponOrEquipmentTagNameUserData   | User tag names for weapons/equipment (`index` is a SQL keyword — quote it).
CREATE TABLE t_tag_name (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  "index" INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL DEFAULT ''
);

-- C# source: PlayerInnocentKingdomEntryData   | Innocent kingdom entries.
CREATE TABLE t_kingdom_innocent_entry (
  m_character_id INTEGER PRIMARY KEY,
  total_exp INTEGER NOT NULL DEFAULT 0,
  entry_num INTEGER NOT NULL DEFAULT 0
);

-- C# source: PlayerWeaponEquipmentKingdomEntryData   | Weapon/equipment kingdom entries.
CREATE TABLE t_kingdom_weapon_equipment_entry (
  entry_kind INTEGER NOT NULL DEFAULT 0,
  entry_weapon_equipment_type INTEGER NOT NULL DEFAULT 0,
  total_exp INTEGER NOT NULL DEFAULT 0,
  entry_num INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (entry_kind, entry_weapon_equipment_type)
);

-- C# source: GachaSumData   | **Per-gacha counters**: `total_draw_count` (lifetime on this gacha), `series_draw_count` (shared within `m_gachaseries`), `count_bonus_draw_count` (co
CREATE TABLE t_gacha_sum (
  m_gacha_id INTEGER PRIMARY KEY,
  sum INTEGER NOT NULL DEFAULT 0,
  count_bonus_draw_count INTEGER NOT NULL DEFAULT 0,
  last_draw_at TEXT NOT NULL DEFAULT '',
  series_draw_count INTEGER NOT NULL DEFAULT 0,
  total_draw_count INTEGER NOT NULL DEFAULT 0,
  m_gacha_selection_character_ids TEXT NOT NULL DEFAULT '[]'
);

-- C# source: PlayerGachaKeepData   | “Keep” gacha state (`gacha_keep/*`).
CREATE TABLE t_gacha_keep (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  selected_m_gacha_group_item_ids TEXT NOT NULL DEFAULT '[]',
  selected_count INTEGER NOT NULL DEFAULT 0
);

-- C# source: PlayerGachaBingoData   | Gacha bingo sheets.
CREATE TABLE t_gacha_bingo (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_gacha_bingo_id INTEGER NOT NULL DEFAULT 0,
  total_gacha_count INTEGER NOT NULL DEFAULT 0,
  bingo_drawable_count INTEGER NOT NULL DEFAULT 0,
  fixed_flg INTEGER NOT NULL DEFAULT 0,
  finished_flg INTEGER NOT NULL DEFAULT 0,
  display_numbers TEXT NOT NULL DEFAULT '[]',
  lotteried_numbers TEXT NOT NULL DEFAULT '[]',
  UNIQUE (m_gacha_bingo_id)
);

-- C# source: PlayerStepUpShopData   | Step-up shop progress.
CREATE TABLE t_step_up_shop (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_select_shop_id INTEGER NOT NULL DEFAULT 0,
  selected_step INTEGER NOT NULL DEFAULT 0,
  choice_list TEXT NOT NULL DEFAULT '[]'
);

-- C# source: ClearStageData   | **Stage clear progress** (per stage & difficulty rank).
CREATE TABLE t_clear_stage (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  rank INTEGER NOT NULL DEFAULT 0,
  m_stage_id INTEGER NOT NULL DEFAULT 0,
  clear_num INTEGER NOT NULL DEFAULT 0,
  clear_flg INTEGER NOT NULL DEFAULT 0,
  lose_num INTEGER NOT NULL DEFAULT 0,
  del_flg INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE (m_stage_id, rank)
);

-- C# source: PlayerStageCurrentData   | Last/selected stage cursor per episode type.
CREATE TABLE t_stage_current (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  episode_type INTEGER NOT NULL DEFAULT 0,
  current_id INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE (episode_type)
);

-- C# source: PlayerStageMissionData   | Per-stage mission stars.
CREATE TABLE t_stage_mission (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_stage_id INTEGER NOT NULL DEFAULT 0,
  rank INTEGER NOT NULL DEFAULT 0,
  clear_flg_1 INTEGER NOT NULL DEFAULT 0,
  clear_flg_2 INTEGER NOT NULL DEFAULT 0,
  clear_flg_3 INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE (m_stage_id, rank)
);

-- C# source: ClearAreasData   | Cleared area id sets per difficulty rank (JSON).
CREATE TABLE t_clear_areas (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  rank INTEGER NOT NULL DEFAULT 0,
  m_area_ids TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE (rank)
);

-- C# source: ClearEpisodesData   | Cleared episode id sets per difficulty rank (JSON).
CREATE TABLE t_clear_episodes (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  rank INTEGER NOT NULL DEFAULT 0,
  m_episode_ids TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE (rank)
);

-- C# source: PlayerSkipPartyData   | Auto-skip party memory per stage.
CREATE TABLE t_skip_party (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_stage_id INTEGER NOT NULL DEFAULT 0,
  m_character_id1 INTEGER NOT NULL DEFAULT 0,
  m_character_id2 INTEGER NOT NULL DEFAULT 0,
  m_character_id3 INTEGER NOT NULL DEFAULT 0,
  m_character_id4 INTEGER NOT NULL DEFAULT 0,
  m_character_id5 INTEGER NOT NULL DEFAULT 0,
  UNIQUE (m_stage_id)
);

-- C# source: PlayerTowerData   | Tower progress (single row).
CREATE TABLE t_tower (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  current_m_tower_no INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT ''
);

-- C# source: PlayerGateData   | Gates (limited stages).
CREATE TABLE t_gate (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_area_id INTEGER NOT NULL DEFAULT 0,
  use_item_num INTEGER NOT NULL DEFAULT 0,
  use_item_at TEXT NOT NULL DEFAULT '',
  open_at TEXT NOT NULL DEFAULT '',
  close_at TEXT NOT NULL DEFAULT '',
  gate_stage_data TEXT NOT NULL DEFAULT '[]'
);

-- C# source: PlayerAbyssGateData   | Abyss gates.
CREATE TABLE t_abyss_gate (
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_area_id INTEGER NOT NULL DEFAULT 0,
  m_stage_id INTEGER NOT NULL DEFAULT 0,
  challenge_max INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (m_area_id, m_stage_id)
);

-- C# source: PlayerMemoryData   | **Memory (story) progress**; `read_m_story_ids` JSON list.
CREATE TABLE t_memory (
  id INTEGER PRIMARY KEY,
  m_memory_id INTEGER NOT NULL DEFAULT 0,
  piece_num INTEGER NOT NULL DEFAULT 0,
  read_m_story_ids TEXT NOT NULL DEFAULT '[]',
  UNIQUE (m_memory_id)
);

-- C# source: PlayerSubTutorialData   | Tutorial/“first-time” flags.
CREATE TABLE t_sub_tutorial (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_sub_tutorial_id INTEGER NOT NULL DEFAULT 0,
  status INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT '',
  UNIQUE (m_sub_tutorial_id)
);

-- C# source: PlayerEventData   | Event progress incl. story-read flags. Nested `gacha_data`, serial-battle decks/rewards omitted from Phase 1/2.
CREATE TABLE t_event (
  id INTEGER PRIMARY KEY,
  m_event_id INTEGER NOT NULL DEFAULT 0,
  point INTEGER NOT NULL DEFAULT 0,
  total_point INTEGER NOT NULL DEFAULT 0,
  point2 INTEGER NOT NULL DEFAULT 0,
  total_point2 INTEGER NOT NULL DEFAULT 0,
  is_prologue_read INTEGER NOT NULL DEFAULT 0,
  is_tutorial_read INTEGER NOT NULL DEFAULT 0,
  is_opening_read INTEGER NOT NULL DEFAULT 0,
  is_ending_read INTEGER NOT NULL DEFAULT 0,
  current_item_reward_step INTEGER NOT NULL DEFAULT 0,
  is_item_reward_receivable INTEGER NOT NULL DEFAULT 0,
  challenge_num INTEGER NOT NULL DEFAULT 0,
  raid_present_num INTEGER NOT NULL DEFAULT 0,
  reward_received INTEGER NOT NULL DEFAULT 0,
  received_raid_help_count INTEGER NOT NULL DEFAULT 0,
  exchanged_surplus_point INTEGER NOT NULL DEFAULT 0,
  defense_point INTEGER NOT NULL DEFAULT 0,
  UNIQUE (m_event_id)
);

-- C# source: GiftData   | **Present box**; `present_type` follows `ItemTypeEnum` (1 ITEM, 2 CHARACTER, 3 WEAPON, 4 EQUIPMENT, 5 LEADER_SKILL); `status` 0 = unreceived, 1 = rece
CREATE TABLE t_present (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  message TEXT NOT NULL DEFAULT '',
  present_type INTEGER NOT NULL DEFAULT 0,
  present_id INTEGER NOT NULL DEFAULT 0,
  present_rarity INTEGER NOT NULL DEFAULT 0,
  present_num INTEGER NOT NULL DEFAULT 0,
  option_value INTEGER NOT NULL DEFAULT 0,
  option_value_2 INTEGER NOT NULL DEFAULT 0,
  status INTEGER NOT NULL DEFAULT 0,
  delete_at TEXT NOT NULL DEFAULT '',
  received_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_t_present_status ON t_present(status);

-- C# source: PlayerMissionData   | **Missions/trophies** keyed by `m_trophy.id` (`status` bool = reward received/cleared **[I]**, `now_num` = progress).
CREATE TABLE t_mission (
  id INTEGER PRIMARY KEY,
  status INTEGER NOT NULL DEFAULT 0,
  now_num INTEGER NOT NULL DEFAULT 0
);

-- C# source: PlayerCharacterMissionData   | Character missions.
CREATE TABLE t_character_mission (
  m_character_id INTEGER PRIMARY KEY,
  status INTEGER NOT NULL DEFAULT 0,
  received_m_character_mission_ids TEXT NOT NULL DEFAULT '[]',
  progress TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL DEFAULT ''
);

-- C# source: PlayerLoginBonusData   | Login bonus progress.
CREATE TABLE t_login_bonus (
  id INTEGER PRIMARY KEY,
  m_login_bonus_group_id INTEGER NOT NULL DEFAULT 0,
  lap INTEGER NOT NULL DEFAULT 0,
  day INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT '',
  UNIQUE (m_login_bonus_group_id)
);

-- C# source: PlayerHomeCustomizeData   | Unlocked home customizations.
CREATE TABLE t_home_customize (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_home_customize_id INTEGER NOT NULL DEFAULT 0,
  new_flg INTEGER NOT NULL DEFAULT 0
);

-- C# source: PlayerAwardData   | Titles/awards.
CREATE TABLE t_award (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_award_id INTEGER NOT NULL DEFAULT 0,
  m_character_id INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT ''
);

-- C# source: PlayerBoostData   | Active boosts (campaign multipliers).
CREATE TABLE t_boost (
  id INTEGER PRIMARY KEY,
  t_player_id INTEGER NOT NULL DEFAULT 0,
  m_boost_id INTEGER NOT NULL DEFAULT 0,
  m_boost_type INTEGER NOT NULL DEFAULT 0,
  boost_title TEXT NOT NULL DEFAULT '',
  boost_description TEXT NOT NULL DEFAULT '',
  effect_value INTEGER NOT NULL DEFAULT 0,
  close_at TEXT NOT NULL DEFAULT ''
);


-- ===== server-owned bookkeeping (no C# counterpart) =====
CREATE TABLE save_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- schema_version, created_at, master_db_sha256, server_config_json, player_public_id
CREATE TABLE id_sequence (name TEXT PRIMARY KEY, next_id INTEGER NOT NULL);
-- one row per t_* table that needs server-assigned ids (t_character, t_weapon, t_equipment, t_innocent, t_present, ...)
CREATE TABLE table_cursor (table_name TEXT PRIMARY KEY, updated_at TEXT NOT NULL, row_count INTEGER NOT NULL DEFAULT 0);
-- supports player/<table> { updated_at } diff pulls; bump in the same transaction as every write.
CREATE TABLE gacha_history (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id TEXT NOT NULL,            -- uuid per gacha/do call
  drawn_at TEXT NOT NULL,
  m_gacha_id INTEGER NOT NULL,
  slot_index INTEGER NOT NULL,       -- 0-based within the batch
  source TEXT NOT NULL,              -- lot | fixed | selection | count_bonus | specific_bonus | pity | tutorial
  m_gacha_lot_id INTEGER, m_gacha_group_id INTEGER, m_gacha_group_item_id INTEGER,
  item_type INTEGER NOT NULL DEFAULT 2, item_id INTEGER NOT NULL, rarity INTEGER NOT NULL,
  t_character_id INTEGER,            -- created t_character.id
  price_paid_free INTEGER NOT NULL DEFAULT 0, price_paid_paid INTEGER NOT NULL DEFAULT 0, ticket_item_id INTEGER,
  total_draw_count_after INTEGER NOT NULL, series_draw_count_after INTEGER NOT NULL
);
CREATE INDEX ix_gacha_history_gacha ON gacha_history(m_gacha_id, seq);
CREATE TABLE gacha_pity (scope TEXT NOT NULL, scope_id INTEGER NOT NULL, since_r4 INTEGER NOT NULL DEFAULT 0, since_r3plus INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL, PRIMARY KEY(scope, scope_id));
-- scope: gacha | series | global. Only used when server_config.gacha.pity.mode != "authentic".
CREATE TABLE battle_session (
  id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'started', -- started|ended|abandoned
  m_stage_id INTEGER NOT NULL, rank INTEGER NOT NULL DEFAULT 1, battle_type INTEGER NOT NULL DEFAULT 0,
  t_deck_no INTEGER, t_character_ids TEXT NOT NULL DEFAULT '[]', act_spent INTEGER NOT NULL DEFAULT 0,
  request_json TEXT NOT NULL, response_json TEXT, ended_at TEXT
);
CREATE TABLE request_log (seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, method TEXT NOT NULL, id TEXT, params_json TEXT, ok INTEGER NOT NULL, error_code INTEGER);
