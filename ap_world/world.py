"""MHRiseWorld — the apworld entrypoint.

Wires options, items, locations, regions, and rules together, plus emits
the slot_data blob the in-game Lua client needs (see CLAUDE.md decision #1
for why we ship the EmType map this way rather than via a static file)."""

from __future__ import annotations

import json
import logging
import pkgutil
from collections.abc import Mapping
from typing import Any

from worlds.AutoWorld import World

from . import items, locations, regions, rules
from . import options as mhrise_options  # rename due to a name conflict with World.options
from .data.monsters import MONSTERS, SUNBREAK_MONSTERS
from .data.monster_categories import EASY_MONSTERS, MEDIUM_MONSTERS, HARD_MONSTERS, MASTER_RANK_ONLY_EMS
from .data.quests import QUESTS, EnemyLv
from .data.weapons import WEAPONS
from .data.weapon_data import WEAPON_DATA, Rarity, WeaponType, ElementType
from .data.armor_data import ARMOR_DATA, ArmorSlot, Rarity, SexType
from .data.decoration_data import DECORATION_JEWELS
from .items import _in_questrando_pool, _in_questrando_hub_pool, _in_questrando_mr_pool, \
                    _in_questsanity_pool, _in_questsanity_hub_pool, _in_questsanity_mr_pool
from .items import STARTER_QUEST_NO, HUB_STARTER_QUEST_NO
from .options import Mode, QuestRandoPool, GenderlockedArmorSets
from .web_world import MHRiseWebWorld

# Read world_version from the manifest via pkgutil so this works whether
# the apworld is loaded from an unpacked source tree or from inside a
# .apworld zip (custom_worlds/). `os.path.join + open()` would only work
# in the unpacked case — inside a zip, `__file__` points into the
# archive and is not a real filesystem path.
_MANIFEST_BYTES = pkgutil.get_data(__package__, "archipelago.json") # type: ignore
if _MANIFEST_BYTES is None:
    raise RuntimeError("archipelago.json missing from apworld package")
WORLD_VERSION = json.loads(_MANIFEST_BYTES.decode("utf-8"))["world_version"]


class MHRiseWorld(World):
    """
    Monster Hunter Rise + Sunbreak. Hunting a large monster requires its
    license; licenses are scattered across the multiworld. Hunting a
    licensed monster sends a check, which causes the multiworld to release
    more items (including more licenses). Standard hunt-for-keys loop.
    """

    game = "Monster Hunter Rise"

    web = MHRiseWebWorld()

    options_dataclass = mhrise_options.MHRiseOptions
    options: mhrise_options.MHRiseOptions

    location_name_to_id = locations.LOCATION_NAME_TO_ID
    item_name_to_id = items.ITEM_NAME_TO_ID

    origin_region_name = regions.ORIGIN_REGION_NAME

    # Populated by regions.py. Stores the region names for the world's regions 
    # in increasing order of quest level. Currently only has origin for huntathon
    # and varies by quest pool type in questathon
    region_names:list[Any] # This will have region names in increasing order of quest level/monster difficulty

    # Populated by generate_early. The single monster whose license is
    # precollected at seed start, so the player has something huntable
    # from t=0.
    starting_monster: dict

    # Populated by generate_early. The monster whose (2/2) hunt location
    # carries the locked Victory item. Picked random for v1; future
    # versions may anchor to a story-final monster (Gaismagorm, etc.).
    goal_monster: dict

    # Populated by generate_early when include_weapons is enabled. The
    # weapon whose license is precollected so the player can hunt from
    # t=0. None when weapons are disabled.
    starting_weapon: dict | None = None

    # Populated by generate_early when include_weapons is enabled.
    # Subset of WEAPONS allowed by the weapon_pool option — drives
    # starter pick and the non-starter weapon licenses placed in the
    # itempool. Excluded weapons are absent from the pool entirely;
    # the client's slot_data still ships the full enum->name map so
    # the soft gate naturally filters hunts wielding excluded weapons
    # (player never receives those licenses, so Items.held never
    # contains them).
    weapon_pool: list[dict]

    # Populated by generate_early (HuntAThon only). The randomly-chosen
    # subset of monsters this seed actually uses — drives location
    # creation, item pool, rules, and the slot_data em_type map.
    seed_monsters: list[dict]

    # Populated by generate_early (HuntAThon only). The randomly-chosen
    # subset of monsters this seed actually uses, split by monster difficulty
    # used for determining region access requirements in rules and by client
    # Exclude start and end monsters, since we don't want to count those in rules
    easy_seed_monsters: list[dict]
    medium_seed_monsters: list[dict]
    hard_seed_monsters: list[dict]

    # Populated by generate_early (QuestRando only).
    # quest_pool: the village quests in this seed's randomizer scope
    # (filtered by items._in_questrando_pool — no training, no
    # rampage, no QL5/QL6 except goal). Source of truth for "is this
    # quest part of the seed?" downstream of generate_early.
    quest_pool: list[dict]
    # The goal quest (Comeuppance, quest_no=501). Boss NOT swapped;
    # its Clear (2/2) location is locked with Victory.
    goal_quest: dict
    # The starter quest (quest_no=202, Great Izuchi, Great Pain). Its
    # `Unlock:` item is precollected so the player can send checks
    # from t=0.
    starting_quest: dict
    # quest_no -> new boss em_type. The Lua client applies these by
    # mutating QuestData._BossEmType[0] / _TgtEmType[0] on the
    # initQuestDataDictionary post-hook (Probe 3 idiom). The goal
    # quest is NOT in this map (vanilla Magnamalo preserved).
    quest_swaps: dict[int, list[str]]

    # The contents of each equipment pack, split by type
    # Each list contains the ids of items to be created
    # Other currently only has decoration materials, when relevant
    equipment_pack_weapons: list[list[int]]
    equipment_pack_armor: list[list[int]]
    equipment_pack_other: list[list[int]]

    def generate_early(self) -> None:
        if self.options.mode.value == Mode.option_hunt_a_thon:
            self._generate_early_huntathon()
        else:
            self._generate_early_questrando()

    def _generate_early_huntathon(self) -> None:
        available = [m for m in MONSTERS if self._monster_allowed(m)]
        if not available:
            raise ValueError(
                "No monsters available. Sunbreak is disabled and the Rise "
                "monster list is empty — this should be impossible."
            )
        if len(available) < 3:
            raise ValueError(
                "Too many monsters were excluded. There are less than 3 monsters in the pool"
            )

        requested = int(self.options.monster_count.value)
        n = min(requested, len(available))
        if n < requested:
            logging.warning(
                "[MHRise] monster_count=%d clamped to %d (available pool size)",
                requested, n,
            )
        assert n >= 3, "monster_count Range should enforce min=3"

        filtered_easy_monsters, filtered_medium_monsters, filtered_hard_monsters = self._split_monsters_by_tier(available)

        # Remove any monsters excluded in Excluded Monsters from starting and goal pools
        available_names = set([m["name"] for m in available])
        starting_monster_candidates = self.options.starting_monsters.value.intersection(available_names)
        goal_monster_candidates = self.options.goal_monsters.value.intersection(available_names)

        # If player did not select a subset of monsters to start with,
        # pick starter first from the lowest difficulty pool, then goal from
        # the elder-dragons (minus starter, in case the starter happens
        # to be one). This way both are guaranteed to land in
        # seed_monsters regardless of how the random sample falls.
        if "Random" in self.options.starting_monsters.value or len(starting_monster_candidates) == 0:
            if filtered_easy_monsters:
                self.starting_monster = self.random.choice(filtered_easy_monsters)
            elif filtered_medium_monsters:
                self.starting_monster = self.random.choice(filtered_medium_monsters)
            else:
                self.starting_monster = self.random.choice(filtered_hard_monsters)
        else:
            # Convert option set into a sorted list for consistency within a seed
            starter_candidate_names = sorted(starting_monster_candidates)

            # Pick a starting monster and get the full value from MONSTERS
            starter_name = self.random.choice(starter_candidate_names)
            for m in MONSTERS:
                if m["name"] == starter_name:
                    self.starting_monster = m
                    break

        # If player did not select a subset of goal monsters, pick a random goal
        if "Random" in self.options.goal_monsters.value or len(goal_monster_candidates) == 0:
            elder_dragon_candidates = [
                m for m in available
                if "elder-dragon" in m["tags"]
                and m["name"] != self.starting_monster["name"]
            ]
            if not elder_dragon_candidates:
                raise ValueError(
                    "No elder-dragon monsters available for goal — enable "
                    "Sunbreak / Risen, or expand the monster table."
                )
            self.goal_monster = self.random.choice(elder_dragon_candidates)
        # Otherwise, pick a goal monster from the set of selected options
        else:
            # Convert option set into a sorted list for consistency within a seed
            goal_candidate_names = sorted(goal_monster_candidates)

            # Pick a goal monster and get its data from MONSTERS
            goal_name = self.random.choice(goal_candidate_names)
            for m in MONSTERS:
                if m["name"] == goal_name:
                    self.goal_monster = m
                    break

        # Fill out the seed with random other monsters until we hit n.
        # Starter and goal are always in. n>=2 guarantees this fits.
        easy_rest_pool = [
            m for m in filtered_easy_monsters
            if m["name"] != self.starting_monster["name"]
            and m["name"] != self.goal_monster["name"]
        ]
        medium_rest_pool = [
            m for m in filtered_medium_monsters
            if m["name"] != self.starting_monster["name"]
            and m["name"] != self.goal_monster["name"]
        ]
        hard_rest_pool = [
            m for m in filtered_hard_monsters
            if m["name"] != self.starting_monster["name"]
            and m["name"] != self.goal_monster["name"]
        ]

        easy_count = 0
        medium_count = 0
        hard_count = 0
        total_count = 0

        while total_count < n - 2:
            if hard_count != len(hard_rest_pool):
                hard_count += 1
                total_count += 1
                if total_count == n-2:
                    break

            if medium_count != len(medium_rest_pool):
                medium_count += 1
                total_count += 1
                if total_count == n-2:
                    break

            if easy_count != len(easy_rest_pool):
                easy_count += 1
                total_count += 1
                if total_count == n-2:
                    break

        self.easy_seed_monsters = self.random.sample(easy_rest_pool, easy_count)
        self.medium_seed_monsters = self.random.sample(medium_rest_pool, medium_count)
        self.hard_seed_monsters = self.random.sample(hard_rest_pool, hard_count)

        self.seed_monsters = [self.starting_monster, self.goal_monster] + self.easy_seed_monsters +\
                              self.medium_seed_monsters + self.hard_seed_monsters

        # Handle resolving weapons if weapons are randomized
        if bool(self.options.include_weapons.value):
            # Get the allowed weapons in the weapon pool
            allowed_weapon_names = self.options.weapon_pool.value
            if not allowed_weapon_names:
                logging.warning("[MHRise] weapon_pool was empty, defaulting to all weapons")
                allowed_weapon_names = {w["name"] for w in WEAPONS}
            self.weapon_pool = [
                w for w in WEAPONS if w["name"] in allowed_weapon_names
            ]
            assert self.weapon_pool, (
                "weapon_pool resolved to empty after filtering — "
                "OptionSet.valid_keys should have caught unknown names."
            )

            # Determine a starting weapon from selected starting weapon pool
            starting_weapon_names = set(self.options.starting_weapons.value)
            if not starting_weapon_names or "Random" in starting_weapon_names:
                self.starting_weapon = self.random.choice(self.weapon_pool)
            else:
                # Only allow weapons in weapon pool to be starter weapon
                possible_starters = [w for w in WEAPONS if w["name"] in 
                                     starting_weapon_names.intersection(allowed_weapon_names)]
                if not possible_starters:
                    self.starting_weapon = self.random.choice(self.weapon_pool)
                else: 
                    self.starting_weapon = self.random.choice(possible_starters)

            # Display selected starting weapon during generation
            logging.info(f"Starting weapon is {self.starting_weapon["name"]}")


    def _generate_early_questrando(self) -> None:
        """QuestRando mode.

        Village Quest pool: village quests passing `_in_questrando_pool` —
        QL2 + QL3 + QL4 hunting quests plus the QL5 goal (Comeuppance).
        Training quests, rampage quests, and other QL5/QL6 entries are
        excluded. Goal is Comeuppance (QL5 Magnamalo), not swapped.

        Hub Quest pool: hub quests passing `_in_questrando_hub_pool` —
        QL1 - QL7 hunting quests plus the urgent rampage The Blue Apex.
        Training quests, rampage quests that don't unlock a quest level,
        and QL7EX quests are not included. Goal is Serpent Goddess of Thunder
        (QL7 Narwa), not swapped.

        Sunbreak Quest pool: hub quests passing `_in_questrando_hub_pool` —
        QL1 - QL7 hunting quests plus the urgent rampage The Blue Apex. Also,
        quests passing `_in_questrando_mr_pool` — M1* to M6* hunting quests, excluding
        follower quests and support surveys. Goal is Proof of Courage (Gaismagorm)

        Swap pool (which monsters can replace a quest's boss): the
        per-host-quest set of monsters Capcom themselves placed as a
        boss on **the host quest's map** in some vanilla quest (any
        rank). The relevant compatibility axis is `(em_type, map_no)`,
        not just em_type: live testing showed Barroth crash on
        ShrineRuins and Zinogre crash on FrostCaverns even though
        both are ordinary Rise village bosses — Barroth had never
        been authored for ShrineRuins, Zinogre never for
        FrostCaverns. The missing data is per-map (spawn nodes,
        navmesh hookups, scripted intro camera) rather than per-rank
        stat tables. Lunagaron-on-ShrineRuins worked because some MR
        quest puts Lunagaron there.

        `IncludeSunbreak` widens the per-map pool by allowing
        Sunbreak-DLC monsters as swap targets; `IncludeRisen` is a
        no-op for the current catalog (no vanilla quest uses a Risen
        variant) but stays wired.

        Items: one `Unlock: <name>` per pool quest. Starter
        (quest_no=202, Great Izuchi, Great Pain) precollected.
        `Unlock: Comeuppance` is the run-ending progression item.
        Weapon licenses honored when `IncludeWeapons` is on (mirrors
        HuntAThon), pool drawn from `WeaponPool`.
        """
        # If sunbreak is not enabled, ensure that the quest pool doesn't use sunbreak quests
        if self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_sunbreak \
         and not bool(self.options.include_sunbreak):
            self.options.quest_rando_pool.value = QuestRandoPool.option_quest_rando_hub
            logging.warning("[MHRise] Sunbreak quest pool selected with Sunbreak content disabled. Defaulting to base game hub quests.")

        # Set quest pool, goal, and starter quests for hub
        if self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_hub:
            
            hub_with_monster = ([q for q in QUESTS if _in_questrando_hub_pool(q)]
                                if not bool(self.options.questsanity.value)
                                else [q for q in QUESTS if _in_questsanity_hub_pool(q)])
            if not hub_with_monster:
                raise ValueError(
                    "QuestRando quest pool is empty — quest catalog out of sync"
                )

            goal_quest = next(
                (q for q in hub_with_monster if q["quest_no"] == items.SGOT_QUEST_NUMBER),
                None,
            )
            if goal_quest is None:
                raise ValueError(
                    f"goal quest (quest_no={items.SGOT_QUEST_NUMBER}, Serpent Goddess of Thunder) "
                    "not found in QuestRando pool — quest catalog out of sync"
                )
            starter_quest = next(
                (q for q in hub_with_monster if q["quest_no"] == HUB_STARTER_QUEST_NO),
                None,
            )
            if starter_quest is None:
                raise ValueError(
                    f"starter quest (quest_no={HUB_STARTER_QUEST_NO}, Shady Monster) "
                    "not found in QuestRando pool — quest catalog "
                    "out of sync"
                )
            self.goal_quest = goal_quest
            self.starting_quest = starter_quest
            self.quest_pool = list(hub_with_monster)

        # quest pool, goal, and starter quests for sunbreak
        elif self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_sunbreak: 
            master_with_monster = ([q for q in QUESTS if _in_questrando_hub_pool(q) or _in_questrando_mr_pool(q)]
                                   if not bool(self.options.questsanity.value)
                                   else [q for q in QUESTS if _in_questsanity_hub_pool(q) or _in_questsanity_mr_pool(q)])
            if not master_with_monster:
                raise ValueError(
                    "QuestRando quest pool is empty — quest catalog out of sync"
                )
        
            goal_quest = next(
                (q for q in master_with_monster if q["quest_no"] == items.POC_QUEST_NUMBER),
                None,
            )
            if goal_quest is None:
                raise ValueError(
                    f"goal quest (quest_no={items.POC_QUEST_NUMBER}, Proof of Courage) "
                    "not found in QuestRando pool — quest catalog out of sync"
                )
            starter_quest = next(
                (q for q in master_with_monster if q["quest_no"] == HUB_STARTER_QUEST_NO),
                None,
            )
            if starter_quest is None:
                raise ValueError(
                    f"starter quest (quest_no={HUB_STARTER_QUEST_NO}, Shady Monster) "
                    "not found in QuestRando pool — quest catalog "
                    "out of sync"
                )
            self.goal_quest = goal_quest
            self.starting_quest = starter_quest
            self.quest_pool = list(master_with_monster)

        # Set quest pool, goal, and starter quests for village
        else:
            village_with_monster = ([q for q in QUESTS if _in_questrando_pool(q)]
                                    if not bool(self.options.questsanity.value)
                                    else [q for q in QUESTS if _in_questsanity_pool(q)])
            if not village_with_monster:
                raise ValueError(
                    "QuestRando quest pool is empty — quest catalog out of sync"
                )

            goal_quest = next(
                (q for q in village_with_monster if q["quest_no"] == items.COMEUPPANCE_QUEST_NO),
                None,
            )
            if goal_quest is None:
                raise ValueError(
                    f"goal quest (quest_no={items.COMEUPPANCE_QUEST_NO}, Comeuppance) "
                    "not found in QuestRando pool — quest catalog out of sync"
                )
            starter_quest = next(
                (q for q in village_with_monster if q["quest_no"] == STARTER_QUEST_NO),
                None,
            )
            if starter_quest is None:
                raise ValueError(
                    f"starter quest (quest_no={STARTER_QUEST_NO}, Great Izuchi, "
                    "Great Pain) not found in QuestRando pool — quest catalog "
                    "out of sync"
                )
            self.goal_quest = goal_quest
            self.starting_quest = starter_quest
            self.quest_pool = list(village_with_monster)

        # Per-map safe-swap pools: monsters Capcom placed as a boss
        # on each map in any vanilla quest. Built from the full
        # catalog (all ranks, all sources), then filtered by
        # non-randomizable / DLC / Risen tags + options.
        em_to_monster = {
            m["em_type"]: m
            for m in MONSTERS + SUNBREAK_MONSTERS
            if "non-randomizable" not in m["tags"]
        }
        include_sunbreak = bool(self.options.include_sunbreak.value)
        include_risen = bool(self.options.include_risen.value)

        def _eligible(em: int) -> bool:
            mon = em_to_monster.get(em)
            if mon is None:
                return False
            if mon["name"] in self.options.excluded_monsters.value:
                return False # Exclude any monsters manually removed from the pool
            if mon["dlc"] == "sunbreak" and not include_sunbreak:
                return False
            if "risen" in mon["tags"] and not include_risen:
                return False
            return True

        map_to_safe_ems: dict[Any, Any] = {}
        for q in QUESTS:
            if q["boss_em_type"] == 0:
                continue
            if q["monster_bucket"] != "monster":
                continue
            if not _eligible(q["boss_em_type"]):
                continue
            map_to_safe_ems.setdefault(q["map_no"], set()).add(q["boss_em_type"])
        # Convert sets to sorted lists so self.random.choice is
        # deterministic given the seed.
        map_to_safe_ems = {mp: sorted(s) for mp, s in map_to_safe_ems.items()}

        # Swap every quest in the pool, including the goal.
        # Training and rampage quests are already
        # filtered out of `quest_pool` by `_in_questrando_pool`. The
        # `randomize_quest_monsters` option short-circuits the loop
        # — quest unlocks / clear locations / rules still apply, but
        # bosses stay vanilla.
        # Every pool quest is guaranteed (by `_in_questrando_pool`) to
        # have a LARGE boss AND a LARGE clear-target, so swapping the
        # boss can't strand a small-monster clear condition (gh #19).
        self.quest_swaps = {}
        if bool(self.options.randomize_quest_monsters.value):
            for quest in self.quest_pool:
                candidates = map_to_safe_ems.get(quest["map_no"])
                if not candidates:
                    # No safe target authored for this map under
                    # current options — leave the quest vanilla
                    # rather than crash.
                    continue
                
                # Prevent Risen Teo, Risen Kush, or B.O. Bishaten from spawning outside of MR
                if quest["enemy_level"] != EnemyLv.Master:
                    for m in MASTER_RANK_ONLY_EMS:
                        if m in candidates:
                            candidates.remove(m)
                    
                if quest["two_target_quest"]:
                    # Handle the two target hunting quests in Sunbreak with same monster twice
                    # These quests have one objective for hunting 2 of a monster, so they 
                    # must be randomized to have the same monster twice
                    if quest["second_target_em_type"] == 0:
                        target_em_one = self.random.choice(candidates)
                        target_em_two = target_em_one
                    # Handle two target hunting quests with two different monsters
                    else:
                        # If there is only one possible choice in candidates, leave quest
                        # vanilla rather than potentially breaking the target system
                        if len(candidates) < 2:
                            continue
                        target_em_one = self.random.choice(candidates)
                        target_em_two = self.random.choice(candidates)
                        # I don't know what happens if we try to have two seperate hunt one of a monster
                        # objectives, so we ensure that the two monsters are different
                        while target_em_one == target_em_two:
                            target_em_two = self.random.choice(candidates)
                    self.quest_swaps[quest["quest_no"]] = [str(target_em_one), str(target_em_two)]
                else:
                    # Handle all other valid quests
                    target_em = self.random.choice(candidates)
                    self.quest_swaps[quest["quest_no"]] = [str(target_em)]

        # Weapon licenses (when enabled). Same shape as HuntAThon: a
        # random WeaponPool subset, one precollected starter, the
        # rest dropped into the itempool by create_items.
        if bool(self.options.include_weapons.value):
            # Get the allowed weapons in the weapon pool
            allowed_weapon_names = set(self.options.weapon_pool.value)
            if not allowed_weapon_names:
                logging.warning("[MHRise] weapon_pool was empty, defaulting to all weapons")
                allowed_weapon_names = {w["name"] for w in WEAPONS}
            self.weapon_pool = [
                w for w in WEAPONS if w["name"] in allowed_weapon_names
            ]
            assert self.weapon_pool, (
                "weapon_pool resolved to empty after filtering — "
                "OptionSet.valid_keys should have caught unknown names."
            )

            # Determine a starting weapon from selected starting weapon pool
            starting_weapon_names = self.options.starting_weapons.value
            if not starting_weapon_names or "Random" in starting_weapon_names:
                self.starting_weapon = self.random.choice(self.weapon_pool)
            else:
                # Only allow weapons in weapon pool to be starter weapon
                possible_starters = [w for w in WEAPONS if w["name"] in 
                                     starting_weapon_names.intersection(allowed_weapon_names)]
                if not possible_starters:
                    self.starting_weapon = self.random.choice(self.weapon_pool)
                else: 
                    self.starting_weapon = self.random.choice(possible_starters)

            # Display selected starting weapon during generation
            logging.info(f"Starting weapon is {self.starting_weapon["name"]}")

        # Generate the random equipment pack contents
        # initialize the lists of pack contents
        self.equipment_pack_weapons = []
        self.equipment_pack_armor = []
        self.equipment_pack_other = []
        
        # Restrict weapons included in pack to weapons in weapon pool if 
        # there is a weapon pool
        if bool(self.options.include_weapons.value):
            weapon_types = set([w for w in list(WeaponType) if w in self.weapon_pool])
        else:
            weapon_types = set(WeaponType)
            weapon_types.remove(WeaponType.Kinsect) # kinsects unlock for purchase, don't need to provide

        # Generate starting equipment package
        self._generate_equipment_pack_for_tier(Rarity.Ra1, weapon_types)

        # Set the available gear rarity depending on what quest pool the player selected
        if self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_village:
            rarity_pool = [Rarity.Ra2, Rarity.Ra3]
        elif self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_hub:
            rarity_pool = [Rarity.Ra2, Rarity.Ra3, Rarity.Ra4, Rarity.Ra5, Rarity.Ra6, Rarity.Ra7]
        else:
            rarity_pool = [Rarity.Ra2, Rarity.Ra3, Rarity.Ra4, Rarity.Ra5,
                            Rarity.Ra6, Rarity.Ra7, Rarity.Ra8, Rarity.Ra9, Rarity.Ra10]
            
        # NOTE: Ra7 lacks sleep and para weapons, Ra9 lacks sleep weapons
        for rare in rarity_pool:
            self._generate_equipment_pack_for_tier(rare, weapon_types)

        # Sanity check: confirm that village has 5 packs, hub has 13 packs, and sunbreak has 25 packs
        if self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_village:
            assert len(self.equipment_pack_weapons) == 5,\
                        f"Expected 5 weapon packs, actually {len(self.equipment_pack_weapons)}"
            assert len(self.equipment_pack_armor) == 5,\
                        f"Expected 5 armor packs, actually {len(self.equipment_pack_armor)}"
        elif self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_hub:
            assert len(self.equipment_pack_weapons) == 13,\
                        f"Expected 13 weapon packs, actually {len(self.equipment_pack_weapons)}"
            assert len(self.equipment_pack_armor) == 13,\
                        f"Expected 13 armor packs, actually {len(self.equipment_pack_armor)}"
        else:
            assert len(self.equipment_pack_weapons) == 25,\
                        f"Expected 25 weapon packs, actually {len(self.equipment_pack_weapons)}"
            assert len(self.equipment_pack_armor) == 25,\
                        f"Expected 25 armor packs, actually {len(self.equipment_pack_armor)}"

    def create_regions(self) -> None:
        regions.create_and_connect_regions(self)
        locations.create_all_locations(self)

    def set_rules(self) -> None:
        rules.set_all_rules(self)

    def create_items(self) -> None:
        items.create_all_items(self)

    def create_item(self, name: str) -> items.MHRiseItem:
        return items.create_item_with_correct_classification(self, name)

    def get_filler_item_name(self) -> str:
        return items.get_filler_item_name(self)

    def fill_slot_data(self) -> Mapping[str, Any]:
        """Send client-side config to the in-game Lua plugin."""
        mode_str = (
            "quest_rando"
            if self.options.mode.value == Mode.option_quest_rando
            else "hunt_a_thon"
        )
        
        slot_data: dict[str, Any] = {
            "world_version": WORLD_VERSION,
            "mode": mode_str,
            "death_link": bool(self.options.deathlink.value),
            "filler_names": {v:True for v in items.FILLER_ITEM_NAMES + items.TRAP_ITEM_NAMES}
        }
        if self.options.mode.value == Mode.option_quest_rando:
            # quest_no keys MUST be strings — REFramework's Lua VM
            # mishandles int-keyed tables (see CLAUDE.md gotcha).
            slot_data["quest_swaps"] = {
                str(qn): ",".join(em) for qn, em in self.quest_swaps.items()
            }
            # Per-swapped-quest display name of the monster the boss was
            # swapped TO, so the client tracker can show what the player
            # actually fought on cleared quests (gh #22). Resolved here
            # (Python owns the master monster table) rather than shipping
            # a raw em->name map for the client to resolve. Only quests
            # that were actually swapped appear; an em_type with no table
            # entry is skipped (defensive — shouldn't happen).
            _em_to_monster_name = {
                str(m["em_type"]): m["name"]
                for m in MONSTERS + SUNBREAK_MONSTERS
            }
            slot_data["quest_swap_names"] = {
                str(qn): ", ".join(map(lambda x: _em_to_monster_name[x], em))
                for qn, em in self.quest_swaps.items()
                if (len(em) == 1 and em[0] in _em_to_monster_name) or 
                  (len(em) == 2 and em[0] in _em_to_monster_name and em[1] in _em_to_monster_name)
            }
            # Display name (English where dumper resolved it) per
            # quest_no, so the client tracker / chat can show titles
            # without shipping the whole quests.py.
            slot_data["quest_names"] = {
                str(q["quest_no"]): items.quest_display_name(q)
                for q in self.quest_pool
            }
            # Set of quest_nos that send AP location checks
            # on clear. The client uses this to decide whether to
            # send a check (or silently drop, for hub / event clears).
            # Value is just `1` (placeholder) — only key membership matters.
            slot_data["quest_locations"] = {
                str(q["quest_no"]): 1 for q in self.quest_pool
            }
            # quest_no -> matching `Unlock: <name>` item name. The Lua
            # client consults Items.held[unlock_name] at clear time to
            # decide whether to send the AP check.
            slot_data["quest_unlocks"] = {
                str(q["quest_no"]): items.unlock_item_name(q)
                for q in self.quest_pool
            }
            # quest_no -> QuestLevel int (QL1=0, QL2=1 QL3=2 ...). The
            # tracker pairs this with the engine's per-tier urgent oracle
            # (isUnlockUrgent / isClearUrgent) to decide Available vs
            # Inaccessible (gh #23). quest_no keys string-coerced
            # (int-keyed-table gotcha).
            slot_data["quest_levels"] = {
                str(q["quest_no"]): int(q["quest_level"])
                for q in self.quest_pool
            }
            # quest_no -> Enemy Level int (village = 0, low = 1, high = 2, master = 3)
            # The tracker pairs this with the engine's per-tier urgent oracle
            # to decide availability. quest_no keys string-coerced
            slot_data["enemy_levels"] = {
                str(q["quest_no"]): int(q["enemy_level"])
                for q in self.quest_pool
            }
            # Handle quest pool specific data entries
            # quest_pool_type:
            # string indicating which quest pool we are working with
            # tier_urgents:
            # QuestLevel,EnemyLv (str) -> that tier's urgent quest_no. Lets the
            # client identify each pool quest as its tier's urgent (which
            # gates on isUnlockUrgent) vs a non-urgent (gates on
            # isClearUrgent).
            # key_to_urgent:
            # quest_no -> unlocking urgent quest_no
            # Allows the client to correctly identify sunbreak key quest availability
            # based on if their mid-urgent quest is available. 
            # Only used by sunbreak quest pool, left empty on other options
            if self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_village:
                slot_data["quest_pool_type"] = "village"
                slot_data["tier_urgents"] = {
                    f"{int(key[0])},{int(key[1])}": qn
                    for key, qn in items.FULL_TIER_URGENT_QUEST_NOS.items()
                    if key[1] == EnemyLv.Village
                }
            if self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_hub:
                slot_data["quest_pool_type"] = "hub"
                slot_data["tier_urgents"] = {
                    f"{int(key[0])},{int(key[1])}": qn
                    for key, qn in items.FULL_TIER_URGENT_QUEST_NOS.items()
                    if key[1] == EnemyLv.Low or key[1] == EnemyLv.High
                }
            if self.options.quest_rando_pool.value == QuestRandoPool.option_quest_rando_sunbreak:
                slot_data["quest_pool_type"] = "sunbreak"
                slot_data["tier_urgents"] = {
                    f"{int(key[0])},{int(key[1])}": qn
                    for key, qn in items.FULL_TIER_URGENT_QUEST_NOS.items()
                    if key[1] != EnemyLv.Village
                }

                # For master rank mid-urgents, we need a bit more information
                # We pass a mapping of master rank key quest_nos -> unlocking urgent quest_no
                # Optionals and lower rank quests can still rely on tier based unlocks
                from .rules import key_quest_to_urgent
                slot_data["key_to_urgent"] = {
                    str(q["quest_no"]): key_quest_to_urgent[q["quest_no"]]
                    for q in self.quest_pool
                    if q["quest_no"] in key_quest_to_urgent and q["enemy_level"] == EnemyLv.Master
                }

            # Dictionaries mapping the number of 'Progressive Equipment Pack' items recieved to the contents
            # of the corresponding pack. Unlike Lua arrays, these dicts use string keys and start from 0
            # The items corresponding to item pack "0" are the starting equipment items
            # Each number corresponds to a table of item ids in string form, which can be walked through with pairs
            # Currently, there are only decoration material items in equipment_pack_other
            slot_data["equipment_pack_weapons"] = {
                f"{i}": {f"{w}":True for w in self.equipment_pack_weapons[i]}
                for i in range(len(self.equipment_pack_weapons))
            }
            slot_data["equipment_pack_armor"] = {
                f"{i}": {f"{a}":True for a in self.equipment_pack_armor[i]}
                for i in range(len(self.equipment_pack_armor))
            }
            slot_data["equipment_pack_other"] = {
                f"{i}": {f"{o}":True for o in self.equipment_pack_other[i]}
                for i in range(len(self.equipment_pack_other))
            }
            
            slot_data["goal_quest"] = self.goal_quest["quest_no"]
            slot_data["starting_quest"] = self.starting_quest["quest_no"]
            slot_data["include_sunbreak"] = bool(self.options.include_sunbreak.value)
            slot_data["include_risen"] = bool(self.options.include_risen.value)
            slot_data["include_weapons"] = bool(self.options.include_weapons.value)
            slot_data["randomize_quest_monsters"] = bool(
                self.options.randomize_quest_monsters.value)
            if bool(self.options.include_weapons.value):
                slot_data["weapon_type_to_item_name"] = {
                    w["weapon_type"]: items.weapon_license_item_name(w)
                    for w in WEAPONS
                }
                slot_data["starting_weapon"] = (
                    self.starting_weapon["name"] if self.starting_weapon else None
                )

        else:
            # The critical piece is `monster_em_type_map`: a dict from
            # license item name to the in-game EmType integer the death
            # hook reads off `<EnemyType>k__BackingField`.
            em_type_map = {
                items.license_item_name(m): m["em_type"]
                for m in self.seed_monsters
            }

            # In order for the client to keep track of the huntathon regional access,
            # it needs to be able to check which licenses are in each region
            # We gather that data here and put it in the slot data
            license_to_tier = {items.license_item_name(m): self._monster_to_tier(m) for m in self.seed_monsters}

            slot_data.update({
                "monster_em_type_map": em_type_map,
                "include_sunbreak": bool(self.options.include_sunbreak.value),
                "starting_monster": self.starting_monster["name"],
                "goal_monster": self.goal_monster["name"],
                "include_weapons": bool(self.options.include_weapons.value),
                "monster_count": len(self.seed_monsters),
                "license_to_tier": license_to_tier
            })
            if bool(self.options.include_weapons.value):
                slot_data["weapon_type_to_item_name"] = {
                    w["weapon_type"]: items.weapon_license_item_name(w)
                    for w in WEAPONS
                }
                slot_data["starting_weapon"] = (
                    self.starting_weapon["name"] if self.starting_weapon else None
                )

        return slot_data

    def _monster_allowed(self, monster: dict) -> bool:
        """Whether a monster is eligible to be drawn into the seed,
        based on the per-bucket toggles. Used during generate_early to
        compute the universe of monsters the random subset is drawn
        from. Downstream code should consult `self.seed_monsters` rather
        than re-running this filter."""
        # Remove any monsters that are manually excluded
        if monster["name"] in self.options.excluded_monsters.value:
            return False
        if monster["dlc"] == "sunbreak" and not bool(self.options.include_sunbreak.value):
            return False
        if "risen" in monster["tags"] and not bool(self.options.include_risen.value):
            return False
        return True

    def _split_monsters_by_tier(self, available: list):
        filtered_easy_monsters = []
        filtered_medium_monsters = []
        filtered_hard_monsters = []

        for monster in available:
            if monster["name"] in EASY_MONSTERS:
                filtered_easy_monsters.append(monster)
            elif monster["name"] in MEDIUM_MONSTERS:
                filtered_medium_monsters.append(monster)
            elif monster["name"] in HARD_MONSTERS:
                filtered_hard_monsters.append(monster)
            else:
                logging.warning(f"[MHRise] Uncategorized monster {monster["name"]} in available pool")

        return filtered_easy_monsters, filtered_medium_monsters, filtered_hard_monsters

    def _monster_to_tier(self, monster: dict) -> str:
        if monster in self.easy_seed_monsters:
            return "easy"
        elif monster in self.medium_seed_monsters:
            return "medium"
        elif monster in self.hard_seed_monsters:
            return "hard"
        elif monster == self.starting_monster:
            return "start"
        else:
            return "goal"

    def _generate_equipment_pack_for_tier(self, rare: int, weapon_types: set[WeaponType]):
            # Define a filter function that gathers all valid armor of a rarity
            # and returns a dict with 5 entries, one for each armor slot
            def _filter_armor(rarity):
                # filter by rarity
                armors = [a for a in ARMOR_DATA if a["rarity"] == rarity]

                # filter by sex requirements
                if self.options.genderlocked_armor_sets.value == GenderlockedArmorSets.option_enable_female_only_armor:
                    armors = list(filter(lambda a: a["sex_type"] == SexType.Both
                                     or a["sex_type"] == SexType.FemaleOnly, armors))
                elif self.options.genderlocked_armor_sets.value == GenderlockedArmorSets.option_enable_male_only_armor:
                    armors = list(filter(lambda a: a["sex_type"] == SexType.Both
                                     or a["sex_type"] == SexType.MaleOnly, armors))
                else:
                    armors = list(filter(lambda a: a["sex_type"] == SexType.Both, armors))

                # Split by armor slot and return
                output = {}
                for slot in list(ArmorSlot):
                    slot_armors = [a for a in armors if a["armor_slot"] == slot]
                    output[slot] = slot_armors
                
                return output

            # define a filter function that gathers all valid weapons of a rarity
            # and returns a dict with an entry for each weapon type
            def _filter_weapons(rarity):
                # filter by rarity
                weapons = [w for w in WEAPON_DATA if w["rarity"] == rarity]

                # split by available weapon types and return
                output = {}
                for wt in weapon_types:
                    slot_weapons = [w for w in weapons if w["weapon_type"] == wt]
                    output[wt] = slot_weapons
                return output

            # define a function that returns a list of decoration material ids for
            # a given rarity. The client will add 5 of each material for each pack.
            def _get_decos(rarity):
                if rarity < Rarity.Ra4: # no decos in low rank
                    return []
                if rarity < Rarity.Ra6: # aquaglow starts in 4*
                    return [DECORATION_JEWELS["Aquaglow Jewel"]]
                if rarity < Rarity.Ra7: # Bloodrun starts in 6*
                    return [DECORATION_JEWELS["Aquaglow Jewel"], DECORATION_JEWELS["Bloodrun Jewel"]]
                if rarity < Rarity.Ra9: # Lazurite starts with 7*
                    return [DECORATION_JEWELS["Aquaglow Jewel"], DECORATION_JEWELS["Bloodrun Jewel"],
                            DECORATION_JEWELS["Lazurite Jewel"]]
                else: # Soverign starts in MR 5*, Anomaly is postgame only
                    return [DECORATION_JEWELS["Aquaglow Jewel"], DECORATION_JEWELS["Bloodrun Jewel"],
                            DECORATION_JEWELS["Lazurite Jewel"], DECORATION_JEWELS["Sovereign Jewel"]]

            # Gather candidate weapons and armor
            available_armor = _filter_armor(rare)
            available_weapons = _filter_weapons(rare)
            pack_weapons = []
            pack_armor = []

            # Generate a starting equip set of Ra1 gear
            # This special set includes 3 of each weapon type and 3 armor sets
            # Due to limited variety, it doesn't care about repeated weapon elements
            if rare == Rarity.Ra1:
                for wt in weapon_types:
                    pack_weapons += [w["weapon_id"] for w in self.random.sample(available_weapons[wt], 3)]

                for slot in ArmorSlot:
                    pack_armor += [a["armor_id"] for a in self.random.sample(available_armor[slot], 3)]

                self.equipment_pack_weapons.append(pack_weapons)
                self.equipment_pack_armor.append(pack_armor)
                self.equipment_pack_other.append(_get_decos(rare))

            # Handle all other gear rarities
            else:
                # Select weapon elements
                # Low/High rank gear gets 6 elements, while MR gear gets all 10 elements + 2 repeats
                if rare < Rarity.Ra8:
                    available_elements = self.random.sample(list(ElementType), 6)
                else:
                    available_elements = list(ElementType) + self.random.sample(list(ElementType), 2)

                # For each relevant weapon type, select one weapon of each target element
                for wt in weapon_types:
                    selected_weapons = []
                    for elem in available_elements:
                        weapons_with_elem = [w["weapon_id"] for w in available_weapons[wt] if w["element_type"] == elem]

                        # Fallback that handles cases where a weapon element doesn't exist in a rarity
                        # In these cases, pick a random weapon of any element
                        # This can, in rare cases, result in a duplicate.
                        # I think that's funny, so it stays for now
                        if not weapons_with_elem:
                            selected_weapons.append(self.random.choice([w["weapon_id"] for w in available_weapons[wt]]))
                        else:
                            selected_weapons.append(self.random.choice(weapons_with_elem))

                    # Split the weapons into packs, MR weapons into 4 packs and LR/HR into 2 packs
                    if rare < Rarity.Ra8:
                        pack_weapons += [selected_weapons[:3], selected_weapons[3:]]
                    else:
                        pack_weapons += [selected_weapons[:3], selected_weapons[3:6], selected_weapons[6:9], selected_weapons[9:]]

                # For each armor slot, choose 3 armor pieces for each pack
                for slot in ArmorSlot:
                    selected_armor = [a["armor_id"] for a in self.random.sample(available_armor[slot], 12)]
                    if rare < Rarity.Ra8:
                        pack_armor += [selected_armor[:3], selected_armor[3:]]
                    else:
                        pack_armor += [selected_armor[:3], selected_armor[3:6], selected_armor[6:9], selected_armor[9:]]

                # Split pack_weapons and pack_armor by pack, then add the items to the pack lists
                # The functions above don't group their output by pack, but they do follow a repeating
                # pattern, so we can gather a single pack's weapons/armor by getting every other item (LR/HR) 
                # or every 4th item (MR)
                if rare < Rarity.Ra8:
                    pack_count = 2
                else:
                    pack_count = 4

                for i in range(pack_count):
                    grouped_weapons = []
                    for weapons in [pack_weapons[n] for n in range(i, len(pack_weapons), pack_count)]:
                        grouped_weapons += weapons

                    grouped_armor = []
                    for armors in [pack_armor[n] for n in range(i, len(pack_armor), pack_count)]:
                        grouped_armor += armors
                    
                    # Add each pack's gear to the overall list of gear
                    self.equipment_pack_weapons.append(grouped_weapons)
                    self.equipment_pack_armor.append(grouped_armor)
                    self.equipment_pack_other.append(_get_decos(rare))