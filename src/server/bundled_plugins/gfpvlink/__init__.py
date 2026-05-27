"""GFPV Link plugin for RotorHazard 4.5+.

Copy this folder to src/server/plugins/gfpvlink and restart RotorHazard.
Configure it in Settings > GFPV Link.
"""
from eventmanager import Evt

from .plugin import GFPVLink

NAME = "gfpvlink"  # RH keeps one handler per (event, name)
PRIORITY = 500     # run after RH's own handlers so results are saved


def initialize(rhapi):
    link = GFPVLink(rhapi)

    def on(evt, handler, priority=PRIORITY):
        rhapi.events.on(evt, handler, priority=priority, name=NAME)

    on(Evt.STARTUP, link.on_startup, priority=200)
    on(Evt.OPTION_SET, link.on_option_set)

    # Live state
    on(Evt.HEAT_SET, link.on_heat_set)
    on(Evt.RACE_STAGE, link.live_state_handler("staging"))
    on(Evt.RACE_START, link.live_state_handler("racing"))
    on(Evt.RACE_FINISH, link.live_state_handler("done"))
    on(Evt.RACE_STOP, link.live_state_handler("done"))
    for evt in (Evt.RACE_ABORT, Evt.LAPS_DISCARD, Evt.LAPS_CLEAR):
        on(evt, link.live_state_handler("idle"))

    # Results
    on(Evt.LAPS_SAVE, link.on_laps_save)
    on(Evt.LAPS_RESAVE, link.on_laps_save)
    on(Evt.CACHE_READY, link.on_cache_ready)

    # Heats and pilots
    for evt in (Evt.HEAT_ADD, Evt.HEAT_ALTER, Evt.HEAT_DUPLICATE):
        on(evt, link.on_heat_change)
    on(Evt.HEAT_DELETE, link.on_heat_delete)
    on(Evt.HEAT_GENERATE, link.on_heat_generate)
    on(Evt.PILOT_ADD, link.on_pilot_change)
    on(Evt.PILOT_ALTER, link.on_pilot_change)
    on(Evt.PILOT_DELETE, link.on_pilot_delete)

    # Anything structural: full resync
    for evt in (Evt.CLASS_ADD, Evt.CLASS_DUPLICATE, Evt.CLASS_ALTER, Evt.CLASS_DELETE, Evt.RACE_ALTER,
                Evt.DATABASE_RESET, Evt.DATABASE_RESTORE, Evt.DATABASE_IMPORT, Evt.DATABASE_RECOVER):
        on(evt, link.on_structure_change)
