"""Decide when the next unattended batch runs, and which pack it uses.

Everything else in this package waits to be asked. This is the part that is
not asked: it holds a cadence, a rotation and enough persisted state that a
restart neither fires a batch twice nor loses the day's slot.

Why a module and not a cron line. The repo already ships a systemd/cron timer
(deploy/install-timer.sh) and it renders perfectly well — into a folder on the
server. Nobody watches a folder on a server. The whole point of the unattended
mode is that the video arrives on a phone, and the only process holding a
Telegram client, a delete-after-send decision and a one-at-a-time render queue
is the bot. So the cadence lives in the bot, and this is the part of it that
can be reasoned about and tested without a network.

THE CADENCE, and why this number.

Two renders a day, twelve hours apart, rotating across four horror packs: two
narrated in Portuguese and two in English. That gives each of the two
language channels one video per day, and gives each individual pack a fresh
subject every second day.

Seven posts per week per channel is a deliberate choice, and the honest
argument for it is narrower than it first looks.

Buffer's analysis of 11.4M TikTok posts across 150k accounts reports three
bands against posting once a week: 2-5 posts gives up to +17% views per
post, 6-10 up to +29%, and 11+ up to +34%. So more is monotonically better
by that measure, and 11+ is the top band --- but the same study's median
tells the real story. Median views per post are 489, 506, 487 and 459 across
those bands: flat, then falling. The lift is not the typical video doing
better, it is a wider spread with more chances of a breakout. Buffer's own
recommendation is 2-5 per week, as the most efficient gain per extra post.

So this cadence is NOT "the frequency the data says is best". It is a bet
that costs almost nothing: the machine is idle anyway, so two renders a day
buys more chances at a breakout than five a week would, and the typical
video performs about the same either way. Anyone who would rather spend less
machine time, or has less subject matter, loses very little by halving it.

What genuinely bounds it:

- Guidance for Shorts clusters at 3-5 per week. One per day per channel is
  above that and still nowhere near the volume that reads as automated
  flooding on a young faceless channel.
- A render takes roughly twenty minutes and saturates most of two cores
  (docs/HOSPEDAGEM.md). Two a day is about forty-five minutes of real work,
  which a free-tier box absorbs overnight without ever competing with
  anything the owner is doing.
- Subject exhaustion is the quiet failure mode, and it is the one that
  actually binds. Each pack is asked for a new subject every 48 hours and
  plan.py refuses the last 60, so the model has room --- but it is finite,
  and a faster cadence spends it faster.

MIN_INTERVAL_HOURS is the floor, and it is a measured one: two renders closer
together than four hours start queuing behind each other, and the chat ends up
reporting a batch that has not begun.
"""

from __future__ import annotations

import html
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from loguru import logger

STORAGE_DIR = Path(__file__).resolve().parent.parent / "storage" / "growth"
STATE_PATH = STORAGE_DIR / "schedule.json"

# Twelve hours apart, so the two slots land in different halves of the day and
# a machine that was off for one of them still makes the other.
DEFAULT_INTERVAL_HOURS = 12.0
# One hour, which is what the MACHINE allows: a 21-scene render measures
# ~20-22 min on four cores and about +44% on two (docs/HOSPEDAGEM.md), so it
# fits inside an hour even on a free-tier box. Anything shorter means the
# render is still going when the next slot falls due, the tick skips it, and
# the cadence silently degenerates into rendering back to back forever --- the
# owner would ask for 48 videos a day and get however many fit, with the CPU
# pinned around the clock.
#
# It used to be four hours, which conflated the machine's limit with an
# editorial one. The editorial limit is real but it is not the same number and
# it is not this module's to enforce: below SUSTAINABLE_INTERVAL_HOURS the bot
# says what it costs and then does as it is told.
MIN_INTERVAL_HOURS = 1.0

# Below this the cadence runs faster than the content behind it can keep up.
# Not enforced --- warned about. The arithmetic, at one video an hour:
#
#   24 videos/day over 4 packs is 6/day for each, so a pack burns the 60
#   subjects plan.py refuses in ten days, and its whole seed x angle space
#   (64 to 108 combinations) in eleven to eighteen. After that the model is
#   retelling the same shapes under new titles, which the normalised-text
#   dedupe does not catch.
#
# Plus Buffer's median views per post FALL as cadence rises (489, 506, 487,
# 459 across their bands), and TikTok itself caps an account at 15 posts a day.
SUSTAINABLE_INTERVAL_HOURS = 4.0
MAX_INTERVAL_HOURS = 168.0

# The ORDER carries as much weight as the contents, and it is the one thing
# here that is easy to get wrong: language must alternate on consecutive slots,
# not on consecutive pairs. Grouping the two Portuguese packs together would
# post twice to one channel on Monday and nothing to it on Tuesday, which is
# the burst-then-dormant pattern the cadence exists to avoid. Alternating
# gives each channel exactly one video per day and each pack a fresh subject
# every second day.
HORROR_ROTATION: tuple[str, ...] = (
    "ghost-stories-pt",
    "ghost-stories",
    "folk-horror-pt",
    "folk-horror",
)

# One video per slot. A batch of three would post three videos to one channel
# in one day and nothing the next, which is the pattern to avoid.
VIDEOS_PER_SLOT = 1

# Consecutive failed batches before the schedule pauses itself. A render costs
# twenty minutes; a wrong key costs twenty minutes twice a day, forever, and
# the only person who would notice is the one the schedule exists to spare.
AUTO_PAUSE_FAILURES = 3

# A missed slot is made up once, never queued. A machine that was off for
# three days owes one video, not six: the backlog would post six times in two
# hours, which is the only way this feature could actively hurt a channel.
MAX_CATCH_UP_SLOTS = 1

# Read the same way bot.py reads delete_after_send, so a hand-written "false"
# in either file means the same thing.
_FALSE_WORDS = frozenset({"0", "false", "no", "off", "nao", "não", ""})


@dataclass(frozen=True)
class Slot:
    """One scheduled batch, already claimed."""

    niche_id: str
    position: int
    count: int = VIDEOS_PER_SLOT


class Schedule:
    """The cadence, its rotation, and the state that survives a restart.

    Thread-safe: the scheduler thread claims slots while the poll loop reads
    and edits settings from chat commands.
    """

    def __init__(
        self,
        *,
        rotation: Sequence[str] = HORROR_ROTATION,
        state_path: Path = STATE_PATH,
        now: Callable[[], float] = time.time,
        available: Callable[[], set[str]] | None = None,
        default_chat_id: int = 0,
        default_enabled: bool = True,
    ):
        self._rotation = tuple(rotation) or HORROR_ROTATION
        self._path = Path(state_path)
        self._now = now
        # Injected so the rotation can be tested without niche files, and so a
        # pack that is not on this server is skipped rather than failing a slot.
        self._available = available or _installed_packs
        self._lock = threading.RLock()
        self._default_enabled = bool(default_enabled)
        self._state = self._load(default_chat_id)
        # mtime of the state as loaded, so _reload_if_changed can tell a
        # claim by another process from this instance's own writes.
        self._loaded_at = 0.0

    # -- persistence -------------------------------------------------------

    def _defaults(self, chat_id: int) -> dict[str, Any]:
        # Enabled by default: the feature is "videos arrive without being
        # asked for", and a default of off would mean they do not.
        return {
            # On unless config.toml says otherwise. The feature is "videos
            # arrive without being asked for", and a default of off would mean
            # they do not -- but there has to be a way to say no from the
            # server, not only from the chat, or a box restarted to pick up a
            # config fix starts a twenty-minute render two minutes later.
            "enabled": self._default_enabled,
            "interval_hours": DEFAULT_INTERVAL_HOURS,
            "position": 0,
            "last_run": 0.0,
            "last_niche": "",
            "chat_id": int(chat_id),
            "failures": 0,
            "paused_reason": "",
        }

    def _load(self, default_chat_id: int) -> dict[str, Any]:
        state = self._defaults(default_chat_id)
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return state
        except Exception as exc:
            # A blanket catch, and it is the right shape here. This runs in
            # __init__, which the bot calls before it starts polling, so
            # anything that escapes kills the process at startup --- and the
            # service is Restart=always with no rate limit, so the box
            # restarts it every ten seconds forever while the channel goes
            # quiet and systemd never reports a failure.
            #
            # The narrow version missed three real inputs: UnicodeDecodeError
            # from a file re-saved by an ANSI-default editor (and the paused
            # reason this module writes contains an accent, so opening the
            # file to flip `enabled` is enough to cause it), ValueError from
            # json's own limit on huge integer literals, and RecursionError
            # from deeply nested JSON.
            #
            # Losing the position costs one repeated pack. Refusing to start
            # costs every video until someone notices.
            logger.warning(f"ignoring unreadable schedule state {self._path}: {exc}")
            return state
        if not isinstance(raw, dict):
            logger.warning(f"ignoring schedule state {self._path}: not an object")
            return state
        for key, fallback in state.items():
            state[key] = _coerce(raw.get(key, fallback), fallback)
        # A stored chat id wins, but a state file written before anyone had
        # messaged the bot carries a zero, and then nothing could be delivered.
        if not state["chat_id"]:
            state["chat_id"] = int(default_chat_id)
        state["interval_hours"] = _clamp_interval(state["interval_hours"])
        return state

    def _save(self) -> None:
        """Write the state, atomically. Never raises: a disk that cannot hold
        the position must cost the rotation, not the renders."""
        temp = self._path.with_suffix(".json.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # allow_nan=False: json.dumps happily writes bare NaN and Infinity,
            # which no strict JSON reader accepts. Better to fail the save and
            # keep the last good file than to write one nothing can read.
            payload = json.dumps(
                self._state, indent=2, ensure_ascii=False, allow_nan=False
            )
            with temp.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                # Without this the rename can land ahead of the data on a box
                # that loses power, leaving a zero-length state file: the
                # rotation resets and a batch fires at the next tick, which is
                # the double-fire this module promises not to do.
                os.fsync(handle.fileno())
            os.replace(temp, self._path)
            # Our own write must not look like somebody else's.
            try:
                self._loaded_at = self._path.stat().st_mtime
            except OSError:
                pass
        except (OSError, ValueError) as exc:
            logger.warning(f"could not save schedule state: {exc}")
            # The temp file is already written when os.replace is what failed,
            # and it accumulated one copy per save.
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    @contextmanager
    def _across_processes(self):
        """Hold an exclusive lock on a sibling of the state file, if possible.

        Degrades to doing nothing rather than failing. flock is unavailable on
        Windows and unreliable on some network filesystems, and the cost of
        going without is one duplicated video; the cost of raising here would
        be no videos at all. A lock file of its own, not the state file,
        because os.replace swaps that file out from under any handle on it.
        """
        handle = None
        try:
            import fcntl

            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self._path.with_suffix(".lock"), "a+")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except Exception as exc:  # no fcntl, no disk, a filesystem without it
            logger.debug(f"claiming without a cross-process lock: {exc}")
            if handle is not None:
                handle.close()
                handle = None
        try:
            yield
        finally:
            if handle is not None:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()

    def _reload_if_changed(self) -> None:
        """Pick up a claim another process made since this one started.

        Only the fields a claim moves, and only when the file is newer than
        what is held: the chat's own settings (the interval, the chat id)
        belong to this process and must not be clobbered by a stale file.
        """
        try:
            stamp = self._path.stat().st_mtime
        except OSError:
            return
        if stamp <= self._loaded_at:
            return
        fresh = self._load(int(self._state["chat_id"]))
        for key in ("position", "last_run", "last_niche"):
            self._state[key] = fresh[key]
        self._loaded_at = stamp

    # -- settings ----------------------------------------------------------

    @property
    def enabled(self) -> bool:
        with self._lock:
            return bool(self._state["enabled"])

    @property
    def interval_hours(self) -> float:
        with self._lock:
            return float(self._state["interval_hours"])

    @property
    def chat_id(self) -> int:
        with self._lock:
            return int(self._state["chat_id"])

    @property
    def paused_reason(self) -> str:
        with self._lock:
            return str(self._state["paused_reason"])

    def adopt_chat(self, chat_id: int) -> None:
        """Remember where to deliver, the first time anyone talks to the bot.

        Without this the schedule has nowhere to send an unattended batch on a
        server where the owner's id was never written into config.toml.
        """
        if not chat_id:
            return
        with self._lock:
            if int(self._state["chat_id"]) == int(chat_id):
                return
            self._state["chat_id"] = int(chat_id)
            self._save()

    def enable(self, chat_id: int = 0, interval_hours: float | None = None) -> None:
        with self._lock:
            self._state["enabled"] = True
            # Enabling by hand is also the answer to an auto-pause, so it
            # clears the failure counter: otherwise one more failure would
            # pause it again immediately.
            self._state["failures"] = 0
            self._state["paused_reason"] = ""
            if chat_id:
                self._state["chat_id"] = int(chat_id)
            if interval_hours is not None:
                self._state["interval_hours"] = _clamp_interval(interval_hours)
            # Count the interval from now, so turning it on does not fire a
            # batch in the same second as the command.
            self._state["last_run"] = self._now()
            self._save()

    def disable(self, reason: str = "") -> None:
        with self._lock:
            self._state["enabled"] = False
            self._state["paused_reason"] = reason
            self._save()

    def set_interval(self, hours: float) -> float:
        """Change the cadence. Returns the value actually stored, which may be
        clamped: the caller tells the chat what it got, not what it asked for."""
        with self._lock:
            self._state["interval_hours"] = _clamp_interval(hours)
            self._save()
            return float(self._state["interval_hours"])

    # -- the cadence -------------------------------------------------------

    def _packs(self) -> list[str]:
        """The rotation, less any pack this server does not have.

        A pack can be missing on a machine that has not pulled yet. Skipping it
        keeps the cadence; failing the slot would stop the channel.
        """
        try:
            installed = self._available()
        except Exception as exc:  # a broken niche dir must not stop the cadence
            logger.warning(f"could not list installed packs: {exc}")
            return list(self._rotation)
        packs = [pack for pack in self._rotation if pack in installed]
        return packs or list(self._rotation)

    def seconds_until_next(self) -> float:
        """Seconds until the next slot, negative when one is overdue."""
        with self._lock:
            interval = float(self._state["interval_hours"]) * 3600
            last = float(self._state["last_run"])
        # A state file with no run yet is due at once: the first video should
        # not wait half a day after the bot is first started.
        if last <= 0:
            return 0.0
        return _not_in_the_future(last, self._now()) + interval - self._now()

    def next_niche(self) -> str:
        # Listed BEFORE the position is read, and both inside one pass, so the
        # answer cannot be assembled from a pack list taken at one moment and
        # a position taken at another. Read the other way round, this promised
        # one pack while the claim that followed took a different one.
        packs = self._packs()
        with self._lock:
            position = int(self._state["position"])
        return packs[position % len(packs)]

    def claim(self) -> Slot | None:
        """Take the current slot if one is due, or return None.

        Claiming advances the rotation and resets the clock in the same locked
        step, so two ticks cannot start the same slot twice, and a render that
        fails does not pin the rotation to the pack that failed.

        The lock is per-instance, so it says nothing about a SECOND PROCESS.
        Two bots over one state file -- a systemd restart overlapping, or
        someone running `python -m growth bot` beside the service -- both read
        the state at construction and both claimed the same slot. The file
        lock below is what makes that not happen; see _across_processes.
        """
        packs = self._packs()
        with self._across_processes(), self._lock:
            # Re-read inside the file lock. The state in memory is from
            # __init__, so another process that claimed since then is
            # invisible without this -- and the whole point of the lock is to
            # see its write.
            self._reload_if_changed()
            if not self._state["enabled"]:
                return None
            interval = float(self._state["interval_hours"]) * 3600
            moment = self._now()
            last = _not_in_the_future(float(self._state["last_run"]), moment)
            if last > 0 and moment < last + interval:
                return None
            position = int(self._state["position"]) % len(packs)
            slot = Slot(niche_id=packs[position], position=position)
            # How much of a missed stretch this claim forgives. At 1 the stamp
            # becomes now, so a three-day outage owes exactly one video rather
            # than firing its whole backlog in an afternoon.
            #
            # Written in terms of the constant rather than hardcoding `moment`,
            # because the constant read as configuration and was not: setting
            # it to 6 changed nothing at all, and the test asserting its value
            # was pinning a comment.
            # Advance one interval from the previous stamp, but never leave it
            # further behind than MAX_CATCH_UP_SLOTS - 1 intervals: that is
            # what bounds the catch-up. At 1 the floor IS `moment`, so the
            # stamp jumps to now and one video is owed however long the outage
            # was. At 3 it would allow two more claims before catching up.
            floor = moment - max(MAX_CATCH_UP_SLOTS - 1, 0) * interval
            self._state["last_run"] = max(last + interval, floor) if last > 0 else moment
            self._state["last_niche"] = slot.niche_id
            self._state["position"] = (position + 1) % len(packs)
            self._save()
            return slot

    def record(self, succeeded: int) -> str:
        """Note how a scheduled batch ended. Returns a chat line when the
        schedule has just paused itself, and an empty string otherwise.

        Nobody is watching an unattended render, so a configuration that
        cannot produce a video has to say so rather than burn two slots a day
        in silence.
        """
        with self._lock:
            if not self._state["enabled"]:
                # Already off, by hand or by an earlier pause. Without this, a
                # batch still in flight when the owner sent /auto off finished,
                # recorded a failure, and overwrote his reason with "3 lotes
                # seguidos sem vídeo" -- so the bot announced that it had
                # paused itself seconds after he paused it, and /auto
                # misreported why it was off from then on.
                return ""
            if succeeded > 0:
                self._state["failures"] = 0
                self._save()
                return ""
            self._state["failures"] = int(self._state["failures"]) + 1
            failures = int(self._state["failures"])
            if failures < AUTO_PAUSE_FAILURES:
                self._save()
                return ""
            self._state["enabled"] = False
            self._state["paused_reason"] = f"{failures} lotes seguidos sem vídeo"
            self._save()
        return (
            f"⏸ <b>Pausei a produção automática.</b>\n"
            f"Foram {failures} lotes seguidos sem sair nenhum vídeo, e cada um "
            f"gasta uns 20 min de máquina.\n\n"
            f"🩺 Rode <code>/doctor</code> pra ver o que está faltando.\n"
            f"▶️ Depois de arrumar, <code>/auto on</code> religa."
        )

    # -- chat-facing -------------------------------------------------------

    def describe(self) -> str:
        """The schedule as a line for the chat, in the operator's language.

        Every value comes out of ONE lock acquisition. It used to snapshot
        some of them, release, and then call next_niche() and
        seconds_until_next(), which each take the lock again --- so a claim
        landing in either gap produced a reply that named the pack currently
        rendering as the next one, gave the post-claim countdown, and said no
        batch had ever run, all in three consecutive lines.
        """
        packs = self._packs()
        moment = self._now()
        with self._lock:
            enabled = bool(self._state["enabled"])
            interval = float(self._state["interval_hours"])
            reason = str(self._state["paused_reason"])
            last = float(self._state["last_run"])
            failures = int(self._state["failures"])
            position = int(self._state["position"])
        next_pack = packs[position % len(packs)]
        remaining = (
            0.0 if last <= 0 else _not_in_the_future(last, moment) + interval * 3600 - moment
        )
        per_day = 24 / interval if interval else 0
        if not enabled:
            text = "⏸ <b>Produção automática: desligada</b>"
            if reason:
                # Escaped because disable() takes an arbitrary reason and this
                # goes out with parse_mode="HTML": one bare "<" or "&" makes
                # Telegram drop the whole message, so a reason like
                # "falta a chave <OPENAI_API_KEY>" would silently replace the
                # explanation with nothing at all.
                text += f"\n⚠️ motivo: {html.escape(reason)}"
            return text + "\n▶️ <code>/auto on</code> religa."

        lines = [
            "▶️ <b>Produção automática: ligada</b>",
            # Phrased per week below one a day. At the 168h ceiling "~0 por
            # dia" was literally what it printed, and a running schedule that
            # reports zero videos per day reads as broken.
            f"🗓 1 vídeo a cada {_hours(interval)} "
            + (
                f"(~{per_day:.0f} por dia, ~{per_day * 7:.0f} por semana)"
                if per_day >= 1
                else f"(~{per_day * 7:.1f} por semana)".replace(".0 ", " ")
            ),
            f"🎬 próximo pack: <code>{html.escape(next_pack)}</code>",
        ]
        if remaining <= 0:
            lines.append("⏱ próximo lote: agora")
        else:
            lines.append(f"⏱ próximo lote em {_hours(remaining / 3600)}")
        if last <= 0:
            lines.append("📭 nenhum lote automático ainda")
        if failures:
            lines.append(
                f"⚠️ {failures} lote(s) sem vídeo seguidos; "
                f"pauso sozinho em {AUTO_PAUSE_FAILURES}"
            )
        return "\n".join(lines)


def interval_label(hours: float) -> str:
    """An interval as the person wrote it. Sub-hour values read as minutes:
    "0.5h" is a number to decode, "30min" is not."""
    if hours < 1:
        return f"{hours * 60:.0f}min"
    return f"{hours:g}h"


def parse_interval(text: str) -> float | None:
    """An interval as hours, written the way a person writes one.

    Minutes are accepted because the hours-only form could not express "every
    half hour" at all, and that is a thing to be answered rather than
    silently rounded: 30 asked as an hour count is thirty hours.
    """
    raw = text.strip().lower().replace(",", ".")
    scale = 1.0
    for suffix, factor in (("min", 1 / 60), ("m", 1 / 60), ("h", 1.0)):
        if raw.endswith(suffix) and len(raw) > len(suffix):
            raw, scale = raw[: -len(suffix)].strip(), factor
            break
    try:
        value = float(raw)
    except ValueError:
        return None
    # "nan" and "inf" parse as floats and would be clamped to the default
    # without anyone being told the number was nonsense.
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value * scale


def _hours(hours: float) -> str:
    """A duration a person reads without converting it."""
    if hours < 1:
        minutes = hours * 60
        # Rounded up, never down to zero while there is still time to wait:
        # "faltam 0 min" followed by half a minute of nothing reads as stuck.
        # And 59.6 minutes rounded to "60 min" was a unit that does not exist.
        if minutes >= 59.5:
            return "1h"
        return f"{max(round(minutes), 1):.0f} min"
    if hours < 48:
        whole = int(hours)
        minutes = round((hours - whole) * 60)
        if minutes >= 60:
            whole, minutes = whole + 1, 0
        return f"{whole}h{minutes:02d}" if minutes else f"{whole}h"
    return f"{hours / 24:.0f} dias"


def _not_in_the_future(last: float, moment: float) -> float:
    """A stamp can only be in the past, whatever the file says.

    `last_run` is persisted wall-clock time, which is the right choice for a
    value that has to survive a reboot --- monotonic time means nothing after
    one. The cost is that the clock can move backwards under it: a VPS with no
    RTC boots with the clock ahead, the bot claims a slot and writes that
    stamp, NTP then corrects backwards, and the stamp is in the future
    permanently. Nothing recovers, nothing reports it, and the chat shows a
    plausible countdown the whole time.

    Clamping makes a backwards step cost at most one extra slot instead of the
    entire skew.
    """
    if last > moment:
        logger.warning(
            f"schedule last_run is {last - moment:.0f}s in the future; "
            "the clock moved backwards, treating it as now"
        )
        return moment
    return last


def _coerce(value: Any, fallback: Any) -> Any:
    """Read one stored value as the type its default is, or give up on it.

    `type(fallback)(value)` was wrong in two directions. `bool("false")` is
    True, so a state file written by hand or by a script that stringifies
    booleans turned the schedule back ON --- the cadence then renders against
    the configuration somebody switched it off for. And `int(float("inf"))`
    raises OverflowError, which is an ArithmeticError rather than a
    ValueError, so it escaped __init__ and stopped the bot starting at all.
    """
    if isinstance(fallback, bool):
        # The same reading of a human-written flag that bot.py uses for
        # delete_after_send, so the two cannot disagree about "false".
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            return value.strip().lower() not in _FALSE_WORDS
        return fallback
    if isinstance(fallback, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            # A bool is an int in Python; an interval of True would clamp to
            # the 4h floor and quietly triple the output.
            return fallback
        try:
            number = float(value)
        except (TypeError, ValueError):
            return fallback
        # NaN and the infinities round-trip through json, and NaN defeats
        # every comparison: the due check `moment < last + interval` is false
        # for it, so a batch fired at startup whatever the interval said.
        if number != number or number in (float("inf"), float("-inf")):
            return fallback
        try:
            return type(fallback)(number)
        except (TypeError, ValueError, OverflowError):
            return fallback
    return type(fallback)(value) if isinstance(value, type(fallback)) else fallback


def _clamp_interval(hours: Any) -> float:
    """Keep the cadence inside the band the renders and the platforms allow."""
    try:
        value = float(hours)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_HOURS
    if value != value or value in (float("inf"), float("-inf")):
        return DEFAULT_INTERVAL_HOURS
    return min(max(value, MIN_INTERVAL_HOURS), MAX_INTERVAL_HOURS)


def _installed_packs() -> set[str]:
    """Pack ids present on this machine, by filename.

    Filenames rather than a full parse: this runs on every claim, and a pack
    whose TOML is broken will fail loudly at plan time with a real message
    instead of being silently dropped from the rotation.
    """
    niches = Path(__file__).resolve().parent.parent / "niches"
    try:
        return {path.stem for path in niches.glob("*.toml")}
    except OSError:
        return set()
