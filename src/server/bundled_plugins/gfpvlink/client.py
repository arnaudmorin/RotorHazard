"""Background sender for GFPV Link.

RH event handlers only *describe* changes (enqueue a delta or ask for a snapshot).
One worker sends them, so a slow or offline network never blocks the race loop.

Queue rules:
- Deltas merge by object id (newer object wins, delete and upsert cancel each other).
- A snapshot request replaces everything pending (the snapshot is built just before sending).
- Network error / 5xx: keep the pending work and retry with backoff (2s .. 60s).
- 422 (server rejected the payload): drop it and send a snapshot instead.
- 401 / 404 / 423: stop sending until the settings change (reported via on_status).
"""
import logging
import threading
import time

logger = logging.getLogger(__name__)

PROTOCOL = 2
KINDS = ("classes", "pilots", "heats", "races")


class Delta:
    """Accumulates changes keyed by id."""

    def __init__(self):
        self.upserts = {k: {} for k in KINDS}
        self.deleted = {k: set() for k in KINDS}
        self.live = None

    def is_empty(self):
        return self.live is None and not any(self.upserts[k] or self.deleted[k] for k in KINDS)

    def add(self, classes=(), pilots=(), heats=(), races=(), deleted=None, live=None):
        for kind, items in (("classes", classes), ("pilots", pilots), ("heats", heats), ("races", races)):
            for obj in items:
                self.upserts[kind][obj["id"]] = obj
                self.deleted[kind].discard(obj["id"])
        for kind, ids in (deleted or {}).items():
            for obj_id in ids:
                self.upserts[kind].pop(obj_id, None)
                self.deleted[kind].add(obj_id)
        if live is not None:
            self.live = live

    def merge(self, other):
        """Put `other` (older, failed) under self (newer): self wins on conflicts."""
        for kind in KINDS:
            for obj_id, obj in other.upserts[kind].items():
                if obj_id not in self.upserts[kind] and obj_id not in self.deleted[kind]:
                    self.upserts[kind][obj_id] = obj
            for obj_id in other.deleted[kind]:
                if obj_id not in self.upserts[kind]:
                    self.deleted[kind].add(obj_id)
        if self.live is None:
            self.live = other.live

    def to_payload(self):
        payload = {k: list(self.upserts[k].values()) for k in KINDS if self.upserts[k]}
        deleted = {k: sorted(self.deleted[k]) for k in KINDS if self.deleted[k]}
        if deleted:
            payload["deleted"] = deleted
        if self.live is not None:
            payload["live"] = self.live
        return payload


class SyncClient:
    def __init__(self, http, build_snapshot, plugin_version, on_status=None,
                 debounce=0.5, sleep=time.sleep, start_thread=True):
        """
        http: object with .request(method, url, json, headers, timeout) -> (status_code, body_dict_or_None)
              raising OSError-like exceptions on network failure (see plugin.RequestsHttp).
        build_snapshot: callable() -> snapshot payload without protocol/plugin_version.
        on_status: callable(level, message) for user-visible status.
        """
        self.http = http
        self.build_snapshot = build_snapshot
        self.plugin_version = plugin_version
        self.on_status = on_status or (lambda level, msg: None)
        self.debounce = debounce
        self.sleep = sleep

        self.lock = threading.Lock()
        self.wakeup = threading.Event()
        self.delta = Delta()
        self.need_snapshot = False
        self.config = None      # (base_url, event_id, token)
        self.blocked = None     # reason string while stopped by a 401/404/423
        self.backoff = 0

        self._thread = None
        if start_thread:
            self._thread = threading.Thread(target=self._run, name="gfpvlink-sync", daemon=True)
            self._thread.start()

    # -------------------------------------------------------------- public

    def configure(self, base_url, event_id, token):
        with self.lock:
            new = (base_url.rstrip("/"), event_id, token) if base_url and event_id and token else None
            if new != self.config:
                self.config = new
                self.blocked = None
                self.backoff = 0
            self.need_snapshot = new is not None
            self.delta = Delta()
        self.wakeup.set()

    def request_snapshot(self):
        with self.lock:
            self.need_snapshot = True
            self.delta = Delta()
        self.wakeup.set()

    def enqueue(self, **changes):
        with self.lock:
            if self.config is None:
                return
            self.delta.add(**changes)
        self.wakeup.set()

    def health(self):
        """Return (ok, message). Checks protocol compatibility with the server."""
        cfg = self.config
        if cfg is None:
            return False, "not configured"
        try:
            status, body = self.http.request("GET", cfg[0] + "/api/v2/health", None, {}, 10)
        except Exception as exc:  # network
            return False, f"cannot reach server ({exc})"
        if status != 200 or not body:
            return False, f"server answered {status}"
        if body.get("protocol") != PROTOCOL:
            return False, f"server speaks protocol {body.get('protocol')}, plugin speaks {PROTOCOL}: update the plugin"
        return True, "ok"

    # -------------------------------------------------------------- worker

    def _run(self):
        while True:
            self.wakeup.wait()
            self.sleep(self.debounce)  # coalesce bursts (LAPS_SAVE + HEAT_ALTER + ...)
            self.wakeup.clear()
            while self.step():
                pass

    def step(self):
        """Send one pending unit of work. Returns True if more work should be attempted now."""
        with self.lock:
            cfg, blocked = self.config, self.blocked
            if cfg is None or blocked:
                return False
            if self.need_snapshot:
                self.need_snapshot = False
                self.delta = Delta()  # the snapshot covers everything pending
                kind, delta = "snapshot", None
            elif not self.delta.is_empty():
                kind, delta = "delta", self.delta
                self.delta = Delta()
            else:
                return False

        if kind == "snapshot":
            try:
                payload = self.build_snapshot()
            except Exception:
                logger.exception("GFPV Link: building snapshot failed")
                self.on_status("error", "GFPV Link: could not read RotorHazard data, see log")
                return False
            method, path = "PUT", "/snapshot"
        else:
            payload = delta.to_payload()
            method, path = "POST", "/delta"
        payload = {"protocol": PROTOCOL, "plugin_version": self.plugin_version, **payload}
        url = f"{cfg[0]}/api/v2/events/{cfg[1]}{path}"
        headers = {"Authorization": f"Bearer {cfg[2]}"}

        try:
            status, body = self.http.request(method, url, payload, headers, 20)
        except Exception as exc:
            status, body = None, {"message": str(exc)}

        if status == 200:
            if self.backoff:
                self.on_status("info", "GFPV Link: connection restored")
            self.backoff = 0
            logger.info("GFPV Link: %s sent (revision %s)", kind, (body or {}).get("revision"))
            return True

        message = (body or {}).get("message") or ""
        if status in (401, 404, 423):
            reason = {401: "push token rejected", 404: "unknown event ID", 423: "event is locked"}[status]
            with self.lock:
                self.blocked = reason
            logger.warning("GFPV Link: %s, syncing stopped until settings change", reason)
            self.on_status("error", f"GFPV Link: {reason}. Check Settings > GFPV Link.")
            return False
        if status in (400, 413, 422):
            logger.error("GFPV Link: server rejected %s (%s): %s", kind, status, message)
            if kind == "delta":
                self.request_snapshot()
                return True
            self.on_status("error", f"GFPV Link: server rejected the data ({message}). Please report this.")
            return False

        # Network error or 5xx: put the work back and retry later.
        with self.lock:
            if kind == "snapshot":
                self.need_snapshot = True
            elif not self.need_snapshot:
                # Changes queued meanwhile are newer than the failed delta: they win.
                self.delta.merge(delta)
        self.backoff = min(60, max(2, self.backoff * 2))
        if self.backoff >= 8:
            self.on_status("warning", f"GFPV Link: server unreachable, retrying in {self.backoff}s")
        logger.warning("GFPV Link: send failed (%s %s), retry in %ss", status, message, self.backoff)
        self.sleep(self.backoff)
        return True
