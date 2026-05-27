"""RotorHazard integration: settings UI, class attributes and event wiring."""
import functools
import logging
import threading

import requests
from RHUI import UIField, UIFieldSelectOption, UIFieldType

from .client import SyncClient
from .payload import ATTR_FORMAT, ATTR_KIND, PayloadBuilder, bracket_format

logger = logging.getLogger(__name__)

VERSION = "2.0.0"
DEFAULT_SERVER = "https://link.gfpv.fr"
PANEL = "gfpvlink"

OPT_ENABLED = "gfpvlink_enabled"
OPT_EVENT = "gfpvlink_event"
OPT_TOKEN = "gfpvlink_token"
OPT_SERVER = "gfpvlink_server"
OPT_NAMES = "gfpvlink_publish_names"


class RequestsHttp:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = f"gfpvlink-plugin/{VERSION}"

    def request(self, method, url, json, headers, timeout):
        r = self.session.request(method, url, json=json, headers=headers, timeout=timeout)
        try:
            body = r.json()
        except ValueError:
            body = None
        return r.status_code, body


def safe(fn):
    """Never let a sync problem break a RotorHazard event handler."""
    @functools.wraps(fn)
    def wrapper(self, args=None):
        try:
            return fn(self, args or {})
        except Exception:
            logger.exception("GFPV Link: error in %s", fn.__name__)
    return wrapper


class GFPVLink:
    def __init__(self, rhapi):
        self.rhapi = rhapi
        self.db = rhapi.db
        self.builder = PayloadBuilder(rhapi)
        self.client = SyncClient(RequestsHttp(), self._build_snapshot, VERSION, on_status=self._notify)
        self.sent_rankings = {}

    # ------------------------------------------------------------------ UI

    def register_ui(self):
        ui, fields = self.rhapi.ui, self.rhapi.fields
        ui.register_panel(PANEL, "GFPV Link", "settings")
        ui.register_quickbutton(PANEL, "gfpvlink-resync", "Resync now", self.on_resync)

        fields.register_option(UIField(
            OPT_ENABLED, "Enable GFPV Link", UIFieldType.CHECKBOX,
            desc="Send heats and results to the GFPV Link website."), PANEL)
        fields.register_option(UIField(
            OPT_EVENT, "Event ID", UIFieldType.TEXT,
            desc="Given when the event is created on GFPV Link (e.g. gfpv-cup-r3-7k2x)."), PANEL)
        fields.register_option(UIField(
            OPT_TOKEN, "Push token", UIFieldType.PASSWORD, private=True,
            desc="Secret given with the event ID. Keeps others from writing to your event."), PANEL)
        fields.register_option(UIField(
            OPT_SERVER, "Server", UIFieldType.TEXT, placeholder=DEFAULT_SERVER,
            desc="Leave empty for the official server."), PANEL)
        fields.register_option(UIField(
            OPT_NAMES, "Publish real names", UIFieldType.CHECKBOX,
            desc="Off: only callsigns are published."), PANEL)

        fields.register_raceclass_attribute(UIField(
            ATTR_KIND, "GFPV Link", UIFieldType.SELECT, value="auto",
            options=[UIFieldSelectOption("auto", "Auto"), UIFieldSelectOption("qualifier", "Qualifier"),
                     UIFieldSelectOption("bracket", "Bracket"), UIFieldSelectOption("hidden", "Hidden")],
            desc="How this class shows on GFPV Link. Auto: bracket if heats are seeded from other heats."))
        fields.register_raceclass_attribute(UIField(
            ATTR_FORMAT, "GFPV Link bracket format", UIFieldType.TEXT,
            desc="Set automatically when a regulation bracket is generated (e.g. fai16de)."))

    def _notify(self, level, message):
        try:
            self.rhapi.ui.message_notify(message)
        except Exception:
            logger.debug("GFPV Link: notify failed", exc_info=True)

    # ------------------------------------------------------------ settings

    def apply_settings(self):
        opt = self.db.option
        enabled = str(opt(OPT_ENABLED, "0")) in ("1", "true", "True")
        event = (opt(OPT_EVENT, "") or "").strip().lower()
        token = (opt(OPT_TOKEN, "") or "").strip()
        server = (opt(OPT_SERVER, "") or "").strip() or DEFAULT_SERVER
        self.builder.publish_names = str(opt(OPT_NAMES, "0")) in ("1", "true", "True")

        if not enabled:
            self.client.configure(None, None, None)
            logger.info("GFPV Link is disabled (Settings > GFPV Link)")
            return
        if not event or not token:
            self.client.configure(None, None, None)
            logger.warning("GFPV Link: event ID and push token are required (Settings > GFPV Link)")
            return

        def check_then_start():
            self.client.configure(server, event, token)
            ok, message = self.client.health()
            if not ok:
                self.client.configure(None, None, None)
                logger.warning("GFPV Link: %s", message)
                self._notify("error", f"GFPV Link: {message}")
            else:
                logger.info("GFPV Link: syncing event %s to %s", event, server)

        threading.Thread(target=check_then_start, name="gfpvlink-health", daemon=True).start()

    # ------------------------------------------------------------- helpers

    def _build_snapshot(self):
        snap = self.builder.snapshot()
        self.sent_rankings = {c["id"]: c.get("ranking") for c in snap["classes"]}
        return snap

    def _synced(self, class_id):
        """(race_class, kind) if this class is synced, else None."""
        if not class_id:
            return None
        race_class = self.db.raceclass_by_id(class_id)
        if race_class is None:
            return None
        kind = self.builder.class_kind(race_class)
        return None if kind == "hidden" else (race_class, kind)

    # -------------------------------------------------------------- events

    @safe
    def on_startup(self, args):
        self.register_ui()
        self.apply_settings()

    @safe
    def on_option_set(self, args):
        if str(args.get("option", "")).startswith("gfpvlink"):
            self.apply_settings()

    @safe
    def on_resync(self, args):
        self.apply_settings()
        self._notify("info", "GFPV Link: full resync requested")

    @safe
    def on_heat_set(self, args):
        self.client.enqueue(live=self.builder.live())

    def live_state_handler(self, state):
        """Handler for race state events (stage/start/finish/stop/abort)."""
        def handler(args=None):
            try:
                self.client.enqueue(live=self.builder.live(state))
            except Exception:
                logger.exception("GFPV Link: error sending live state %s", state)
        return handler

    @safe
    def on_laps_save(self, args):
        race = self.db.race_by_id(args.get("race_id")) if args.get("race_id") else None
        if race is None:
            return
        synced = self._synced(race.class_id)
        changes = {}
        if synced:
            race_class, kind = synced
            class_obj = self.builder.class_obj(race_class, kind)
            self.sent_rankings[race_class.id] = class_obj["ranking"]
            changes = {
                # All races of the heat: a re-run may replace an earlier one.
                "races": self.builder.races_for_heat(race.heat_id),
                # Bracket slots downstream may now have pilots.
                "heats": self.builder.heats([race_class.id]),
                "classes": [class_obj],
            }
        if args.get("_eventName") == "lapsSave":
            changes["live"] = self.builder.live("idle")
        if changes:
            self.client.enqueue(**changes)

    @safe
    def on_heat_change(self, args):
        heat_id = args.get("heat_id")
        heat = self.db.heat_by_id(heat_id) if heat_id else None
        if heat is None:
            return
        if self._synced(heat.class_id):
            self.client.enqueue(heats=[self.builder.heat_obj(heat)])
        else:
            self.client.enqueue(deleted={"heats": [heat.id]})

    @safe
    def on_heat_delete(self, args):
        if args.get("heat_id"):
            self.client.enqueue(deleted={"heats": [args["heat_id"]]})

    @safe
    def on_heat_generate(self, args):
        fmt = bracket_format(args.get("generator"), args.get("generate_args"))
        class_id = args.get("output_class_id")
        if fmt and class_id:
            self.db.raceclass_alter(class_id, attributes={ATTR_KIND: "bracket", ATTR_FORMAT: fmt})
            logger.info("GFPV Link: class %s marked as %s bracket", class_id, fmt)
        self.client.request_snapshot()

    @safe
    def on_pilot_change(self, args):
        pilot = self.db.pilot_by_id(args.get("pilot_id")) if args.get("pilot_id") else None
        if pilot is not None:
            self.client.enqueue(pilots=[self.builder.pilot_obj(pilot)])

    @safe
    def on_pilot_delete(self, args):
        if args.get("pilot_id"):
            self.client.enqueue(deleted={"pilots": [args["pilot_id"]]})

    @safe
    def on_structure_change(self, args):
        """Classes, race reassignments, database reset/restore/import: resend everything."""
        self.client.request_snapshot()

    @safe
    def on_cache_ready(self, args):
        """Rankings are rebuilt after results change: send the ones that moved."""
        changed = []
        for race_class, kind in self.builder.synced_classes().values():
            class_obj = self.builder.class_obj(race_class, kind)
            if self.sent_rankings.get(race_class.id) != class_obj["ranking"]:
                self.sent_rankings[race_class.id] = class_obj["ranking"]
                changed.append(class_obj)
        if changed:
            self.client.enqueue(classes=changed)
