"""The unattended cadence: when a batch fires, which pack it uses, and what
survives a restart.

Nothing here touches the real storage/ or the real niches/. Every Schedule is
built over a throwaway state file with a hand-wound clock and an injected pack
list, because the properties worth protecting are all about time passing, and
real time passes far too slowly to test.
"""

import json
import re
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from growth import schedule as schedule_module
from growth.schedule import (
    AUTO_PAUSE_FAILURES,
    DEFAULT_INTERVAL_HOURS,
    HORROR_ROTATION,
    MAX_CATCH_UP_SLOTS,
    MAX_INTERVAL_HOURS,
    MIN_INTERVAL_HOURS,
    STATE_PATH,
    VIDEOS_PER_SLOT,
    Schedule,
)

HOUR = 3600.0
DEFAULT_INTERVAL = DEFAULT_INTERVAL_HOURS * HOUR

# Taken before any test runs: the real state file belongs to the running bot,
# and a test that reached it would move a live schedule's position.
_REAL_STATE_AT_IMPORT = STATE_PATH.exists()


class Clock:
    """A hand-wound clock, so three days of waiting take no time at all."""

    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _language(pack: str) -> str:
    """The pack id carries its language; the `-pt` suffix is the only marker."""
    return "pt" if pack.endswith("-pt") else "en"


# The tags growth/schedule.py is allowed to emit, so the rest of the text can
# be checked for stray markup. Telegram's HTML mode is strict: one unescaped
# character and the whole message is dropped without an error.
_TAG = re.compile(r"</?(?:b|strong|i|em|u|s|code|pre|blockquote)>")


def _text_outside_tags(markup: str) -> str:
    return _TAG.sub("", markup)


class ScheduleCase(unittest.TestCase):
    """A Schedule over a private temp directory with an injectable clock.

    Each test gets its own directory, so no test can read the state another
    one wrote, and a leaked default would fail loudly rather than quietly
    share the real storage/growth/schedule.json.
    """

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="test-schedule-")
        self.addCleanup(holder.cleanup)
        self.tmp = Path(holder.name)
        self.state_path = self.tmp / "schedule.json"
        self.clock = Clock()

    def _schedule(self, **kwargs) -> Schedule:
        kwargs.setdefault("state_path", self.state_path)
        kwargs.setdefault("now", self.clock)
        # Every pack installed unless a test says otherwise, so the rotation is
        # exercised without reading niches/ from disk.
        kwargs.setdefault("available", lambda: set(HORROR_ROTATION))
        return Schedule(**kwargs)

    def _write_state(self, raw: object) -> None:
        self.state_path.write_text(
            raw if isinstance(raw, str) else json.dumps(raw), encoding="utf-8"
        )

    def _claim_sequence(self, count: int, schedule: Schedule | None = None) -> list[str]:
        """`count` claimed packs in order, one interval apart."""
        schedule = schedule or self._schedule()
        packs = []
        for _ in range(count):
            slot = schedule.claim()
            self.assertIsNotNone(slot, "a slot was due and was not handed out")
            packs.append(slot.niche_id)
            self.clock.advance(schedule.interval_hours * HOUR)
        return packs


class TestTheCadence(ScheduleCase):
    def test_a_fresh_schedule_is_due_at_once(self):
        """The first video must not wait half a day after the bot is first
        started: the owner turns it on and expects to see it work."""
        schedule = self._schedule()
        self.assertEqual(schedule.seconds_until_next(), 0.0)
        self.assertIsNotNone(schedule.claim())

    def test_nothing_is_due_again_until_the_interval_has_passed(self):
        """One second early must still be early. The scheduler ticks far more
        often than it fires, and an off-by-one here is a double post."""
        schedule = self._schedule()
        self.assertIsNotNone(schedule.claim())
        self.clock.advance(DEFAULT_INTERVAL - 1)
        self.assertIsNone(schedule.claim())
        self.clock.advance(1)
        self.assertIsNotNone(schedule.claim())

    def test_the_countdown_tracks_the_interval(self):
        schedule = self._schedule()
        schedule.claim()
        self.assertAlmostEqual(schedule.seconds_until_next(), DEFAULT_INTERVAL, delta=1)
        self.clock.advance(HOUR)
        self.assertAlmostEqual(
            schedule.seconds_until_next(), DEFAULT_INTERVAL - HOUR, delta=1
        )

    def test_the_countdown_goes_negative_when_a_slot_is_overdue(self):
        """The caller reads this number to decide how long to sleep. A clamp at
        zero would hide an outage; a negative number says how late it is."""
        schedule = self._schedule()
        schedule.claim()
        self.clock.advance(DEFAULT_INTERVAL + 2 * HOUR)
        self.assertAlmostEqual(schedule.seconds_until_next(), -2 * HOUR, delta=1)

    def test_a_disabled_schedule_never_yields_a_slot_however_long_it_waits(self):
        """Off means off. A paused schedule that fires anyway after enough time
        would render against the configuration that made someone pause it."""
        schedule = self._schedule()
        schedule.disable("parado pelo dono")
        for _ in range(8):
            self.clock.advance(7 * 24 * HOUR)
            self.assertIsNone(schedule.claim())

    def test_turning_it_on_counts_the_interval_from_now(self):
        """`/auto on` must not fire a batch in the same second as the command;
        the owner is still typing and a render takes twenty minutes."""
        schedule = self._schedule()
        schedule.enable(chat_id=99)
        self.assertIsNone(schedule.claim())
        self.assertAlmostEqual(schedule.seconds_until_next(), DEFAULT_INTERVAL, delta=1)

    def test_a_slot_carries_one_video(self):
        """A batch of three posts three videos to one channel in one day and
        nothing the next, which is the pattern the cadence exists to avoid."""
        slot = self._schedule().claim()
        self.assertEqual(slot.count, VIDEOS_PER_SLOT)
        self.assertEqual(VIDEOS_PER_SLOT, 1)


class TestTheRotation(ScheduleCase):
    def test_consecutive_claims_walk_the_rotation_in_order_and_wrap(self):
        packs = self._claim_sequence(len(HORROR_ROTATION) + 2)
        self.assertEqual(packs[: len(HORROR_ROTATION)], list(HORROR_ROTATION))
        self.assertEqual(packs[len(HORROR_ROTATION) :], list(HORROR_ROTATION[:2]))

    def test_a_full_cycle_uses_every_pack_exactly_once(self):
        """Each pack is asked for a new subject once per cycle. A pack visited
        twice per cycle exhausts its subjects twice as fast."""
        packs = self._claim_sequence(len(HORROR_ROTATION))
        self.assertEqual(sorted(packs), sorted(HORROR_ROTATION))

    def test_next_niche_names_the_pack_the_next_claim_will_take(self):
        """The chat line promises a pack before the batch runs; a promise that
        does not match what is rendered is worse than no promise."""
        schedule = self._schedule()
        for _ in range(len(HORROR_ROTATION) + 1):
            promised = schedule.next_niche()
            self.assertEqual(schedule.claim().niche_id, promised)
            self.clock.advance(DEFAULT_INTERVAL)

    # The two tests below were written against a rotation that shipped as
    # pt, pt, en, en -- which posted twice to one channel on Monday and
    # nothing to it on Tuesday, the exact pattern HORROR_ROTATION's own
    # comment exists to prevent. They were red; the order was interleaved and
    # they are green. They assert the PROPERTY rather than the tuple, so a
    # future reorder that reintroduces it fails here rather than shipping.

    def test_the_rotation_never_puts_two_packs_of_one_language_side_by_side(self):
        """The editorial point of the ORDER, not the contents. Two Portuguese
        slots back to back means the Portuguese channel posts twice in a day
        and the English channel posts nothing, on every other day, forever."""
        languages = [_language(pack) for pack in HORROR_ROTATION]
        # Wrap around: the last slot of a cycle is followed by the first.
        neighbours = list(zip(languages, languages[1:] + languages[:1]))
        for index, (earlier, later) in enumerate(neighbours):
            with self.subTest(position=index):
                self.assertNotEqual(
                    earlier,
                    later,
                    f"{HORROR_ROTATION[index]} is followed by a pack in the "
                    f"same language; the rotation must alternate pt/en",
                )

    def test_each_language_channel_gets_one_video_per_interval_pair(self):
        """What the alternation buys, read off the claimed slots rather than
        off the constant: at two slots a day, every day feeds both channels."""
        packs = self._claim_sequence(2 * len(HORROR_ROTATION))
        for index in range(0, len(packs), 2):
            pair = packs[index : index + 2]
            with self.subTest(day=index // 2):
                self.assertEqual(
                    sorted(_language(pack) for pack in pair),
                    ["en", "pt"],
                    f"{pair} feeds one channel twice and the other not at all",
                )

    def test_a_pack_that_is_not_on_this_machine_is_skipped(self):
        """A box that has not pulled yet is missing a pack file. Skipping it
        keeps the cadence; failing the slot stops the channel instead."""
        missing = HORROR_ROTATION[1]
        installed = set(HORROR_ROTATION) - {missing}
        schedule = self._schedule(available=lambda: installed)
        packs = self._claim_sequence(2 * len(HORROR_ROTATION), schedule)
        self.assertNotIn(missing, packs)
        self.assertEqual(set(packs), installed)

    def test_no_pack_installed_still_yields_a_slot(self):
        """An empty rotation would mean a modulo by zero on every tick, or a
        scheduler that silently never fires. Either is worse than trying a
        pack that plan.py will then report as missing with a real message."""
        schedule = self._schedule(available=set)
        slot = schedule.claim()
        self.assertIsNotNone(slot)
        self.assertIn(slot.niche_id, HORROR_ROTATION)
        self.assertIn(schedule.next_niche(), HORROR_ROTATION)

    def test_a_broken_pack_listing_does_not_stop_the_cadence(self):
        """Listing the packs touches the filesystem on every claim. A disk that
        cannot answer must cost at most a wasted render, not the whole feature."""

        def explode() -> set[str]:
            raise OSError("niches/ is unreadable")

        schedule = self._schedule(available=explode)
        self.assertIsNotNone(schedule.claim())


class TestNoDoubleFireAndNoBacklog(ScheduleCase):
    def test_two_claims_in_the_same_instant_yield_exactly_one_slot(self):
        """This is what stops one scheduler tick overlapping the next. The
        clock has not moved, so the second claim has nothing to take."""
        schedule = self._schedule()
        self.assertIsNotNone(schedule.claim())
        self.assertIsNone(schedule.claim())

    def test_a_machine_that_was_off_for_three_days_owes_one_video(self):
        """MAX_CATCH_UP_SLOTS, and the only way this feature could actively
        hurt a channel: six queued videos posting inside one afternoon reads
        as a bot and is the one pattern every platform guide warns about."""
        self.assertEqual(MAX_CATCH_UP_SLOTS, 1)
        schedule = self._schedule()
        schedule.claim()
        self.clock.advance(3 * 24 * HOUR)
        self.assertIsNotNone(schedule.claim(), "the missed slot is made up once")
        self.assertIsNone(schedule.claim(), "and only once")
        self.clock.advance(DEFAULT_INTERVAL - 1)
        self.assertIsNone(schedule.claim(), "the backlog is dropped, not queued")

    def test_two_processes_over_one_state_file_claim_one_slot_between_them(self):
        """The RLock is per-instance, so it says nothing about a second
        process. Two bots over one state file -- a systemd restart
        overlapping, or someone running `python -m growth bot` beside the
        service -- both read the state at construction and both claimed the
        same slot, then fought over the position."""
        first = self._schedule()
        second = self._schedule()
        claims = [first.claim(), second.claim()]
        self.assertEqual(
            sum(1 for slot in claims if slot is not None),
            1,
            "both processes claimed the same slot",
        )

    def test_a_claim_by_another_process_moves_this_one_along(self):
        """And the rotation does not repeat: the second process has to see the
        first one's claim, or the next video is the pack that just ran."""
        first = self._schedule()
        second = self._schedule()
        taken = first.claim()
        self.assertIsNotNone(taken)
        self.clock.advance(DEFAULT_INTERVAL)
        following = second.claim()
        self.assertIsNotNone(following)
        self.assertNotEqual(following.niche_id, taken.niche_id)

    def test_the_catch_up_cap_is_the_constant_and_not_a_comment(self):
        """The assertion above pins the value; this pins the LINK between the
        value and the behaviour. The constant used to be documentation only --
        setting it to six changed nothing -- so a test asserting it was
        protecting a comment while the real rule lived in a hardcoded line."""
        for cap in (1, 2, 3):
            with self.subTest(cap=cap):
                with unittest.mock.patch.object(
                    schedule_module, "MAX_CATCH_UP_SLOTS", cap
                ):
                    schedule = self._schedule()
                    schedule.claim()
                    self.clock.advance(3 * 24 * HOUR)
                    owed = sum(1 for _ in range(50) if schedule.claim())
                self.assertEqual(owed, cap)

    def test_the_slot_after_an_outage_is_a_full_interval_away(self):
        """The clock restarts from the catch-up, not from the slot that was
        missed, or the next few slots would bunch up behind it."""
        schedule = self._schedule()
        schedule.claim()
        self.clock.advance(3 * 24 * HOUR)
        schedule.claim()
        self.assertAlmostEqual(schedule.seconds_until_next(), DEFAULT_INTERVAL, delta=1)

    def test_claiming_advances_the_rotation_even_when_the_batch_then_fails(self):
        """A pack whose renders keep failing must not pin the rotation to
        itself: that would starve the other three packs indefinitely."""
        schedule = self._schedule()
        first = schedule.claim()
        schedule.record(0)
        self.clock.advance(DEFAULT_INTERVAL)
        second = schedule.claim()
        self.assertNotEqual(second.niche_id, first.niche_id)
        self.assertEqual(second.niche_id, HORROR_ROTATION[1])


class TestFailureHandling(ScheduleCase):
    def test_a_successful_batch_clears_the_failure_counter(self):
        schedule = self._schedule()
        schedule.record(0)
        schedule.record(1)
        self.assertEqual(schedule.describe().count("sem vídeo"), 0)
        self.assertTrue(schedule.enabled)

    def test_three_failed_batches_in_a_row_pause_the_schedule(self):
        """Nobody is watching an unattended render. A wrong key costs twenty
        minutes of machine twice a day, forever, in complete silence."""
        schedule = self._schedule()
        for attempt in range(AUTO_PAUSE_FAILURES - 1):
            with self.subTest(attempt=attempt):
                self.assertEqual(schedule.record(0), "")
                self.assertTrue(schedule.enabled)
        message = schedule.record(0)
        self.assertTrue(message, "the pause has to say so in the chat")
        self.assertFalse(schedule.enabled)
        self.assertTrue(schedule.paused_reason)

    def test_a_success_in_the_middle_resets_the_count(self):
        """Three failures spread over a month are normal operation; only three
        in a row mean the configuration cannot produce a video at all."""
        schedule = self._schedule()
        for succeeded in (0, 0, 1, 0, 0):
            schedule.record(succeeded)
        self.assertTrue(schedule.enabled)
        self.assertEqual(schedule.paused_reason, "")

    def test_turning_it_back_on_clears_the_counter_and_the_reason(self):
        """`/auto on` is the answer to an auto-pause. If it left the counter
        at three, the very next failure would pause it again immediately and
        the owner would conclude the command does not work."""
        schedule = self._schedule()
        for _ in range(AUTO_PAUSE_FAILURES):
            schedule.record(0)
        self.assertFalse(schedule.enabled)
        schedule.enable()
        self.assertTrue(schedule.enabled)
        self.assertEqual(schedule.paused_reason, "")
        self.assertEqual(schedule.record(0), "", "one failure must not re-pause")
        self.assertTrue(schedule.enabled)

    def test_the_pause_survives_a_restart(self):
        """Otherwise a bot that is restarted nightly never stays paused, and
        the broken configuration keeps burning slots."""
        schedule = self._schedule()
        for _ in range(AUTO_PAUSE_FAILURES):
            schedule.record(0)
        reloaded = self._schedule()
        self.assertFalse(reloaded.enabled)
        self.assertTrue(reloaded.paused_reason)
        self.clock.advance(7 * 24 * HOUR)
        self.assertIsNone(reloaded.claim())


class TestPersistence(ScheduleCase):
    def test_the_rotation_position_survives_a_restart(self):
        """A restart that reset the position would post the same pack forever
        on a box whose bot is restarted by its supervisor."""
        first = self._schedule()
        first.claim()
        self.clock.advance(DEFAULT_INTERVAL)
        second = self._schedule()
        self.assertEqual(second.next_niche(), HORROR_ROTATION[1])
        self.assertEqual(second.claim().niche_id, HORROR_ROTATION[1])

    def test_the_last_run_survives_a_restart(self):
        """A restart must not look like a fresh install, or a supervisor that
        restarts the bot every hour renders every hour."""
        first = self._schedule()
        first.claim()
        self.clock.advance(HOUR)
        second = self._schedule()
        self.assertIsNone(second.claim())
        self.assertAlmostEqual(
            second.seconds_until_next(), DEFAULT_INTERVAL - HOUR, delta=1
        )

    def test_the_interval_the_flag_and_the_chat_id_survive_a_restart(self):
        first = self._schedule()
        first.set_interval(30)
        first.adopt_chat(424242)
        first.disable("manutenção")
        second = self._schedule()
        self.assertEqual(second.interval_hours, 30.0)
        self.assertFalse(second.enabled)
        self.assertEqual(second.chat_id, 424242)
        self.assertEqual(second.paused_reason, "manutenção")

    def test_an_enabled_schedule_reloads_as_enabled(self):
        """The mirror of the test above: a flag that only ever persisted as
        False would silently turn the feature off at every restart."""
        first = self._schedule()
        first.enable(chat_id=7, interval_hours=6)
        second = self._schedule()
        self.assertTrue(second.enabled)
        self.assertEqual(second.interval_hours, 6.0)
        self.assertEqual(second.chat_id, 7)

    def test_a_state_file_written_before_anyone_messaged_the_bot_is_adopted(self):
        """chat_id 0 means nowhere to deliver. The configured owner fills it,
        or the batch renders and the video goes nowhere."""
        self._write_state({"enabled": True, "chat_id": 0, "interval_hours": 12.0})
        self.assertEqual(self._schedule(default_chat_id=777).chat_id, 777)

    def test_a_stored_chat_id_wins_over_the_configured_default(self):
        """The owner who actually talked to this bot is the better address."""
        self._write_state({"chat_id": 555})
        self.assertEqual(self._schedule(default_chat_id=777).chat_id, 555)

    def test_adopting_the_chat_persists_it(self):
        first = self._schedule()
        first.adopt_chat(31337)
        self.assertEqual(self._schedule().chat_id, 31337)

    def test_adopting_a_zero_chat_id_does_not_erase_a_real_one(self):
        """A Telegram update with no usable chat must not wipe the address."""
        schedule = self._schedule()
        schedule.adopt_chat(31337)
        schedule.adopt_chat(0)
        self.assertEqual(schedule.chat_id, 31337)

    def test_an_unreadable_state_file_does_not_stop_the_bot_starting(self):
        """Losing the position costs one repeated pack. Refusing to start costs
        every video until someone notices, which may be weeks."""
        corrupt = {
            "truncated json": '{"enabled": true, "position":',
            "not json at all": "this is not json\x00\x01",
            "empty file": "",
            "whitespace only": "   \n",
            "json but a list": "[1, 2, 3]",
            "json but a string": '"enabled"',
            "json but null": "null",
            "json but a number": "12",
        }
        for label, raw in corrupt.items():
            with self.subTest(label):
                self._write_state(raw)
                schedule = self._schedule()
                self.assertTrue(schedule.enabled)
                self.assertEqual(schedule.interval_hours, DEFAULT_INTERVAL_HOURS)
                self.assertIsNotNone(schedule.claim())

    def test_a_state_file_whose_values_are_the_wrong_type_does_not_raise(self):
        """The file is JSON on disk that anything may have written, including
        an older version of this module. Every field is input, not fact."""
        hostile = {
            "a string where a float belongs": {"interval_hours": "soon"},
            "a null interval": {"interval_hours": None},
            "a list interval": {"interval_hours": [12]},
            "an object interval": {"interval_hours": {"hours": 12}},
            "a string position": {"position": "second"},
            "a null position": {"position": None},
            "a negative position": {"position": -5},
            "a position past the end": {"position": 99},
            "a string last_run": {"last_run": "yesterday"},
            "a null last_run": {"last_run": None},
            "a string chat id": {"chat_id": "not a number"},
            "a null chat id": {"chat_id": None},
            "a list chat id": {"chat_id": [1]},
            "a null enabled flag": {"enabled": None},
            "a null failure count": {"failures": None},
            "a list failure count": {"failures": ["a", "b"]},
            "a null paused reason": {"paused_reason": None},
            "a numeric paused reason": {"paused_reason": 7},
            "everything null": {
                key: None
                for key in (
                    "enabled",
                    "interval_hours",
                    "position",
                    "last_run",
                    "last_niche",
                    "chat_id",
                    "failures",
                    "paused_reason",
                )
            },
        }
        for label, raw in hostile.items():
            with self.subTest(label):
                self._write_state(raw)
                schedule = self._schedule()
                # Reading every accessor is the point: a bad coercion shows up
                # as a TypeError three properties later, not at load.
                self.assertIsInstance(schedule.enabled, bool)
                self.assertIsInstance(schedule.interval_hours, float)
                self.assertIsInstance(schedule.chat_id, int)
                self.assertIsInstance(schedule.paused_reason, str)
                self.assertIn(schedule.next_niche(), HORROR_ROTATION)
                self.assertIsInstance(schedule.seconds_until_next(), float)
                self.assertIsInstance(schedule.describe(), str)
                schedule.claim()

    def test_a_state_file_that_cannot_be_written_does_not_break_a_claim(self):
        """A disk that cannot hold the position must cost the rotation, not the
        renders. The batch still runs; at worst a pack repeats after a restart."""
        blocker = self.tmp / "not-a-directory"
        blocker.write_text("a regular file where a folder should be")
        unwritable = {
            # The parent is a file, so even the mkdir fails.
            "nested under a regular file": blocker / "schedule.json",
            # The target itself cannot be replaced by a file.
            "the path is a directory": self.tmp / "a-directory",
        }
        (self.tmp / "a-directory").mkdir()
        for label, path in unwritable.items():
            with self.subTest(label):
                schedule = self._schedule(state_path=path)
                self.assertIsNotNone(schedule.claim())
                # The settings writers save too, and none of them may raise.
                schedule.set_interval(24)
                schedule.adopt_chat(12345)
                schedule.disable("sem disco")
                schedule.enable(chat_id=12345)
                schedule.record(0)

    def test_two_schedules_over_different_files_do_not_share_state(self):
        """The guard for every test above: a default state path leaking in
        would make them pass by accident and move the live bot's position."""
        first = self._schedule()
        first.claim()
        other = self._schedule(state_path=self.tmp / "other.json")
        self.assertEqual(other.next_niche(), HORROR_ROTATION[0])


class TestClamping(ScheduleCase):
    def test_an_interval_below_the_floor_is_raised_to_it(self):
        """Renders closer together than the floor queue behind each other, and
        the chat ends up reporting a batch that has not begun."""
        schedule = self._schedule()
        for asked in (0, 0.5, 1, MIN_INTERVAL_HOURS - 0.01, -12):
            with self.subTest(asked=asked):
                self.assertEqual(schedule.set_interval(asked), MIN_INTERVAL_HOURS)
                self.assertEqual(schedule.interval_hours, MIN_INTERVAL_HOURS)

    def test_an_interval_above_the_ceiling_is_lowered_to_it(self):
        """Above a week of silence the channel reads as dormant."""
        schedule = self._schedule()
        for asked in (MAX_INTERVAL_HOURS + 0.01, 500, 10_000_000):
            with self.subTest(asked=asked):
                self.assertEqual(schedule.set_interval(asked), MAX_INTERVAL_HOURS)

    def test_an_interval_inside_the_band_is_stored_as_asked(self):
        """The clamps are worthless if they also round off a real choice."""
        schedule = self._schedule()
        for asked in (MIN_INTERVAL_HOURS, 8, 12, 24, 72.5, MAX_INTERVAL_HOURS):
            with self.subTest(asked=asked):
                self.assertEqual(schedule.set_interval(asked), float(asked))

    def test_set_interval_returns_what_it_stored_not_what_was_asked(self):
        """The caller echoes this to the chat. Reporting the requested value
        would tell the owner the cadence is something it is not."""
        schedule = self._schedule()
        self.assertEqual(schedule.set_interval(1), schedule.interval_hours)
        self.assertEqual(schedule.set_interval(9999), schedule.interval_hours)

    def test_garbage_falls_back_to_the_default_rather_than_raising(self):
        """`/auto every banana` arrives as a string from the chat. A stored NaN
        or infinity makes every later countdown nonsense rather than wrong."""
        schedule = self._schedule()
        for asked in ("banana", "", None, [], {}, float("nan"), float("inf"),
                      float("-inf")):
            with self.subTest(asked=repr(asked)):
                self.assertEqual(schedule.set_interval(asked), DEFAULT_INTERVAL_HOURS)
                remaining = schedule.seconds_until_next()
                self.assertEqual(remaining, remaining, "the countdown became NaN")
                self.assertLess(abs(remaining), MAX_INTERVAL_HOURS * HOUR + 1)

    def test_a_stored_interval_outside_the_band_is_clamped_on_load(self):
        """An older version, a hand edit, or a bad write: the band has to be
        enforced where the value enters, not only where it is set."""
        for stored, expected in (
            (0.0, MIN_INTERVAL_HOURS),
            (0.5, MIN_INTERVAL_HOURS),
            (-99, MIN_INTERVAL_HOURS),
            (1000, MAX_INTERVAL_HOURS),
            (1e30, MAX_INTERVAL_HOURS),
        ):
            with self.subTest(stored=stored):
                self._write_state({"interval_hours": stored})
                self.assertEqual(self._schedule().interval_hours, expected)

    def test_a_clamped_interval_actually_governs_the_next_slot(self):
        """Storing the clamp but scheduling on the raw value would be the
        worst of both: a sane-looking chat line and overlapping renders."""
        schedule = self._schedule()
        schedule.set_interval(0.1)
        schedule.claim()
        self.clock.advance(MIN_INTERVAL_HOURS * HOUR - 1)
        self.assertIsNone(schedule.claim())
        self.clock.advance(1)
        self.assertIsNotNone(schedule.claim())


class TestTheChatLine(ScheduleCase):
    def test_it_says_it_is_off_when_it_is_off(self):
        schedule = self._schedule()
        schedule.disable()
        text = schedule.describe()
        self.assertIn("desligada", text)
        self.assertIn("/auto on", text)

    def test_it_names_the_reason_it_paused_itself(self):
        """An auto-pause the owner cannot explain looks like a crash, and the
        next thing they do is reinstall rather than fix the key."""
        schedule = self._schedule()
        for _ in range(AUTO_PAUSE_FAILURES):
            schedule.record(0)
        self.assertIn(schedule.paused_reason, schedule.describe())

    def test_it_names_the_next_pack_and_the_time_to_the_next_slot(self):
        schedule = self._schedule()
        schedule.claim()
        self.clock.advance(HOUR)
        text = schedule.describe()
        self.assertIn(schedule.next_niche(), text)
        self.assertIn("próximo lote em", text)

    def test_it_says_the_next_slot_is_now_when_one_is_due(self):
        """"em 0h00" invites a "why is nothing happening" message; the batch is
        due this tick and the line should say so."""
        self.assertIn("agora", self._schedule().describe())

    def test_a_fresh_install_says_no_batch_has_run(self):
        """So the owner can tell "waiting for the first slot" from "broken"."""
        self.assertIn("nenhum lote", self._schedule().describe())

    def test_it_warns_before_it_pauses_itself(self):
        """Two failures is the moment the owner can still fix the key without
        losing a slot; silence until the pause wastes that chance."""
        schedule = self._schedule()
        schedule.record(0)
        self.assertIn("sem vídeo", schedule.describe())

    def test_the_chat_line_is_valid_html_in_every_state_it_reaches(self):
        """The bot sends this with parse_mode="HTML". One stray `<` or `&` and
        Telegram drops the ENTIRE message with no error, so the owner simply
        stops hearing from the bot and nothing in the logs says why."""
        for label, build in self._every_state().items():
            with self.subTest(label):
                self._assert_html_safe(build().describe())

    def test_the_auto_pause_message_is_valid_html(self):
        """It is the one message the owner must not miss, and it is sent the
        same way: swallowed by the parser, the pause is invisible."""
        schedule = self._schedule()
        message = ""
        for _ in range(AUTO_PAUSE_FAILURES):
            message = schedule.record(0)
        self.assertTrue(message)
        self._assert_html_safe(message)

    # This was red: describe() interpolated paused_reason straight into HTML.
    # Every reason the module writes itself is safe, but disable(reason=...)
    # is public and takes free text, so a reason relayed from a chat command
    # or an error string could carry `<` or `&` and Telegram would drop the
    # whole /auto reply. describe() escapes it now, and the pack id with it.
    def test_a_reason_with_html_characters_does_not_poison_the_message(self):
        """A reason is free text from a caller; markup in it must be shown,
        not emitted as markup, or the reply disappears entirely."""
        for reason in (
            "falta a chave <OPENAI_API_KEY>",
            "sem crédito & sem vídeo",
            "disco < 1 GB livre",
            "<b>",
        ):
            with self.subTest(reason=reason):
                schedule = self._schedule()
                schedule.disable(reason)
                self._assert_html_safe(schedule.describe())


    def _assert_html_safe(self, markup: str) -> None:
        body = _text_outside_tags(markup)
        # Escaped text legitimately contains "&lt;" and "&amp;", so the
        # entities have to come out before a bare "&" means anything. Checking
        # for "&" without this reported correctly escaped output as broken.
        body = re.sub(r"&(?:[a-zA-Z][a-zA-Z0-9]{1,31}|#\d{1,7}|#x[0-9a-fA-F]{1,6});", "", body)
        self.assertNotIn("<", body, f"bare '<' outside a tag in: {markup!r}")
        self.assertNotIn("&", body, f"bare '&' outside an entity in: {markup!r}")

    def _every_state(self) -> dict[str, object]:
        """One builder per state the schedule can actually be read in."""

        def fresh() -> Schedule:
            return self._schedule()

        def due() -> Schedule:
            schedule = self._schedule()
            schedule.enable(chat_id=1)
            self.clock.advance(DEFAULT_INTERVAL)
            return schedule

        def waiting() -> Schedule:
            schedule = self._schedule()
            schedule.claim()
            self.clock.advance(HOUR)
            return schedule

        def overdue() -> Schedule:
            schedule = self._schedule()
            schedule.claim()
            self.clock.advance(3 * 24 * HOUR)
            return schedule

        def failing() -> Schedule:
            schedule = self._schedule()
            schedule.claim()
            schedule.record(0)
            return schedule

        def auto_paused() -> Schedule:
            schedule = self._schedule()
            for _ in range(AUTO_PAUSE_FAILURES):
                schedule.record(0)
            return schedule

        def off_without_a_reason() -> Schedule:
            schedule = self._schedule()
            schedule.disable()
            return schedule

        def slowest() -> Schedule:
            schedule = self._schedule()
            schedule.set_interval(MAX_INTERVAL_HOURS)
            schedule.claim()
            return schedule

        def fastest() -> Schedule:
            schedule = self._schedule()
            schedule.set_interval(MIN_INTERVAL_HOURS)
            schedule.claim()
            self.clock.advance(MIN_INTERVAL_HOURS * HOUR - 90)
            return schedule

        def no_packs_installed() -> Schedule:
            return self._schedule(available=set)

        return {
            "fresh install": fresh,
            "just enabled": due,
            "waiting for the next slot": waiting,
            "overdue after an outage": overdue,
            "one failed batch": failing,
            "paused by itself": auto_paused,
            "turned off by hand": off_without_a_reason,
            "weekly cadence": slowest,
            "four-hourly cadence": fastest,
            "no packs installed": no_packs_installed,
        }


class TestTheRealStateFileIsUntouched(unittest.TestCase):
    """The backstop. Every test above injects a temp path; one that forgot to
    would move the position of a schedule running on this machine."""

    def test_no_test_created_or_removed_the_real_state_file(self):
        self.assertEqual(STATE_PATH.exists(), _REAL_STATE_AT_IMPORT)

    def test_the_default_state_path_still_lives_under_storage(self):
        """Read against the unpatched constant: widening it is a one line
        change that no other test here would notice."""
        storage = Path(__file__).parent.parent.parent / "storage"
        self.assertIn(storage.resolve(), STATE_PATH.resolve().parents)


if __name__ == "__main__":
    unittest.main()
