"""Built-in mode and state labels for the animation graphs.

Halo 1 uses Tool's positional slot tables. Later labels come from MCC
animation lookups, global string ID tables and model_animation_graph tags.
"""

from ...halo1_animation_names import SLOT_STATES as HALO1_STATES, UNIT_MODES as HALO1_MODES

_COMMON_MODES = """
    c_dropship asleep patrol combat crouch active_camouflage flee
    berserk flaming panic stunned climb hoist vault flight ui
    perch_wall_left perch_wall_right perch_wall_center perch_wall_ceiling
""".split()
_LEGACY_COVER_MODES = """
    bunker_cover bunker_open corner_cover_left corner_cover_right
    corner_open_left corner_open_right
""".split()
_HALO3_ODST_MODES = ['infection_spew']
_HALO3_MODES = """
    armored protected bubbleshield instantcover hoist_crouch hoist_stand go_kamikaze
    act_guard_1 act_guard_2 act_guard_3 act_guard_4 act_guard_crouch_1 act_guard_wall_1
    act_asleep_1 act_typing act_kneel_1 act_kneel_2 act_kneel_3 act_kneel_4
    act_injured_ankle act_injured_sit_wall act_injured_shoulder act_injured_gut
    act_bugger_lunch act_medic act_work act_smoking act_cards act_cower_1 act_cower_2 act_tai_chi
    act_backup_left act_backup_right act_combat
    act_cheering_1 act_cheering_2 act_cheering_3 act_cheering_4 act_cheering_5
    act_eat_1 act_doze_sit_1 act_doze_stand_1 act_pee_1 act_examine_1 act_watch_1 act_track_1
    act_sniff_1 act_poke_1 act_gaze_1 act_gaze_2
    act_captured_1 act_captured_sit_wall act_captured_cuffed_wall act_captured_kneel
    act_guard_crouch act_work_stand act_laser act_laser1 act_laser2 act_laser3 act_laser4 act_laser5
""".split()
# Reach Tool includes depot in its animation graph mode list during cache builds.
_REACH_MODES = "bunker sprint stand alert flight_crouch vent roar depot".split()
_CORINTH_MODES = """
    bunker sprint flight_crouch suppress self_preserve search shield posing alert
    activator commander_jump depot drop_pod panel ledge grab_biped get_grabbed
""".split()

MODES = {
    'halo1': list(HALO1_MODES),
    'halo2': _COMMON_MODES + _LEGACY_COVER_MODES,
    'halo3': _COMMON_MODES + _LEGACY_COVER_MODES + _HALO3_MODES + _HALO3_ODST_MODES,
    'halo3odst': _COMMON_MODES + _LEGACY_COVER_MODES + _HALO3_MODES + _HALO3_ODST_MODES + ['detonating'],
    'reach': _COMMON_MODES + _HALO3_MODES + _REACH_MODES,
    'halo4': _COMMON_MODES + _HALO3_MODES + _CORINTH_MODES,
    'halo2a': _COMMON_MODES + _HALO3_MODES + _CORINTH_MODES,
}

_OFF_HAND_STATES = """
    disarm_left drop_left ready_left ready_left_overheated put_away_left
    reload_1_left reload_2_left chamber_1_left chamber_2_left fire_1_left fire_2_left
    charged_1_left charged_2_left overheating_left overheated_left o_h_exit_left
""".split()

_COMMON_STATES = """
    reload_1 reload_2 chamber_1 chamber_2 fire_1 fire_2 charged_1 charged_2
    melee melee_flurry overheat idle gesture turn_left turn_right
    dive_front dive_back dive_left dive_right
    move_front move_back move_left move_right slide_front slide_back slide_left slide_right
    walk_front walk_back walk_left walk_right climb_up climb_down airborne land_soft land_hard
    throw_grenade disarm drop ready put_away aim_still_up aim_move_up aim_still_down aim_move_down
    surprise_front surprise_back berserk evade_left evade_right signal_move signal_attack warn
    stunned_front stunned_back stunned_left stunned_right celebrate panic melee_airborne flaming
    resurrect_front resurrect_back melee_continuous feeding leap_start leap_airborne leap_melee leap_land
    airborne_dead landing_dead acc_front_back acc_left_right acc_up_down enter exit look talk
    flying_front flying_back flying_left flying_right opening closing hovering posing moving overlays
    light_off light_on reload_empty reload_full overheated overcharged overcharged_jitter ammunition
    misfire_1 misfire_2 throw_overheated overheating ready_overheated exit_empty exit_full o_h_exit o_h_s_enter
    melee_1sthit melee_1sthit2idle melee_2ndhit melee_2ndhit2idle melee_3rdhit
    steering roll throttle velocity braking ground_speed ground_speed_rear occupied unoccupied position power
    board ejection stunned climb attach detach pitch_and_turn emitting enter_a enter_b enter_c enter_d
    reload_enter reload_continue_empty reload_continue_full reload_exit
    melee_back melee_dash melee_dash_airborne melee_lunge melee_lunge_airborne
    melee_strike_1 melee_strike_2 melee_strike_3 melee_strike_4 melee_tackle melee_off_hand
    thrash_front thrash_back smash_left smash_right smash_forward
    land takeoff perch arm_offsets constant_overlay deploy
    advance brace cheer fallback grip hold point shakefist taunt wave user_animation
""".split() + _OFF_HAND_STATES

_HALO2_STATES = """
    zapping push twist emotions user0 user1 user2 user3 user4 user5 user6 user7 user8 user9
    closed infect shake_fist
    suspension_left_front suspension_right_front suspension_left_back suspension_right_back
""".split()

# Before Reach, sprint is a state. Reach and later use a mode and separate phase states.
_PRE_REACH_STATES = ['sprint']

# Halo 3 and later request "pendulum" on biped aiming channel 4.
_HALO3_STATES = """
    turn_absolute throw_equipment weapon_stow_anchor disabled order_search order_attack order_grenade
    found go_berserk go_kamikaze evade_front evade_back sniff track dead
    exit_patrol exit_left exit_right look_weapon_down pendulum l_lift_aim r_lift_aim
    airborne_arc draw_wpn_fast draw_wpn_slow exit_and_detach
    melee_left melee_right melee_lunge_unaimed melee_lunge_unaimed_airborne
    stationary_march turn_left_45 turn_right_45
    move_front_turn_left_45 move_front_turn_right_45 move_back_turn_left_45 move_back_turn_right_45
    move_left_turn_left_45 move_left_turn_right_45 move_right_turn_left_45 move_right_turn_right_45
    buckle buckle_wobble airborne_open airborne_closed airborne_overlay anticipate recover infection_wrestle
""".split()
_FLOOD_STATES = """
    infect infection_front infection_back infection_start infection_spew
    morph morph_arrival
    from_ranged from_stalker from_tank to_ranged to_stalker to_tank
""".split()

_REACH_STATES = """
    idle_dual_left left_nonfire equipment_stow_anchor peek sprinting jump fall use_health_station
    exit_a exit_b exit_c exit_d
    sprint_enter sprint_loop sprint_loop_airborne sprint_exit
    vent_enter vent_loop vent_exit vent_enter_left vent_loop_left vent_exit_left
    throw_grenade_back throw_vent ready_initial melee_strike_overheated melee_strike_vent
    throttle_forward throttle_side throttle_vertical melee_clang mandibles
    open close morph roar roar_push melee_strike_dash melee_strike_dash_airborne
    juke_anticipation_front juke_anticipation_back juke_anticipation_left juke_anticipation_right
    juke_front juke_back juke_left juke_right
""".split()

_CORINTH_STATES = """
    melee_ranger idle_empty turn_left_composite turn_right_composite throw_weapon throw_ball
    locomote grab_object throw_object lead_in throw_biped sword_flick sword_flick_ranger spawn_pawn sword_flick_battlewagon
    commander_jump_tell commander_jump commander_jump_enter throw_collected_projectile
    go_berserk_shield_depleted go_berserk_stuck_with_grenade resurrect_from_ground resurrect activator
    moving_composite using_device first_time_pickup using_device_enter using_device_loop using_device_exit
    end_game shake_fist flee vehicle iron_sights sync_animation melee_ball
    phase_into_ground phase_from_ground
    vault_enter vault_air vault_exit vault_hi_enter vault_hi_air vault_hi_exit
    vault_light_air vault_heavy_air
""".split()

STATES = {
    # The Halo 1 picker uses HALO1_STATES to keep the slot scopes distinct.
    'halo1': list(dict.fromkeys(state for states in HALO1_STATES.values() for state in states)),
    'halo2': _COMMON_STATES + _PRE_REACH_STATES + _HALO2_STATES,
    'halo3': _COMMON_STATES + _PRE_REACH_STATES + _HALO3_STATES + _FLOOD_STATES,
    'halo3odst': _COMMON_STATES + _PRE_REACH_STATES + _HALO3_STATES + _FLOOD_STATES,
    'reach': _COMMON_STATES + _HALO3_STATES + _REACH_STATES,
    'halo4': _COMMON_STATES + _HALO3_STATES + _REACH_STATES + _CORINTH_STATES,
    'halo2a': _COMMON_STATES + _HALO3_STATES + _REACH_STATES + _CORINTH_STATES,
}


# Groups match exact labels and prefixes. Names such as Halo 1's "turn-left"
# are normalized for grouping only, so selecting them still writes the slot name.
MODE_MENU_GROUPS = {
    'unit': ("Unit & Combat", (), """
        asleep patrol combat crouch active_camouflage flee berserk flaming panic stunned
        armored protected bubbleshield instantcover stand alert suppress self_preserve search shield go_kamikaze
        infection_spew grab_biped get_grabbed
    """.split()),
    'traversal': ("Movement & Traversal", ('hoist_', 'flight_', 'perch_wall_'),
                  "climb hoist vault flight sprint ledge".split()),
    'cover': ("Cover", ('bunker_', 'corner_'), ('bunker',)),
    'guard_activity': ("Guard & Combat Activities", ('act_guard', 'act_backup', 'act_laser'), ('act_combat',)),
    'injury_activity': ("Injury & Captivity Activities", ('act_injured_', 'act_captured_'), ('act_medic',)),
    'ambient_activity': ("Ambient Activities", ('act_',), ()),
    'other': ("Special Modes", (), ()),
}

STATE_MENU_GROUPS = {
    'poses': ("Idle & Poses", ('idle_',), ('posing',)),
    'turning': ("Turns & Pivots", ('turn_', 'move_front_turn_', 'move_back_turn_',
                                   'move_left_turn_', 'move_right_turn_'), ()),
    'movement': ("Movement", ('move_', 'walk_', 'slide_', 'sprint_'), """
        locomote moving moving_composite stationary_march sprint sprinting
    """.split()),
    'traversal': ("Airborne & Traversal", ('dive_', 'evade_', 'land_', 'flying_', 'climb_', 'juke_', 'vault_'), """
        airborne airborne_arc climb fall hovering jump land perch takeoff
    """.split()),
    'aiming': ("Aiming & Overlays", ('aim_', 'acc_'), """
        arm_offsets constant_overlay grip iron_sights left_nonfire look look_weapon_down overlays pendulum
        l_lift_aim r_lift_aim mandibles pitch_and_turn push twist
    """.split()),
    'off_hand': ("Off-Hand Weapon", ('vent_enter_left', 'vent_loop_left', 'vent_exit_left'), _OFF_HAND_STATES),
    'weapon': ("Weapon Handling & Firing", ('chamber_', 'fire_', 'misfire_', 'reload_', 'draw_wpn_'), """
        ammunition disabled disarm drop equipment_stow_anchor first_time_pickup put_away put_away_left ready
        ready_initial ready_left weapon_stow_anchor
    """.split()),
    'heat': ("Weapon Heat & Charge", ('charged_', 'overheat', 'overcharged', 'vent_', 'o_h_'), """
        exit_empty exit_full ready_overheated throw_overheated throw_vent
    """.split()),
    'melee': ("Melee", ('melee_', 'sword_flick'), ('melee',)),
    'special_attack': ("Special Attacks", ('leap_', 'smash_', 'roar'), ('zapping',)),
    'combat': ("Combat & AI Actions", ('go_berserk', 'order_', 'surprise_', 'throw_'), """
        berserk commander_jump commander_jump_enter commander_jump_tell deploy flee found grab_object
        go_kamikaze lead_in panic peek sniff spawn_pawn stunned track
    """.split()),
    'damage': ("Damage, Death & Recovery", ('resurrect', 'stunned_'), """
        airborne_dead buckle buckle_wobble dead flaming landing_dead recover thrash_back thrash_front
    """.split()),
    'interactions': ("Interactions & Boarding", ('enter_', 'exit_', 'using_device_'), """
        attach board detach ejection enter exit sync_animation use_health_station using_device
    """.split()),
    'vehicles': ("Vehicles & Devices", ('ground_speed', 'suspension_', 'throttle_'), """
        activator airborne_closed airborne_open airborne_overlay anticipate braking close closed closing
        emitting light_off light_on occupied open opening position
        power roll steering throttle unoccupied
        vehicle velocity
    """.split()),
    'gestures': ("Gestures & Signals", ('signal_',), """
        advance brace celebrate cheer emotions fallback gesture hold point shake_fist shakefist
        talk taunt warn wave
    """.split()),
    'flood': ("Flood Actions", ('infection_', 'morph', 'from_', 'to_'), ('feeding', 'infect')),
    'other': ("Other States", (), ()),
}


def group_animation_labels(items, definitions):
    grouped = {}
    for item in items:
        name = item[0].replace('-', '_')
        group = next((key for key, (_, prefixes, names) in definitions.items()
                      if name.startswith(prefixes) or name in names), 'other')
        grouped.setdefault(group, []).append(item)
    return grouped
