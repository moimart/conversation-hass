"""Alarms: clock-time alarms (one-off or repeating) that ring on every device or
only on the ones asked for.

Unlike timers (timers.py, in memory, a duration from now), alarms are set for a
time of day, are kept in runtime/alarms.json (they survive restarts) and carry
their targets:

    targets == []           everywhere: the hub, every satellite, every extra kiosk
    "hub"                   the main kiosk
    "kiosk:<id>"            an extra kiosk
    "dev:<public_id>"       a paired device (phone, tablet, watch, PAL Round)

A ringing alarm beeps and says its line on its devices every RING_EVERY_S until
someone stops or snoozes it (a voice command, the Stop / Snooze buttons the
screens show, a button press on a PAL Round), and gives up after RING_FOR_S.
Devices whose app is closed get a push notification on the first ring, and
only the targeted ones.

Messages to the screens: {"type": "alarm_ringing", "alarm_id", "label", "time",
"snooze_min"} and {"type": "alarm_stopped", "alarm_id"}; screens answer with
{"type": "alarm_stop", "alarm_id", "action": "stop" | "snooze"}.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta

log = logging.getLogger("hal.alarms")

RING_EVERY_S = 60
RING_FOR_S = 5 * 60
SNOOZE_MIN = 9
MAX_ALARMS = 50
DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_MANAGER: "AlarmManager | None" = None   # the running one (intent hints ask it)


def default_path() -> str:
    base = os.environ.get("HAL_RUNTIME_DIR") or os.path.join(os.path.dirname(__file__), "..", "runtime")
    return os.path.join(base, "alarms.json")


def ringing_now() -> bool:
    return bool(_MANAGER and _MANAGER.ringing)


# ---- parsing (shared with the tools) -------------------------------------------------

_TIME_RE = re.compile(r"^\s*(\d{1,2})(?:[:.h](\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?\s*$", re.I)


def parse_time(s: str) -> str | None:
    """"7", "7:30", "07.30", "7am", "7:30 pm", "19:00" -> "HH:MM" (None if not a time)."""
    m = _TIME_RE.match(str(s or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower().replace(".", "")
    if ampm:
        if not 1 <= h <= 12:
            return None
        h = (h % 12) + (12 if ampm == "pm" else 0)
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return f"{h:02d}:{mi:02d}"


def parse_days(s) -> list[int] | None:
    """"daily" / "every day", "weekdays", "weekends", or day names ("monday,
    friday", "mon wed") -> sorted weekday numbers (0 = Monday). None = not a
    repeat ("", "once", "none")."""
    if isinstance(s, list):
        s = " ".join(str(x) for x in s)
    t = str(s or "").strip().lower()
    if t in ("", "once", "none", "no", "never", "one-off", "one off"):
        return None
    if t in ("daily", "every day", "everyday", "all", "each day"):
        return list(range(7))
    if t in ("weekdays", "workdays", "every weekday", "monday to friday", "mon-fri"):
        return [0, 1, 2, 3, 4]
    if t in ("weekends", "weekend", "every weekend", "saturday and sunday"):
        return [5, 6]
    days = set()
    for w in re.findall(r"[a-z]+", t):
        for i, name in enumerate(DAY_NAMES):
            if len(w) >= 2 and name.startswith(w[:3] if len(w) >= 3 else w):
                days.add(i)
    return sorted(days) or None


def parse_date(s, today: date) -> date | None:
    """"today", "tomorrow", "2026-12-24", "24.12.", a weekday name (the next one)."""
    t = str(s or "").strip().lower()
    if not t:
        return None
    if t == "today":
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    try:
        return date.fromisoformat(t)
    except ValueError:
        pass
    m = re.match(r"^(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\.?$", t)
    if m:
        y = int(m.group(3)) if m.group(3) else today.year
        y = y + 2000 if y < 100 else y
        try:
            d = date(y, int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
        if not m.group(3) and d < today:
            d = date(y + 1, d.month, d.day)
        return d
    for i, name in enumerate(DAY_NAMES):
        if t.startswith(name[:3]):
            return today + timedelta(days=(i - today.weekday()) % 7 or 7)
    return None


def days_text(days: list[int]) -> str:
    if days == list(range(7)):
        return "every day"
    if days == [0, 1, 2, 3, 4]:
        return "weekdays"
    if days == [5, 6]:
        return "weekends"
    return ", ".join(DAY_NAMES[d].capitalize() for d in days)


# ---- the store -------------------------------------------------------------------------

@dataclass
class Alarm:
    id: str
    time: str                       # "HH:MM"
    date: str = ""                  # one-off: "YYYY-MM-DD"; "" for repeating
    days: list = field(default_factory=list)   # repeating: weekdays (0 = Monday)
    label: str = ""
    targets: list = field(default_factory=list)  # [] = everywhere
    target_names: list = field(default_factory=list)
    created_by: str = ""
    created_at: float = 0.0
    skip: str = ""                  # repeating: "YYYY-MM-DD" of one skipped day
    last_fired: str = ""            # "YYYY-MM-DD HH:MM" (never twice for the same minute)
    snooze_at: float = 0.0          # a snoozed ring: epoch seconds (one-off)

    def next_fire(self, now: datetime) -> datetime | None:
        """The next time it rings, strictly after `now` minus one minute (so the
        current minute still counts until it has fired)."""
        if self.snooze_at:
            return datetime.fromtimestamp(self.snooze_at)
        h, m = (int(x) for x in self.time.split(":"))
        floor = now.replace(second=0, microsecond=0)
        if self.date:
            d = date.fromisoformat(self.date)
            at = datetime(d.year, d.month, d.day, h, m)
            return at if at >= floor else None
        for k in range(8):
            d = (now + timedelta(days=k)).date()
            if d.weekday() not in self.days or d.isoformat() == self.skip:
                continue
            at = datetime(d.year, d.month, d.day, h, m)
            if at >= floor:
                return at
        return None

    def when_text(self, now: datetime) -> str:
        if self.snooze_at:
            return "snoozed until " + datetime.fromtimestamp(self.snooze_at).strftime("%H:%M")
        if self.days:
            s = f"{days_text(self.days)} at {self.time}"
            if self.skip:
                s += f" (skipping {date.fromisoformat(self.skip).strftime('%a %d %b')})"
            return s
        d = date.fromisoformat(self.date)
        today = now.date()
        day = "today" if d == today else "tomorrow" if d == today + timedelta(days=1) \
            else d.strftime("%A %d %B")
        return f"{day} at {self.time}"

    def where_text(self) -> str:
        return "everywhere" if not self.targets else ", ".join(self.target_names or self.targets)


@dataclass
class Ringing:
    alarm: Alarm
    started: float
    task: asyncio.Task | None = None


class AlarmStore:
    def __init__(self, path: str | None = None):
        self.path = path or default_path()
        self.alarms: dict[str, Alarm] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path) as f:
                raw = json.load(f)
        except FileNotFoundError:
            return
        except Exception as e:
            log.warning(f"alarms: can't read {self.path}: {e}")
            return
        for a in raw.get("alarms", []):
            try:
                al = Alarm(**{k: v for k, v in a.items() if k in Alarm.__dataclass_fields__})
                self.alarms[al.id] = al
            except Exception:
                log.warning(f"alarms: skipping a bad entry {a!r}")

    def save(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(self.path)), prefix=".alarms.")
        with os.fdopen(fd, "w") as f:
            json.dump({"alarms": [asdict(a) for a in self.alarms.values()]}, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def ordered(self, now: datetime) -> list[Alarm]:
        far = now + timedelta(days=3650)
        return sorted(self.alarms.values(), key=lambda a: a.next_fire(now) or far)


# ---- the manager ---------------------------------------------------------------------

class AlarmManager:
    """Owns the store, the 1 s scheduler and the ringing alarms."""

    def __init__(self, state, path: str | None = None, clock=datetime.now):
        global _MANAGER
        self.state = state
        self.store = AlarmStore(path)
        self.clock = clock
        self.ringing: dict[str, Ringing] = {}
        self._task: asyncio.Task | None = None
        _MANAGER = self

    # -- editing --
    def add(self, *, time_hhmm: str, on: date | None = None, days: list[int] | None = None,
            label: str = "", targets: list | None = None, target_names: list | None = None,
            created_by: str = "") -> Alarm:
        if len(self.store.alarms) >= MAX_ALARMS:
            raise ValueError(f"There are already {MAX_ALARMS} alarms. Remove some first.")
        now = self.clock()
        a = Alarm(id="a" + secrets.token_hex(3), time=time_hhmm, label=" ".join(str(label or "").split())[:80],
                  targets=list(targets or []), target_names=list(target_names or []),
                  created_by=created_by, created_at=time.time())
        if days:
            a.days = sorted(set(days))
        else:
            h, m = (int(x) for x in time_hhmm.split(":"))
            d = on or now.date()
            if not on and datetime(d.year, d.month, d.day, h, m) <= now:
                d = d + timedelta(days=1)          # "7:30" said at 8:00 -> tomorrow
            if datetime(d.year, d.month, d.day, h, m) <= now:
                raise ValueError("That time has already passed.")
            a.date = d.isoformat()
        self.store.alarms[a.id] = a
        self.store.save()
        log.info(f"alarm set: {a.when_text(now)} {a.label!r} -> {a.where_text()}")
        return a

    def remove(self, alarm_id: str) -> bool:
        a = self.store.alarms.pop(alarm_id, None)
        if a:
            self.store.save()
        return a is not None

    def skip_next(self, alarm_id: str) -> Alarm | None:
        a = self.store.alarms.get(alarm_id)
        if a is None or not a.days:
            return None
        nxt = a.next_fire(self.clock())
        if nxt:
            a.skip = nxt.date().isoformat()
            self.store.save()
        return a

    def find(self, words: str) -> list[Alarm]:
        """Alarms matching an id, a time ("7:30"), a label or a day name."""
        w = str(words or "").strip().lower()
        if not w:
            return []
        now = self.clock()
        if w in self.store.alarms:
            return [self.store.alarms[w]]
        t = parse_time(w)
        out = []
        for a in self.store.ordered(now):
            hay = f"{a.label} {a.when_text(now)} {a.where_text()}".lower()
            if (t and a.time == t) or (not t and w in hay):
                out.append(a)
        return out

    # -- scheduler --
    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as e:
                log.warning(f"alarm scheduler: {e}", exc_info=True)
            await asyncio.sleep(1.0)

    async def tick(self) -> None:
        now = self.clock()
        changed = False
        for a in list(self.store.alarms.values()):
            at = a.next_fire(now)
            if a.date and at is None and not a.snooze_at:
                self.store.alarms.pop(a.id, None)      # a one-off whose time went by (server was down)
                changed = True
                continue
            if at is None or at > now:
                continue
            key = at.strftime("%Y-%m-%d %H:%M:%S") if a.snooze_at else at.strftime("%Y-%m-%d %H:%M")
            if a.last_fired == key:
                continue
            if (now - at).total_seconds() > 120:       # missed by more than 2 min: don't ring late
                a.last_fired = key
                changed = True
                if a.date or a.snooze_at:
                    self.store.alarms.pop(a.id, None)
                continue
            a.last_fired = key
            if a.skip and a.skip <= now.date().isoformat():
                a.skip = ""
            ring_copy = Alarm(**asdict(a))
            if a.date or a.snooze_at:
                self.store.alarms.pop(a.id, None)
            changed = True
            await self.ring(ring_copy)
        if changed:
            self.store.save()

    # -- ringing --
    async def ring(self, alarm: Alarm) -> None:
        old = self.ringing.pop(alarm.id, None)
        if old and old.task:
            old.task.cancel()
        r = Ringing(alarm=alarm, started=time.monotonic())
        self.ringing[alarm.id] = r
        r.task = asyncio.create_task(self._ring_loop(r))

    async def _ring_loop(self, r: Ringing) -> None:
        first = True
        try:
            while time.monotonic() - r.started < RING_FOR_S:
                await deliver(self.state, r.alarm, first=first)
                first = False
                await asyncio.sleep(RING_EVERY_S)
            log.info(f"alarm {r.alarm.id} rang out unanswered")
        except asyncio.CancelledError:
            return
        if self.ringing.get(r.alarm.id) is r:
            self.ringing.pop(r.alarm.id, None)
            await announce_stopped(self.state, r.alarm)

    async def stop(self, alarm_id: str | None = None, snooze_min: int = 0) -> list[Alarm]:
        """Stop (or snooze) one ringing alarm, or all of them. Returns them."""
        ids = [alarm_id] if alarm_id and alarm_id in self.ringing else list(self.ringing) if not alarm_id else []
        stopped = []
        for i in ids:
            r = self.ringing.pop(i, None)
            if r is None:
                continue
            if r.task:
                r.task.cancel()
            stopped.append(r.alarm)
            await announce_stopped(self.state, r.alarm)
            if snooze_min > 0:
                s = Alarm(**asdict(r.alarm))
                s.id = "a" + secrets.token_hex(3)
                s.date, s.days, s.skip, s.last_fired = "", [], "", ""
                s.snooze_at = time.time() + snooze_min * 60
                self.store.alarms[s.id] = s
        if stopped and snooze_min > 0:
            self.store.save()
        return stopped


# ---- delivery ---------------------------------------------------------------------------

def resolve_targets(state, alarm: Alarm) -> tuple[bool, set, set]:
    """(hub, device tokens, extra-kiosk origins) for an alarm; [] = everywhere."""
    if not alarm.targets:
        return True, set(getattr(state, "satellite_ws", {}) or {}), {"*"}
    pairing = getattr(state, "pairing", None)
    hub, toks, kio = False, set(), set()
    for t in alarm.targets:
        if t == "hub":
            hub = True
        elif t.startswith("kiosk:"):
            kio.add(t)
        elif t.startswith("dev:") and pairing is not None:
            tok = pairing.token_for_public_id(t[4:])
            if tok:
                toks.add(tok)
    return hub, toks, kio


def ring_text(alarm: Alarm) -> str:
    return f"Alarm: {alarm.label}." if alarm.label else f"It's {alarm.time}. Your alarm."


async def _send_screens(state, alarm: Alarm, msg: dict) -> None:
    from .main import _push_to_rpi, broadcast_to_ui, send_to_device
    from . import kiosks
    hub, toks, kio = resolve_targets(state, alarm)
    if hub:
        try:
            await _push_to_rpi(state, msg)
            await broadcast_to_ui(state, msg)
        except Exception:
            pass
    for tok in toks:
        await send_to_device(state, tok, msg)
    if "*" in kio:
        await kiosks.broadcast(state, msg)
    else:
        for k in kio:
            await kiosks.send(state, kiosks.id_of(k), msg)


async def deliver(state, alarm: Alarm, first: bool) -> None:
    """One ring: the Stop / Snooze screen, the beeps + the line, on its devices;
    on the first ring also the activity log and a push to its closed apps."""
    from .main import announce_on_hub, push_announcement, speak_to_satellites
    text = ring_text(alarm)
    await _send_screens(state, alarm, {"type": "alarm_ringing", "alarm_id": alarm.id,
                                       "label": alarm.label, "time": alarm.time,
                                       "snooze_min": SNOOZE_MIN})
    audio = None
    if getattr(state, "tts_engine", None):
        try:
            audio = await state.tts_engine.synthesize(text)
        except Exception as e:
            log.warning(f"alarm TTS failed: {e}")
    try:
        from .alarm import prepend_alarm
        audio = prepend_alarm(audio)
    except Exception as e:
        log.warning(f"alarm beeps failed: {e}")
    hub, toks, kio = resolve_targets(state, alarm)
    if hub:
        await announce_on_hub(state, text, audio)
    only = None if not alarm.targets else (toks | kio)
    await speak_to_satellites(state, text, audio, alarm=True, only=only)
    if first:
        logger = getattr(state, "conversation_event_logger", None)
        if logger:
            try:
                await logger("announcement", text, source="alarm")
            except Exception:
                pass
        await push_announcement(state, text, kind="timer",
                                tokens=None if not alarm.targets else sorted(toks))
    log.info(f"alarm {alarm.id} ringing -> {alarm.where_text()}")


async def announce_stopped(state, alarm: Alarm) -> None:
    await _send_screens(state, alarm, {"type": "alarm_stopped", "alarm_id": alarm.id})
