"""Turn RotorHazard data into GFPV Link protocol v2 objects (docs/protocol.md).

This module only talks to `rhapi`, never imports RotorHazard modules, so it can
be unit-tested with a fake rhapi (see plugin/tests).
"""
import json
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# Class attributes shown in RH's class editor (registered in plugin.py).
ATTR_KIND = "gfpvlink_kind"      # auto | qualifier | bracket | hidden
ATTR_FORMAT = "gfpvlink_format"  # fai16de, multigp16de, ... (set on bracket generation)

# Mirrors of RotorHazard enums (Database.py / RHRace.py, RH 4.5.2).
PROGRAM_HEAT_RESULT = 1
PROGRAM_CLASS_RESULT = 2
HEAT_STATUS = {0: "planned", 1: "projected", 2: "confirmed"}
START_FIRST_LAP = 1
RACE_STATUS = {0: "idle", 3: "staging", 1: "racing", 2: "done"}

MAX_STR = 120


def _s(value, limit=MAX_STR):
    """Clean optional string for the protocol (trimmed, length-limited, None if empty)."""
    if value is None:
        return None
    value = str(value).strip()
    return value[:limit] if value else None


def _ms(value):
    """RH stores times as float milliseconds. 0/None/negative -> None."""
    try:
        value = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _epoch_ms(formatted):
    """SavedRaceMeta.start_time_formatted ('%Y-%m-%d %H:%M:%S.%f', local time) -> epoch ms."""
    if not formatted:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime.strptime(formatted, fmt).timestamp() * 1000)
        except (TypeError, ValueError):
            continue
    return None


def bracket_format(generator, generate_args):
    """Map a HEAT_GENERATE event to a protocol format id, or None if not a regulation bracket.

    RH 4.5.2 generator ids are cleanVarName(label), e.g. 'Regulation_bracket__double_elimination',
    with generate_args['standard'] in fai16 | fai32 | fai64 | multigp16.
    """
    gen = (generator or "").lower()
    standard = (generate_args or {}).get("standard")
    if "regulation_bracket" not in gen or not standard:
        return None
    return f"{standard}{'de' if 'double' in gen else 'se'}"


class PayloadBuilder:
    def __init__(self, rhapi, publish_names=False):
        self.rhapi = rhapi
        self.db = rhapi.db
        self.publish_names = publish_names

    # ------------------------------------------------------------ classes

    def class_kind(self, race_class):
        """Effective kind: qualifier | bracket | hidden."""
        kind = (self.db.raceclass_attribute_value(race_class, ATTR_KIND) or "auto").lower()
        if kind in ("qualifier", "bracket", "hidden", "other"):
            return kind
        # auto: a class whose slots are seeded from heat results is a bracket.
        for heat in self.db.heats_by_class(race_class.id):
            for slot in self.db.slots_by_heat(heat.id):
                if slot.method == PROGRAM_HEAT_RESULT:
                    return "bracket"
        return "qualifier"

    def synced_classes(self):
        """{class_id: (race_class, kind)} for every class not marked hidden."""
        out = {}
        for race_class in self.db.raceclasses:
            kind = self.class_kind(race_class)
            if kind != "hidden":
                out[race_class.id] = (race_class, kind)
        return out

    def class_obj(self, race_class, kind, with_ranking=True):
        obj = {
            "id": race_class.id,
            "name": _s(race_class.name) or f"Class {race_class.id}",
            "kind": kind,
            "format": _s(self.db.raceclass_attribute_value(race_class, ATTR_FORMAT), 32) if kind == "bracket" else None,
            "order": race_class.order if race_class.order is not None else race_class.id,
            "ranking_label": None,
        }
        if with_ranking:
            label, ranking = self.ranking(race_class)
            obj["ranking_label"] = label
            obj["ranking"] = ranking
        return obj

    def ranking(self, race_class):
        """(label, [ {pilot_id, position, metric} ]) for a class.

        Uses the class ranking method if one is set in RH (e.g. 'Best 3 Rounds'),
        else the class leaderboard's primary sort (consecutive laps / fastest lap / race time).
        """
        try:
            ranked = self.db.raceclass_ranking(race_class)
        except Exception:  # RH raises on some empty classes
            logger.debug("GFPV Link: no ranking for class %s", race_class.id, exc_info=True)
            ranked = None
        if ranked and ranked.get("ranking"):
            meta = ranked.get("meta") or {}
            fields = [f["name"] for f in meta.get("rank_fields", []) if f.get("name") != "starts"]
            rows = []
            for row in ranked["ranking"]:
                if not row.get("pilot_id") or row.get("position") is None:
                    continue
                metric = " · ".join(str(row[f]) for f in fields if row.get(f) not in (None, ""))
                rows.append({"pilot_id": row["pilot_id"], "position": int(row["position"]), "metric": _s(metric)})
            return _s(meta.get("method_label")), rows

        try:
            results = self.db.raceclass_results(race_class)
        except Exception:
            logger.debug("GFPV Link: no results for class %s", race_class.id, exc_info=True)
            results = None
        if not results or "meta" not in results:
            return None, []
        primary = results["meta"].get("primary_leaderboard", "by_race_time")
        label, metric_of = {
            "by_consecutives": ("Consecutive laps", lambda r: r.get("consecutives")),
            "by_fastest_lap": ("Fastest lap", lambda r: r.get("fastest_lap")),
        }.get(primary, ("Race time", lambda r: f"{r.get('laps')} laps · {r.get('total_time')}"))
        if primary == "by_consecutives":
            base = results["meta"].get("consecutives_count")
            if base:
                label = f"Best {base} consecutive laps"
        rows = []
        for row in results.get(primary, []):
            if not row.get("pilot_id") or row.get("position") is None:
                continue
            rows.append({"pilot_id": row["pilot_id"], "position": int(row["position"]), "metric": _s(metric_of(row))})
        return label, rows

    # ------------------------------------------------------------- pilots

    def pilot_obj(self, pilot):
        color = pilot.color if pilot.color and str(pilot.color).startswith("#") else None
        return {
            "id": pilot.id,
            "callsign": _s(pilot.callsign) or f"Pilot {pilot.id}",
            "name": _s(pilot.name) if self.publish_names else None,
            "color": color,
        }

    def pilots(self):
        return [self.pilot_obj(p) for p in self.db.pilots]

    # -------------------------------------------------------------- heats

    def frequencies(self):
        """Node index -> {'label': 'R1', 'mhz': 5658} for the active frequency set."""
        try:
            profile = self.rhapi.race.frequencyset
            data = json.loads(profile.frequencies)
        except Exception:
            logger.debug("GFPV Link: cannot read frequency set", exc_info=True)
            return {}
        out = {}
        bands, channels, freqs = data.get("b", []), data.get("c", []), data.get("f", [])
        for i, mhz in enumerate(freqs):
            if not mhz:
                continue
            band = bands[i] if i < len(bands) and bands[i] else ""
            chan = channels[i] if i < len(channels) and channels[i] else ""
            out[i] = {"label": _s(f"{band}{chan}", 8), "mhz": int(mhz)}
        return out

    def heat_obj(self, heat, freqs=None):
        freqs = self.frequencies() if freqs is None else freqs
        status = HEAT_STATUS.get(heat.status, "planned")
        slots = []
        for idx, slot in enumerate(sorted(self.db.slots_by_heat(heat.id), key=lambda s: (s.node_index is None, s.node_index or 0, s.id))):
            node = slot.node_index if slot.node_index is not None else idx
            seed = None
            if slot.method == PROGRAM_HEAT_RESULT and slot.seed_id:
                seed = {"type": "heat", "id": slot.seed_id, "rank": slot.seed_rank or 0}
            elif slot.method == PROGRAM_CLASS_RESULT and slot.seed_id:
                seed = {"type": "class", "id": slot.seed_id, "rank": slot.seed_rank or 0}
            pilot_id = slot.pilot_id or None
            # Real frequencies are only known once RH has projected/confirmed the heat.
            freq = freqs.get(slot.node_index) if status != "planned" and slot.node_index is not None else None
            if pilot_id is None and seed is None:
                continue  # empty, unseeded node: nothing to show
            slots.append({"node": node, "pilot_id": pilot_id, "freq": freq, "seed": seed})
        return {
            "id": heat.id,
            "class_id": heat.class_id or None,
            "name": _s(heat.name) or _s(heat.auto_name) or f"Heat {heat.id}",
            "order": heat.order if heat.order is not None else heat.id,
            "status": status,
            "slots": slots,
        }

    def heats(self, class_ids):
        freqs = self.frequencies()
        out = []
        for class_id in class_ids:
            out.extend(self.heat_obj(h, freqs) for h in self.db.heats_by_class(class_id))
        return out

    # -------------------------------------------------------------- races

    def race_obj(self, race, start_lap_cache=None):
        start_lap_cache = {} if start_lap_cache is None else start_lap_cache
        if race.format_id not in start_lap_cache:
            fmt = self.db.raceformat_by_id(race.format_id) if race.format_id else None
            # RH counts every crossing as a lap with FIRST_LAP; otherwise the first crossing is the start.
            start_lap_cache[race.format_id] = 0 if fmt is not None and fmt.start_behavior == START_FIRST_LAP else 1
        skip = start_lap_cache[race.format_id]

        laps_by_pilot = {}
        for run in self.db.pilotruns_by_race(race.id):
            if not run.pilot_id:
                continue
            laps = [lap for lap in self.db.laps_by_pilotrun(run.id) if not lap.deleted]
            laps.sort(key=lambda lap: lap.lap_time_stamp)
            laps_by_pilot[run.pilot_id] = [t for t in (_ms(lap.lap_time) for lap in laps[skip:]) if t is not None][:500]

        board = {}
        leaderboard = self.db.race_results(race)
        if leaderboard and "meta" in leaderboard:
            for row in leaderboard.get(leaderboard["meta"].get("primary_leaderboard", "by_race_time"), []):
                if row.get("pilot_id"):
                    board[row["pilot_id"]] = row

        results = []
        for pilot_id in sorted(set(laps_by_pilot) | set(board)):
            row = board.get(pilot_id, {})
            laps = laps_by_pilot.get(pilot_id, [])
            results.append({
                "pilot_id": pilot_id,
                "position": int(row["position"]) if row.get("position") is not None else None,
                "laps": laps,
                "total_ms": _ms(row.get("total_time_raw")),
                "best_lap_ms": _ms(row.get("fastest_lap_raw")) or (min(laps) if laps else None),
            })
        return {
            "id": race.id,
            "heat_id": race.heat_id,
            "class_id": race.class_id or None,
            "round": race.round_id or 0,
            "started_at": _epoch_ms(getattr(race, "start_time_formatted", None)),
            "results": results[:16],
        }

    def races_for_classes(self, class_ids):
        cache = {}
        out = []
        for class_id in class_ids:
            out.extend(self.race_obj(r, cache) for r in self.db.races_by_raceclass(class_id))
        return out

    def races_for_heat(self, heat_id):
        cache = {}
        return [self.race_obj(r, cache) for r in self.db.races_by_heat(heat_id)]

    # --------------------------------------------------------------- live

    def live(self, state=None, now_ms=None):
        if state is None:
            state = RACE_STATUS.get(getattr(self.rhapi.race, "status", 0), "idle")
        heat_id = self.rhapi.race.heat
        return {
            "current_heat_id": heat_id or None,
            "state": state,
            "updated_at": now_ms if now_ms is not None else int(datetime.now().timestamp() * 1000),
        }

    # ----------------------------------------------------------- payloads

    def snapshot(self, state=None):
        synced = self.synced_classes()
        ids = list(synced)
        return {
            "classes": [self.class_obj(c, kind) for c, kind in synced.values()],
            "pilots": self.pilots(),
            "heats": self.heats(ids),
            "races": self.races_for_classes(ids),
            "live": self.live(state),
        }
