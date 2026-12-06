import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from growth import bot as bot_module
from growth.bot import BotError, GrowthBot, load_settings, poll_forever
from growth.niche import NicheError

OWNER = 111
STRANGER = 222


class FakeClient:
    """Records what would have been sent, instead of calling Telegram."""

    def __init__(self, updates=None, upload_succeeds=True):
        self.messages: list[tuple[int, str]] = []
        self.videos: list[tuple[int, Path, str]] = []
        self.upload_succeeds = upload_succeeds
        self._updates = list(updates or [])

    def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))

    def send_video(self, chat_id, path, caption=""):
        self.videos.append((chat_id, path, caption))
        # True, like the real client: it returned None, so _send_video's
        # bool(...) was always False, `delivered` was always empty, and every
        # test in this file reached _purge_delivered not at all. The whole
        # delete-after-delivery decision was dead code under the suite.
        return self.upload_succeeds

    def get_updates(self, offset):
        if not self._updates:
            raise StopIteration
        return self._updates.pop(0)

    def texts_to(self, chat_id):
        return " ".join(text for target, text in self.messages if target == chat_id)


def _message(text, chat_id=OWNER, sender_id=None):
    """A private chat carries the same id in both places; a group does not."""
    return {
        "chat": {"id": chat_id},
        "from": {"id": OWNER if sender_id is None else sender_id},
        "text": text,
    }


def _wait_idle(bot, timeout=10):
    """Block until the render thread has finished and freed the queue."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with bot._lock:
            if bot._job is None:
                return True
        time.sleep(0.01)
    return False


def _bot(client=None, runner=None, allowed=None):
    return GrowthBot(
        client or FakeClient(),
        allowed if allowed is not None else {OWNER},
        runner=runner or (lambda niche_id, count, **_: {"succeeded": 0, "total": 0, "records": []}),
    )


class TestAccessControl(unittest.TestCase):
    """A bot token is discoverable and anyone can message it. A render spends
    api quota and an hour of cpu, so only the owner may start one."""

    def test_a_stranger_cannot_start_a_render(self):
        client = FakeClient()
        started = []
        bot = _bot(client, runner=lambda n, c, **_: started.append(n) or {})
        bot.handle(_message("/run ufo-sightings", chat_id=STRANGER, sender_id=STRANGER))
        self.assertEqual(started, [])

    def test_a_stranger_is_told_the_id_to_allow(self):
        client = FakeClient()
        _bot(client).handle(_message("/run ufo-sightings", chat_id=STRANGER, sender_id=STRANGER))
        self.assertIn(str(STRANGER), client.texts_to(STRANGER))

    def test_a_group_member_cannot_drive_the_bot(self):
        """A group's chat id belongs to the group. Authorising the conversation
        instead of the sender would hand it to every member."""
        group = -100123
        client = FakeClient()
        started = []
        bot = _bot(client, runner=lambda n, c, **_: started.append(n) or {})
        bot.handle(_message("/run ufo-sightings", chat_id=group, sender_id=STRANGER))
        self.assertEqual(started, [])

    def test_the_owner_is_served_even_from_a_group(self):
        group = -100123
        client = FakeClient()
        _bot(client).handle(_message("/niches", chat_id=group, sender_id=OWNER))
        self.assertIn("ufo-sightings", client.texts_to(group))

    def test_a_message_with_no_sender_is_refused(self):
        """Channel posts carry no author to authorise."""
        client = FakeClient()
        started = []
        bot = _bot(client, runner=lambda n, c, **_: started.append(n) or {})
        bot.handle({"chat": {"id": OWNER}, "text": "/run ufo-sightings"})
        self.assertEqual(started, [])

    def test_an_empty_allowlist_answers_no_one(self):
        client = FakeClient()
        bot = _bot(client, allowed=set())
        bot.handle(_message("/niches"))
        self.assertNotIn("RPM", client.texts_to(OWNER))

    def test_the_owner_is_served(self):
        client = FakeClient()
        _bot(client).handle(_message("/niches"))
        self.assertIn("ufo-sightings", client.texts_to(OWNER))


class TestCommands(unittest.TestCase):
    def test_start_lists_the_commands(self):
        client = FakeClient()
        _bot(client).handle(_message("/start"))
        self.assertIn("/run", client.texts_to(OWNER))

    def test_unknown_command_points_at_help(self):
        client = FakeClient()
        _bot(client).handle(_message("/nonsense"))
        self.assertIn("/help", client.texts_to(OWNER))

    def test_group_suffix_is_stripped_from_commands(self):
        """In groups Telegram appends @botname to every command."""
        client = FakeClient()
        _bot(client).handle(_message("/niches@growthbot"))
        self.assertIn("ufo-sightings", client.texts_to(OWNER))

    def test_run_without_a_niche_shows_usage(self):
        client = FakeClient()
        _bot(client).handle(_message("/run"))
        self.assertIn("/niches", client.texts_to(OWNER))

    def test_run_with_an_unknown_niche_is_refused(self):
        client = FakeClient()
        started = []
        bot = _bot(client, runner=lambda n, c, **_: started.append(n) or {})
        bot.handle(_message("/run not-a-pack"))
        self.assertEqual(started, [])
        self.assertIn("unknown niche", client.texts_to(OWNER))

    def test_status_is_idle_before_anything_runs(self):
        client = FakeClient()
        _bot(client).handle(_message("/status"))
        self.assertIn("parado", client.texts_to(OWNER))

    def test_a_non_numeric_count_is_rejected(self):
        client = FakeClient()
        _bot(client).handle(_message("/run ufo-sightings many"))
        self.assertIn("número", client.texts_to(OWNER))

    def test_empty_and_non_text_messages_are_ignored(self):
        client = FakeClient()
        bot = _bot(client)
        bot.handle({"chat": {"id": OWNER}})
        bot.handle({"text": "/niches"})
        self.assertEqual(client.messages, [])


class TestRenderQueue(unittest.TestCase):
    def test_a_render_runs_and_its_video_is_sent(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "v.mp4"
            video.write_bytes(b"x")
            client = FakeClient()

            def runner(niche_id, count, **_):
                return {
                    "succeeded": 1,
                    "total": 1,
                    "records": [
                        {
                            "status": "succeeded",
                            "files": [str(video)],
                            "caption": "a caption",
                        }
                    ],
                }

            bot = _bot(client, runner=runner)
            bot.handle(_message("/run ufo-sightings"))
            self.assertTrue(_wait_idle(bot))

            self.assertEqual(len(client.videos), 1)
            self.assertEqual(client.videos[0][2], "a caption")

    def test_only_one_batch_runs_at_a_time(self):
        """Two renders on two cores would take longer than the two in sequence."""
        client = FakeClient()
        release = threading.Event()
        def blocking(niche_id, count, **_):
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=blocking)
        bot.handle(_message("/run ufo-sightings"))
        bot.handle(_message("/run ufo-sightings"))
        release.set()
        self.assertIn("Já estou fazendo", client.texts_to(OWNER))

    def test_a_failing_render_reports_and_frees_the_queue(self):
        client = FakeClient()

        def runner(niche_id, count, **_):
            raise bot_module.ProduceError("ffmpeg died")

        bot = _bot(client, runner=runner)
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))

        self.assertIn("ffmpeg died", client.texts_to(OWNER))
        client.messages.clear()
        bot.handle(_message("/status"))
        self.assertIn("parado", client.texts_to(OWNER))

    def test_a_renderer_returning_nonsense_is_reported_not_swallowed(self):
        """The worker runs on its own thread; an escape there would leave the
        chat waiting for a message that never arrives."""
        client = FakeClient()
        bot = _bot(client, runner=lambda n, c, **_: "not a dict")
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertIn("not a result", client.texts_to(OWNER))

    def test_a_missing_file_is_not_sent(self):
        client = FakeClient()
        _bot(client)._send_video(OWNER, Path("/nonexistent.mp4"), "")
        self.assertEqual(client.videos, [])


def _fast_heartbeat():
    """Collapse the five-minute wait so a test can watch it fire."""
    return patch.multiple(bot_module, HEARTBEAT_SECONDS=0, HEARTBEAT_TICK=0.01)


def _wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class TestProgressReporting(unittest.TestCase):
    """A render runs for twenty minutes. Silence for that long, in a chat, is
    indistinguishable from a crash."""

    def test_reaching_a_long_phase_is_announced(self):
        client = FakeClient()
        release = threading.Event()

        def runner(niche_id, count, on_line=None):
            on_line("downloading videos from the Internet\n")
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        with _fast_heartbeat():
            bot.handle(_message("/run ufo-sightings"))
            found = _wait_for(lambda: "desenhando as cenas" in client.texts_to(OWNER))
            release.set()
            self.assertTrue(_wait_idle(bot))
        self.assertTrue(found)

    def test_the_short_opening_phases_are_not_announced(self):
        """The four stages before the drawing take about two minutes together;
        a message for each would be noise, not news."""
        client = FakeClient()

        def runner(niche_id, count, on_line=None):
            for line in ("generating video script\n", "generating audio\n"):
                on_line(line)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertNotIn("roteiro", client.texts_to(OWNER))

    def test_the_watcher_never_sends_on_the_engines_own_thread(self):
        """on_line runs on the thread draining the engine's stdout. A slow
        Telegram there stops that pipe being read, which stalls the render and
        eats into its own timeout."""
        client = FakeClient()
        release = threading.Event()
        during_watch: list[int] = []

        def runner(niche_id, count, on_line=None):
            before = len(client.messages)
            for _ in range(20):
                on_line("image material rendered: /tmp/1.mp4\n")
            on_line("combining video: 1 => /tmp/a.mp4\n")
            during_watch.append(len(client.messages) - before)
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        # The heartbeat is left asleep, so anything sent here came from watch.
        bot.handle(_message("/run ufo-sightings"))
        release.set()
        self.assertTrue(_wait_idle(bot))
        self.assertEqual(during_watch, [0])

    def test_a_quiet_stage_still_gets_a_heartbeat(self):
        """The final render goes twelve minutes without printing a line. Only
        a clock notices that, so this fires with no log line at all."""
        client = FakeClient()
        release = threading.Event()

        def runner(niche_id, count, on_line=None):
            on_line("generating audio\n")  # not a notable phase: no report
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        with _fast_heartbeat():
            bot.handle(_message("/run ufo-sightings"))
            beat = _wait_for(lambda: "já faz" in client.texts_to(OWNER))
            release.set()
            self.assertTrue(_wait_idle(bot))
        self.assertTrue(beat, "the heartbeat never fired")

    def test_a_delivered_report_resets_the_heartbeat_clock(self):
        """Without the reset the heartbeat fires every tick, which is a
        message every fifteen seconds for the rest of the render."""
        client = FakeClient()
        bot = _bot(client)
        job = bot_module.RenderJob(niche_id="n", count=1, chat_id=OWNER)
        job.last_report = 0.0
        bot._progress_report(job)
        self.assertGreater(job.last_report, 0.0)

    def test_a_lost_message_does_not_buy_five_more_minutes_of_silence(self):
        """Resetting the clock on the attempt would let one failed send
        suppress the next report, which is the silence this exists to fix."""
        client = FakeClient()
        client.send_message = unittest.mock.Mock(side_effect=BotError("network"))
        bot = _bot(client)
        job = bot_module.RenderJob(niche_id="n", count=1, chat_id=OWNER)
        job.last_report = 0.0
        bot._progress_report(job)
        self.assertEqual(job.last_report, 0.0)

    def test_the_heartbeat_survives_an_unexpected_failure(self):
        """This thread dying silently produces exactly the silence it exists
        to prevent, and nothing restarts it."""
        client = FakeClient()
        calls = {"n": 0}

        def flaky(chat_id, text):
            # The first call is the /run acknowledgement; the failure belongs
            # to the heartbeat, which is what this is about.
            calls["n"] += 1
            if calls["n"] == 2:
                raise ValueError("an api body that was not an object")
            client.messages.append((chat_id, text))

        client.send_message = flaky
        release = threading.Event()
        bot = _bot(client, runner=lambda n, c, **_: release.wait(timeout=5) or {})
        with _fast_heartbeat():
            bot.handle(_message("/run ufo-sightings"))
            survived = _wait_for(lambda: calls["n"] >= 4)
            release.set()
            self.assertTrue(_wait_idle(bot))
        self.assertTrue(survived, "the heartbeat died on the first failure")

    def test_scenes_are_reported_in_batches_not_one_by_one(self):
        """Twenty scenes take seven minutes. One message each is spam; the
        stage change alone reports 0/20 and then goes quiet."""
        client = FakeClient()
        release = threading.Event()

        def runner(niche_id, count, on_line=None):
            on_line("downloading videos from the Internet\n")
            for _ in range(bot_module.SCENES_PER_REPORT):
                on_line("image material rendered: /tmp/1.mp4\n")
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        with _fast_heartbeat():
            bot.handle(_message("/run ufo-sightings"))
            counted = _wait_for(
                lambda: f"{bot_module.SCENES_PER_REPORT}/" in client.texts_to(OWNER)
            )
            release.set()
            self.assertTrue(_wait_idle(bot))
        self.assertTrue(counted)

    def test_the_scene_total_is_the_number_the_plan_asks_for(self):
        """Counted off in the chat, so a denominator guessed with a different
        formula shows "16/15 cenas" on every render."""
        from growth.niche import load_niche
        from growth.plan import scene_count

        client = FakeClient()
        release = threading.Event()
        bot = _bot(client, runner=lambda n, c, **_: release.wait(timeout=5) or {})
        bot.handle(_message("/run ufo-sightings"))
        with bot._lock:
            total = bot._job.tracker.scenes_total
        release.set()
        self.assertTrue(_wait_idle(bot))
        self.assertEqual(total, scene_count(load_niche("ufo-sightings")))

    def test_status_reports_the_stage_while_the_render_runs(self):
        client = FakeClient()
        seen = threading.Event()
        release = threading.Event()

        def runner(niche_id, count, on_line=None):
            on_line("combining video: 1 => /tmp/a.mp4\n")
            seen.set()
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(seen.wait(timeout=5))
        client.messages.clear()
        bot.handle(_message("/status"))
        release.set()
        self.assertIn("montando o vídeo", client.texts_to(OWNER))

    def test_status_reports_elapsed_and_remaining_in_minutes(self):
        """Passing seconds where minutes are expected, or the reverse, is a
        silent sixty-fold error that every message would then carry."""
        client = FakeClient()
        release = threading.Event()

        def runner(niche_id, count, on_line=None):
            on_line("combining video: 1 => /tmp/a.mp4\n")
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_for(lambda: bot._job and bot._job.tracker.snapshot().phase))
        with bot._lock:
            bot._job.started_at -= 600  # ten minutes ago
        client.messages.clear()
        bot.handle(_message("/status"))
        release.set()
        self.assertTrue(_wait_idle(bot))
        text = client.texts_to(OWNER)
        self.assertIn("rodando há 10 min", text)
        self.assertRegex(text, r"faltam ~\d+ min")

    def test_status_says_when_it_is_uploading_rather_than_rendering(self):
        """/status claiming a render in progress, after the chat was told it
        finished, makes the bot contradict itself for the whole upload."""
        client = FakeClient()
        bot = _bot(client)
        job = bot_module.RenderJob(niche_id="ufo-sightings", count=1, chat_id=OWNER)
        job.delivering = True
        bot._job = job
        bot.handle(_message("/status"))
        bot._job = None
        self.assertIn("enviando os vídeos", client.texts_to(OWNER))

    def test_a_render_that_produced_nothing_still_says_so(self):
        """Otherwise the last thing the chat hears is a progress line, and the
        user waits for a video that is never coming."""
        client = FakeClient()
        bot = _bot(client, runner=lambda n, c, **_: {"succeeded": 0, "total": 2, "records": []})
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertIn("nenhum dos 2", client.texts_to(OWNER))

    def test_a_successful_batch_reports_how_many_came_out(self):
        client = FakeClient()
        bot = _bot(
            client,
            runner=lambda n, c, **_: {"succeeded": 1, "total": 2, "records": []},
        )
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertIn("1 de 2", client.texts_to(OWNER))

    def test_the_start_acknowledgement_arrives_before_any_progress(self):
        """Started after the thread, it can land below a stage report and read
        as though the bot answered out of order."""
        client = FakeClient()
        release = threading.Event()

        def runner(niche_id, count, on_line=None):
            on_line("combining video: 1 => /tmp/a.mp4\n")
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        with _fast_heartbeat():
            bot.handle(_message("/run ufo-sightings"))
            _wait_for(lambda: "montando" in client.texts_to(OWNER))
            release.set()
            self.assertTrue(_wait_idle(bot))
        self.assertIn("Beleza", client.messages[0][1])

    def test_a_thread_that_cannot_start_does_not_wedge_the_queue(self):
        """Out of threads, the job would otherwise stay set forever: every
        later /run refused, /status showing a render that is not running."""
        client = FakeClient()
        bot = _bot(client)
        with patch.object(
            bot_module.threading, "Thread", side_effect=RuntimeError("can't start new thread")
        ):
            try:
                bot.handle(_message("/run ufo-sightings"))
            except RuntimeError:
                pass
        bot._run_job(bot._job) if bot._job else None
        with bot._lock:
            self.assertIsNone(bot._job)


class TestFailureIsExplained(unittest.TestCase):
    """The engine records the stage and the reason on every failed task, and
    the bot used to print neither. It told the operator to read a log that
    does not exist: the only loguru sink is the terminal, and the bot runs the
    engine quietly."""

    def _failed(self, stage="preflight", error="missing openai_image_base_url"):
        return {
            "succeeded": 0,
            "total": 1,
            "records": [{"status": "failed", "failed_stage": stage, "error": error}],
        }

    def test_the_stage_is_named_in_the_chat(self):
        client = FakeClient()
        bot = _bot(client, runner=lambda n, c, **_: self._failed())
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertIn("conferência da configuração", client.texts_to(OWNER))

    def test_the_engines_own_reason_is_repeated_verbatim(self):
        client = FakeClient()
        bot = _bot(client, runner=lambda n, c, **_: self._failed())
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertIn("missing openai_image_base_url", client.texts_to(OWNER))

    def test_it_no_longer_points_at_a_log_that_does_not_exist(self):
        client = FakeClient()
        bot = _bot(client, runner=lambda n, c, **_: self._failed())
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertNotIn("log do servidor", client.texts_to(OWNER))

    def test_an_unknown_stage_is_shown_rather_than_dropped(self):
        client = FakeClient()
        bot = _bot(client, runner=lambda n, c, **_: self._failed(stage="brand-new"))
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertIn("brand-new", client.texts_to(OWNER))

    def test_a_long_reason_is_truncated_to_fit_telegram(self):
        client = FakeClient()
        bot = _bot(client, runner=lambda n, c, **_: self._failed(error="x" * 5000))
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        for _, text in client.messages:
            self.assertLess(len(text), 4096)

    def test_an_error_with_a_tag_in_it_is_escaped(self):
        """Telegram drops the whole message on a stray tag, and this is the
        message that must never be lost."""
        client = FakeClient()
        bot = _bot(client, runner=lambda n, c, **_: self._failed(error="got <Response [401]>"))
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        self.assertIn("&lt;Response", client.texts_to(OWNER))

    def test_many_failures_are_capped(self):
        client = FakeClient()
        result = {
            "succeeded": 0,
            "total": 9,
            "records": [
                {"status": "failed", "failed_stage": "script", "error": f"reason {i}"}
                for i in range(9)
            ],
        }
        bot = _bot(client, runner=lambda n, c, **_: result)
        bot.handle(_message("/run ufo-sightings"))
        self.assertTrue(_wait_idle(bot))
        text = client.texts_to(OWNER)
        self.assertIn(f"mais {9 - bot_module.MAX_FAILURES_SHOWN}", text)


class TestRunPreflight(unittest.TestCase):
    """A pack that draws its own scenes needs config the engine only checks
    after the batch starts — so the chat was promised twenty minutes and told
    five seconds later that nothing came out."""

    def test_a_pack_missing_its_image_config_is_refused_before_starting(self):
        client = FakeClient()
        started = []
        bot = _bot(client, runner=lambda n, c, **_: started.append(n) or {})
        with patch("app.services.material.is_openai_image_enabled", return_value=False):
            bot.handle(_message("/run ufo-sightings"))
        self.assertEqual(started, [])
        self.assertIn("growth config --niche", client.texts_to(OWNER))

    def test_the_refusal_names_the_command_that_fixes_it(self):
        client = FakeClient()
        bot = _bot(client)
        with patch("app.services.material.is_openai_image_enabled", return_value=False):
            bot.handle(_message("/run ufo-sightings"))
        self.assertIn("ufo-sightings", client.texts_to(OWNER))

    def test_a_configured_pack_starts_normally(self):
        client = FakeClient()
        started = []
        bot = _bot(client, runner=lambda n, c, **_: started.append(n) or {})
        with patch("app.services.material.is_openai_image_enabled", return_value=True):
            bot.handle(_message("/run ufo-sightings"))
            self.assertTrue(_wait_idle(bot))
        self.assertEqual(started, ["ufo-sightings"])


class TestDoctorCommand(unittest.TestCase):
    """Every failure hit on setup day was one of these checks, and each cost a
    trip to a terminal the owner explicitly did not want to use."""

    def _completed(self, rows, returncode=0):
        return unittest.mock.Mock(
            returncode=returncode, stdout=json.dumps(rows) + "\n", stderr=""
        )

    def _wait_for_second_message(self, client):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if len(client.messages) >= 2:
                return True
            time.sleep(0.01)
        return False

    def _ask(self, client, bot, rows, text="/doctor"):
        with patch.object(bot_module.subprocess, "run", return_value=self._completed(rows)) as run:
            bot.handle(_message(text))
            self.assertTrue(self._wait_for_second_message(client))
        return run

    def test_it_reports_every_check(self):
        client = FakeClient()
        rows = [
            {"name": "python", "status": "ok", "detail": "3.11", "fix": ""},
            {"name": "ffmpeg", "status": "ok", "detail": "8.1.2", "fix": ""},
        ]
        self._ask(client, _bot(client), rows)
        text = client.texts_to(OWNER)
        self.assertIn("python", text)
        self.assertIn("ffmpeg", text)

    def test_a_failure_carries_its_fix(self):
        client = FakeClient()
        rows = [
            {
                "name": "materials",
                "status": "fail",
                "detail": "flux returned no image",
                "fix": "check the api key",
            }
        ]
        self._ask(client, _bot(client), rows)
        text = client.texts_to(OWNER)
        self.assertIn("check the api key", text)
        self.assertIn("1 check(s) com falha", text)

    def test_all_green_says_it_is_ready(self):
        client = FakeClient()
        rows = [{"name": "python", "status": "ok", "detail": "3.11", "fix": ""}]
        self._ask(client, _bot(client), rows)
        self.assertIn("pode mandar /run", client.texts_to(OWNER))

    def test_the_checks_run_in_a_fresh_process(self):
        """app/config reads config.toml once at import, so an in-process check
        would report a config the operator has already fixed as still broken,
        with a restart the only way out."""
        client = FakeClient()
        rows = [{"name": "python", "status": "ok", "detail": "3.11", "fix": ""}]
        run = self._ask(client, _bot(client), rows)
        command = run.call_args.args[0]
        self.assertIn("doctor", command)
        self.assertIn("--json", command)

    def test_a_niche_is_passed_through(self):
        client = FakeClient()
        rows = [{"name": "python", "status": "ok", "detail": "3.11", "fix": ""}]
        run = self._ask(client, _bot(client), rows, text="/doctor ufo-sightings")
        command = run.call_args.args[0]
        self.assertIn("--niche", command)
        self.assertIn("ufo-sightings", command)

    def test_an_unknown_niche_is_refused_without_running_anything(self):
        client = FakeClient()
        bot = _bot(client)
        with patch.object(bot_module.subprocess, "run") as run:
            bot.handle(_message("/doctor not-a-pack"))
        run.assert_not_called()

    def test_a_hung_check_gives_up_rather_than_waiting_forever(self):
        client = FakeClient()
        bot = _bot(client)
        with patch.object(
            bot_module.subprocess,
            "run",
            side_effect=bot_module.subprocess.TimeoutExpired(cmd="doctor", timeout=1),
        ):
            bot.handle(_message("/doctor"))
            self.assertTrue(self._wait_for_second_message(client))
        self.assertIn("demoraram demais", client.texts_to(OWNER))

    def test_unreadable_output_still_answers_the_chat(self):
        """It runs on its own thread; an escape there leaves the chat waiting
        for a reply that never comes."""
        client = FakeClient()
        bot = _bot(client)
        broken = unittest.mock.Mock(returncode=1, stdout="not json", stderr="")
        with patch.object(bot_module.subprocess, "run", return_value=broken):
            bot.handle(_message("/doctor"))
            self.assertTrue(self._wait_for_second_message(client))
        self.assertIn("Não consegui conferir", client.texts_to(OWNER))


class TestConfigIsReadFresh(unittest.TestCase):
    """app/config builds its dict once at import and never re-reads it. In a
    bot that runs for days, every in-process check would answer from whatever
    config.toml said at startup."""

    def test_the_preflight_reads_the_file_not_the_snapshot(self):
        client = FakeClient()
        bot = _bot(client)
        with patch.object(bot_module, "load_app_config", return_value={"x": 1}) as fresh:
            with patch("app.services.material.is_openai_image_enabled", return_value=True) as check:
                bot.handle(_message("/run ufo-sightings"))
                self.assertTrue(_wait_idle(bot))
        fresh.assert_called()
        self.assertEqual(check.call_args.args[0], {"x": 1})

    def test_the_refusal_does_not_ask_for_a_restart(self):
        """Telling the operator to restart sends them to the terminal, which
        is the one thing the bot exists to avoid."""
        client = FakeClient()
        bot = _bot(client)
        with patch("app.services.material.is_openai_image_enabled", return_value=False):
            bot.handle(_message("/run ufo-sightings"))
        self.assertIn("Não precisa reiniciar", client.texts_to(OWNER))

    def test_the_refusal_does_not_name_a_rejected_placeholder(self):
        """clean_key refuses SUA_CHAVE, so a command containing it cannot work
        — the bot must not hand out an instruction its own config command
        rejects."""
        client = FakeClient()
        bot = _bot(client)
        with patch("app.services.material.is_openai_image_enabled", return_value=False):
            bot.handle(_message("/run ufo-sightings"))
        self.assertNotIn("SUA_CHAVE", client.texts_to(OWNER))

    def test_planning_uses_the_file_too(self):
        """The render is a fresh subprocess and reads config itself, but the
        planning call runs here — it kept calling the provider configured when
        the bot started."""
        client = FakeClient()
        bot = GrowthBot(client, {OWNER})  # the real _render, not a stub
        with patch.object(bot_module, "load_app_config", return_value={"y": 2}):
            with patch.object(bot_module, "create_plan", side_effect=RuntimeError("stop")) as plan:
                with patch("app.services.material.is_openai_image_enabled", return_value=True):
                    bot.handle(_message("/run ufo-sightings"))
                    self.assertTrue(_wait_idle(bot))
        self.assertEqual(plan.call_args.kwargs["app_config"], {"y": 2})


class TestFreeThemeLanguage(unittest.TestCase):
    """The owner runs both markets. A theme that can only ever reach the
    English pack leaves half of that unreachable from the phone, and a video
    in the wrong language is only noticed after twenty minutes of render."""

    def _started(self, client, text):
        seen = []
        bot = _bot(client, runner=lambda n, c, **_: seen.append(n) or {})
        with patch("app.services.material.is_openai_image_enabled", return_value=True):
            bot.handle(_message(text))
            self.assertTrue(_wait_idle(bot))
        return seen

    def test_a_plain_theme_uses_the_english_pack(self):
        client = FakeClient()
        self.assertEqual(
            self._started(client, "/tema shipwrecks of the south atlantic"),
            [bot_module.FREE_THEME_NICHE],
        )

    def test_a_leading_pt_picks_the_portuguese_pack(self):
        client = FakeClient()
        self.assertEqual(
            self._started(client, "/tema pt histórias de assombração"),
            [bot_module.FREE_THEME_NICHE_PT],
        )

    def _job_of(self, text):
        """Capture the job while it is still running.

        Reading bot._job after handle() races the render thread: with an
        instant runner the job is already cleared, and the test then asserts
        against empty strings instead of failing.
        """
        client = FakeClient()
        captured = {}
        release = threading.Event()

        def runner(niche_id, count, **_):
            captured["niche_id"] = niche_id
            release.wait(timeout=5)
            return {"succeeded": 0, "total": 0, "records": []}

        bot = _bot(client, runner=runner)
        with patch("app.services.material.is_openai_image_enabled", return_value=True):
            bot.handle(_message(text))
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and "niche_id" not in captured:
                time.sleep(0.01)
            with bot._lock:
                if bot._job is not None:
                    captured["theme"] = bot._job.theme
            release.set()
            self.assertTrue(_wait_idle(bot))
        return captured

    def test_the_language_word_is_not_part_of_the_subject(self):
        """Left in, every Portuguese video would be about the word "pt"."""
        self.assertEqual(
            self._job_of("/tema pt naufrágios no litoral").get("theme"),
            "naufrágios no litoral",
        )

    def test_a_language_word_with_no_subject_asks_for_one(self):
        client = FakeClient()
        started = self._started(client, "/tema pt")
        self.assertEqual(started, [])
        self.assertIn("Faltou o tema", client.texts_to(OWNER))

    def test_a_subject_that_merely_starts_with_a_language_word_survives(self):
        """"brasilia" begins with a flag word only if matching is careless."""
        captured = self._job_of("/tema brasilia architecture")
        self.assertEqual(captured.get("niche_id"), bot_module.FREE_THEME_NICHE)
        self.assertEqual(captured.get("theme"), "brasilia architecture")

    def test_a_missing_pack_is_named_rather_than_crashing(self):
        client = FakeClient()
        bot = _bot(client)
        with patch.object(bot_module, "load_niche", side_effect=NicheError("no such pack")):
            bot.handle(_message("/tema pt qualquer coisa"))
        self.assertIn(bot_module.FREE_THEME_NICHE_PT, client.texts_to(OWNER))


class TestLastCommand(unittest.TestCase):
    def test_it_announces_the_send_and_then_sends(self):
        client = FakeClient()
        bot = _bot(client)
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "v.mp4"
            video.write_bytes(b"x")
            item = unittest.mock.MagicMock(path=video, subject="a subject")
            with patch.object(bot_module, "review_all", return_value=[item]):
                bot.handle(_message("/last 1"))
        self.assertIn("Enviando", client.texts_to(OWNER))
        self.assertEqual(len(client.videos), 1)

    def test_nothing_produced_yet_is_said_plainly(self):
        client = FakeClient()
        bot = _bot(client)
        with patch.object(bot_module, "review_all", return_value=[]):
            bot.handle(_message("/last"))
        self.assertIn("Ainda não produzi", client.texts_to(OWNER))

    def test_an_empty_reply_sends_no_message(self):
        """Telegram rejects an empty sendMessage; /last answers with videos."""
        client = FakeClient()
        bot = _bot(client)
        with patch.object(bot, "_cmd_status", return_value=""):
            bot.handle(_message("/status"))
        self.assertEqual(client.messages, [])


class TestUploadFailureNotice(unittest.TestCase):
    def test_the_reason_is_escaped_before_it_is_sent(self):
        """The message explaining why a video did not arrive is the worst one
        to lose, and Telegram drops any message with a stray tag in it."""
        client = FakeClient()
        client.send_video = unittest.mock.Mock(
            side_effect=BotError("bad <Response [400]>")
        )
        bot = _bot(client)
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "v.mp4"
            video.write_bytes(b"x")
            bot._send_video(OWNER, video, "")
        text = client.texts_to(OWNER)
        self.assertIn("&lt;Response", text)
        self.assertIn("v.mp4", text)


class TestHtmlSafety(unittest.TestCase):
    """Every reply is sent with parse_mode=HTML. Telegram rejects the whole
    message if it carries a stray < or &, and a rejected message is silence:
    the user is told nothing at all."""

    def _pack(self, **overrides):
        pack = unittest.mock.MagicMock()
        pack.id = overrides.get("id", "ufo-sightings")
        pack.economics.rpm_range = (3.0, 8.0)
        pack.economics.competition = overrides.get("competition", "low")
        return pack

    def test_a_pack_id_with_angle_brackets_is_escaped(self):
        client = FakeClient()
        bot = _bot(client)
        with patch.object(bot_module, "load_all_niches", return_value=[self._pack(id="ai <tools>")]):
            bot.handle(_message("/niches"))
        self.assertNotIn("<tools>", client.texts_to(OWNER))
        self.assertIn("&lt;tools&gt;", client.texts_to(OWNER))

    def test_a_competition_value_with_an_ampersand_is_escaped(self):
        """Nothing constrains this field; it is free text from a TOML file."""
        client = FakeClient()
        bot = _bot(client)
        with patch.object(
            bot_module, "load_all_niches", return_value=[self._pack(competition="high & rising")]
        ):
            bot.handle(_message("/niches"))
        self.assertIn("&amp; rising", client.texts_to(OWNER))

    def test_the_busy_reply_escapes_the_running_niche(self):
        client = FakeClient()
        release = threading.Event()
        bot = _bot(client, runner=lambda n, c, **_: release.wait(timeout=5) or {})
        bot.handle(_message("/run ufo-sightings"))
        with bot._lock:
            bot._job.niche_id = "a<b"
        bot.handle(_message("/run ufo-sightings"))
        release.set()
        self.assertIn("a&lt;b", client.texts_to(OWNER))

    def test_a_handler_returning_nothing_sends_no_message(self):
        """Telegram rejects an empty sendMessage; /last replies by sending
        videos, not text."""
        client = FakeClient()
        bot = _bot(client)
        with patch.object(bot, "_cmd_status", return_value=""):
            bot.handle(_message("/status"))
        self.assertEqual(client.messages, [])


class TestUploadLimit(unittest.TestCase):
    def test_a_file_over_the_limit_is_reported_with_its_path(self):
        """Bots may upload 50 MB; a long-form cut can exceed it."""
        client = bot_module.TelegramClient("token")
        sent: list[str] = []
        with tempfile.TemporaryDirectory() as temp:
            big = Path(temp) / "big.mp4"
            big.write_bytes(b"0")
            with patch.object(Path, "stat") as stat:
                stat.return_value.st_size = bot_module.MAX_UPLOAD_BYTES + 1
                with patch.object(client, "send_message", side_effect=lambda c, t: sent.append(t)):
                    client.send_video(OWNER, big)
        self.assertIn(str(temp), sent[0])
        self.assertIn("big.mp4", sent[0])


class TestTelegramClient(unittest.TestCase):
    """The fake client in the other tests stands in for this one, so nothing
    here was exercised until a real poll crashed on the first call."""

    def _response(self, payload):
        response = unittest.mock.MagicMock()
        response.json.return_value = payload
        return response

    def test_get_updates_sends_the_long_poll_window_as_a_parameter(self):
        client = bot_module.TelegramClient("token")
        with patch("growth.bot.requests.post") as post:
            post.return_value = self._response({"ok": True, "result": []})
            client.get_updates(offset=7)
        kwargs = post.call_args.kwargs
        # The api parameter and the http deadline are different things: the
        # request has to outlast the poll it is asking Telegram to hold open.
        self.assertEqual(kwargs["data"]["timeout"], bot_module.POLL_TIMEOUT)
        self.assertEqual(kwargs["data"]["offset"], 7)
        self.assertGreater(kwargs["timeout"], bot_module.POLL_TIMEOUT)

    def test_get_updates_omits_the_offset_on_the_first_poll(self):
        client = bot_module.TelegramClient("token")
        with patch("growth.bot.requests.post") as post:
            post.return_value = self._response({"ok": True, "result": []})
            client.get_updates(offset=None)
        self.assertNotIn("offset", post.call_args.kwargs["data"])

    def test_a_non_list_result_does_not_reach_the_caller(self):
        client = bot_module.TelegramClient("token")
        with patch("growth.bot.requests.post") as post:
            post.return_value = self._response({"ok": True, "result": {}})
            self.assertEqual(client.get_updates(None), [])

    def test_an_api_error_names_the_method_and_hides_the_token(self):
        client = bot_module.TelegramClient("secret-token")
        with patch("growth.bot.requests.post") as post:
            post.return_value = self._response(
                {"ok": False, "description": "Unauthorized"}
            )
            with self.assertRaises(BotError) as context:
                client.get_me()
        message = str(context.exception)
        self.assertIn("getMe", message)
        self.assertIn("Unauthorized", message)
        self.assertNotIn("secret-token", message)

    def test_send_message_posts_the_text_to_the_chat(self):
        client = bot_module.TelegramClient("token")
        with patch("growth.bot.requests.post") as post:
            post.return_value = self._response({"ok": True, "result": {}})
            client.send_message(OWNER, "hello")
        data = post.call_args.kwargs["data"]
        self.assertEqual(data["chat_id"], OWNER)
        self.assertEqual(data["text"], "hello")

    def test_an_empty_token_is_refused_at_construction(self):
        with self.assertRaises(BotError):
            bot_module.TelegramClient("   ")


class TestWebhookConflict(unittest.TestCase):
    """Telegram refuses getUpdates while a webhook is registered, and a token
    that was ever pointed at one keeps it until it is deleted."""

    def test_a_registered_webhook_is_reported_and_removed_at_startup(self):
        client = unittest.mock.MagicMock()
        client.get_me.return_value = {"username": "bot"}
        client.get_webhook_info.return_value = {"url": "https://example.test/hook"}
        with patch.object(bot_module, "TelegramClient", return_value=client):
            with patch.object(bot_module, "poll_forever"):
                bot_module.run({"telegram_bot_token": "t", "telegram_allowed_users": [1]})
        client.delete_webhook.assert_called_once()

    def test_no_webhook_means_nothing_is_deleted(self):
        client = unittest.mock.MagicMock()
        client.get_me.return_value = {"username": "bot"}
        client.get_webhook_info.return_value = {}
        with patch.object(bot_module, "TelegramClient", return_value=client):
            with patch.object(bot_module, "poll_forever"):
                bot_module.run({"telegram_bot_token": "t", "telegram_allowed_users": [1]})
        client.delete_webhook.assert_not_called()

    def test_repeated_rejections_stop_instead_of_looping_forever(self):
        """Retrying cannot clear a webhook or a second poller, so a loop that
        only logs would hide the problem behind identical lines."""
        client = FakeClient()
        calls = {"n": 0}

        def rejected(offset):
            calls["n"] += 1
            raise BotError("getUpdates: Conflict: can't use getUpdates method while webhook is active")

        client.get_updates = rejected
        with patch.object(bot_module, "RETRY_DELAY", 0):
            poll_forever(_bot(client), client, stop=threading.Event())
        self.assertEqual(calls["n"], bot_module.MAX_REJECTIONS)

    def test_a_successful_poll_forgets_earlier_rejections(self):
        """A webhook cleared mid-flight should not count against a later one."""
        client = FakeClient()
        stop = threading.Event()
        calls = {"n": 0}

        def flaky(offset):
            calls["n"] += 1
            if calls["n"] < bot_module.MAX_REJECTIONS:
                raise BotError("Conflict: webhook is active")
            if calls["n"] > bot_module.MAX_REJECTIONS + 2:
                stop.set()
            return []

        client.get_updates = flaky
        with patch.object(bot_module, "RETRY_DELAY", 0):
            poll_forever(_bot(client), client, stop=stop)
        self.assertGreater(calls["n"], bot_module.MAX_REJECTIONS)


class TestSettings(unittest.TestCase):
    def test_a_missing_token_names_botfather(self):
        with self.assertRaises(BotError) as context:
            load_settings({})
        self.assertIn("BotFather", str(context.exception))

    def test_user_ids_are_parsed_to_numbers(self):
        _, users = load_settings(
            {"telegram_bot_token": "t", "telegram_allowed_users": ["1", 2]}
        )
        self.assertEqual(users, {1, 2})

    def test_unparseable_ids_are_skipped_not_fatal(self):
        _, users = load_settings(
            {"telegram_bot_token": "t", "telegram_allowed_users": ["7", "abc"]}
        )
        self.assertEqual(users, {7})

    def test_a_single_id_need_not_be_a_list(self):
        _, users = load_settings({"telegram_bot_token": "t", "telegram_allowed_users": 5})
        self.assertEqual(users, {5})

    def test_the_older_key_name_still_works(self):
        """In a private chat it holds the same number, so a config written
        before the rename keeps working."""
        _, users = load_settings(
            {"telegram_bot_token": "t", "telegram_allowed_chats": ["9"]}
        )
        self.assertEqual(users, {9})


class TestPolling(unittest.TestCase):
    def test_a_network_failure_does_not_end_the_loop(self):
        client = FakeClient()
        stop = threading.Event()
        calls = {"n": 0}

        def flaky(offset):
            calls["n"] += 1
            if calls["n"] == 1:
                raise requests.ConnectionError("no route to host")
            stop.set()
            return []

        client.get_updates = flaky
        with patch.object(bot_module, "RETRY_DELAY", 0):
            poll_forever(_bot(client), client, stop=stop)
        self.assertGreaterEqual(calls["n"], 2)

    def test_a_bad_message_does_not_end_the_loop(self):
        client = FakeClient()
        stop = threading.Event()
        bot = _bot(client)
        updates = [[{"update_id": 1, "message": _message("/niches")}]]

        def once(offset):
            if updates:
                return updates.pop(0)
            stop.set()
            return []

        client.get_updates = once
        with patch.object(bot, "handle", side_effect=RuntimeError("boom")):
            with patch.object(bot_module, "RETRY_DELAY", 0):
                poll_forever(bot, client, stop=stop)
        self.assertTrue(stop.is_set())


def _schedule(tmpdir, chat_id=OWNER, **kwargs):
    """A schedule over a throwaway state file, never the real storage/."""
    from growth.schedule import Schedule

    return Schedule(
        state_path=Path(tmpdir) / "schedule.json", default_chat_id=chat_id, **kwargs
    )


class TestUnattendedProduction(unittest.TestCase):
    """The wiring between the clock and a render nobody asked for.

    growth/schedule.py is tested on its own; what is tested here is that the
    bot actually acts on it. A schedule that decides correctly and a bot that
    never reads it would look exactly like this feature working, right up
    until the morning nothing arrived.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _bot_with_schedule(self, runner=None, chat_id=OWNER, **kwargs):
        client = FakeClient()
        started: list[tuple[str, int]] = []

        def default_runner(niche_id, count, **_):
            started.append((niche_id, count))
            return {"succeeded": 1, "total": 1, "records": []}

        bot = GrowthBot(
            client,
            {OWNER},
            runner=runner or default_runner,
            schedule=_schedule(self.tmp.name, chat_id=chat_id, **kwargs),
        )
        # Never due by itself in these tests: the prune path has its own class,
        # and a tick that prunes returns before claiming a slot.
        bot._last_prune = time.monotonic()
        return bot, client, started

    def test_a_due_slot_starts_a_render_with_nobody_asking(self):
        bot, client, started = self._bot_with_schedule()
        bot._scheduler_tick()
        self.assertTrue(_wait_idle(bot))
        self.assertEqual(len(started), 1, "the clock did not start a batch")

    def test_the_chat_is_told_the_batch_was_not_requested(self):
        """Arriving unannounced, a batch reads as the bot acting on its own.
        Saying so is the difference between that and a bug report."""
        bot, client, _ = self._bot_with_schedule()
        bot._scheduler_tick()
        self.assertTrue(_wait_idle(bot))
        self.assertIn("utom", client.texts_to(OWNER))  # autom|automátic

    def test_nothing_is_due_until_the_interval_has_passed(self):
        bot, _, started = self._bot_with_schedule()
        bot._scheduler_tick()
        self.assertTrue(_wait_idle(bot))
        bot._scheduler_tick()
        bot._scheduler_tick()
        self.assertEqual(len(started), 1, "the cadence fired more than once")

    def test_a_manual_batch_is_never_interrupted(self):
        """/run holds the queue, and the slot does not expire while it does:
        forcing both would put two renders on two cores and slow each."""
        release = threading.Event()

        def slow(niche_id, count, **_):
            release.wait(10)
            return {"succeeded": 1, "total": 1, "records": []}

        bot, _, _ = self._bot_with_schedule(runner=slow)
        bot.handle(_message("/run ghost-stories 1"))
        try:
            bot._scheduler_tick()
            with bot._lock:
                self.assertEqual(bot._job.niche_id, "ghost-stories")
                self.assertFalse(bot._job.scheduled, "the manual job was replaced")
        finally:
            release.set()
            _wait_idle(bot)

    def test_a_skipped_tick_does_not_lose_the_slot(self):
        """claim() reads the clock, so a tick that could not run costs a
        minute, not a video. Dropping the slot would halve the output on any
        day the owner happened to start a batch by hand."""
        release = threading.Event()
        started: list[str] = []

        def slow(niche_id, count, **_):
            started.append(niche_id)
            release.wait(10)
            return {"succeeded": 1, "total": 1, "records": []}

        bot, _, _ = self._bot_with_schedule(runner=slow)
        bot.handle(_message("/run ghost-stories 1"))
        # /run hands the render to a thread, so wait for it to be in flight:
        # ticking before it holds the queue would test nothing.
        deadline = time.monotonic() + 10
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(started, ["ghost-stories"], "the manual batch never began")

        bot._scheduler_tick()  # refused: a manual batch holds the queue
        self.assertEqual(started, ["ghost-stories"], "the tick started a second batch")
        release.set()
        self.assertTrue(_wait_idle(bot))

        bot._scheduler_tick()  # the slot was deferred, not dropped
        self.assertTrue(_wait_idle(bot))
        self.assertEqual(len(started), 2, "the slot was dropped rather than deferred")

    def test_a_failed_scheduled_batch_counts_toward_the_auto_pause(self):
        """Nobody is watching, so a configuration that cannot produce has to
        stop rather than burn two renders a day forever."""
        bot, client, _ = self._bot_with_schedule(
            runner=lambda *a, **k: {"succeeded": 0, "total": 1, "records": []}
        )
        from growth.schedule import AUTO_PAUSE_FAILURES

        for _ in range(AUTO_PAUSE_FAILURES):
            # Only the clock is rewound. Calling enable() here would clear the
            # failure count it is deliberately allowed to clear, and the test
            # would never reach the pause it exists to prove.
            bot.schedule._state["last_run"] = 0.0
            bot._scheduler_tick()
            self.assertTrue(_wait_idle(bot))
        self.assertFalse(bot.schedule.enabled, "three empty batches did not pause it")
        self.assertIn("ausei", client.texts_to(OWNER))  # "Pausei"

    def test_a_crashed_scheduled_batch_also_counts(self):
        """A batch that raised produced no video either, and it is the failure
        mode most likely to repeat. Counting only clean zeroes would leave the
        cadence looping on a traceback."""
        bot, _, _ = self._bot_with_schedule(
            runner=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        bot._scheduler_tick()
        self.assertTrue(_wait_idle(bot))
        self.assertEqual(bot.schedule._state["failures"], 1)

    def test_with_nowhere_to_deliver_it_renders_nothing(self):
        """Rendering with no chat to send to spends twenty minutes to produce
        a file on a server nobody looks at."""
        bot, _, started = self._bot_with_schedule(chat_id=0)
        bot._scheduler_tick()
        self.assertEqual(started, [])

    def test_an_authorised_message_teaches_it_where_to_deliver(self):
        bot, _, _ = self._bot_with_schedule(chat_id=0)
        bot.handle(_message("/status"))
        self.assertEqual(bot.schedule.chat_id, OWNER)

    def test_a_stranger_does_not_teach_it_where_to_deliver(self):
        """Otherwise the first person to find the bot would have the videos
        delivered to them."""
        bot, _, _ = self._bot_with_schedule(chat_id=0)
        bot.handle(_message("/status", chat_id=STRANGER, sender_id=STRANGER))
        self.assertEqual(bot.schedule.chat_id, 0)

    def test_a_pack_that_will_not_load_spends_the_slot_and_says_so(self):
        """Retrying it would hold the rotation on the broken pack at every
        tick, so the channel would stop rather than skip one video."""
        bot, client, started = self._bot_with_schedule(
            rotation=("not-a-real-pack",), available=lambda: {"not-a-real-pack"}
        )
        bot._scheduler_tick()
        self.assertEqual(started, [])
        self.assertIn("not-a-real-pack", client.texts_to(OWNER))

    def test_a_bot_without_a_schedule_ticks_harmlessly(self):
        """test_bot builds GrowthBot without one, and so does anything that
        drives the bot for a single batch."""
        bot = _bot()
        self.assertIsNone(bot.schedule)
        bot._scheduler_tick()
        # Asserted on the thread count, not on the returned event. A fresh
        # Event is never set, so `assertFalse(...is_set())` passed whether or
        # not a thread was started -- and it was the only coverage
        # start_scheduler had.
        before = threading.active_count()
        bot.start_scheduler()
        self.assertEqual(threading.active_count(), before)

    def test_starting_the_scheduler_twice_does_not_run_two_loops(self):
        """Two loops over one stop event triple the tick rate and race each
        other for the prune."""
        bot, _, _ = self._bot_with_schedule()
        try:
            before = threading.active_count()
            bot.start_scheduler()
            bot.start_scheduler()
            bot.start_scheduler()
            self.assertEqual(threading.active_count(), before + 1)
        finally:
            bot._stop_scheduler.set()

    def test_the_loop_actually_ticks(self):
        """Every other test calls _scheduler_tick by hand, so the loop body
        could be emptied and the whole feature stop with the suite green --
        which is the failure this class's docstring is about."""
        bot, _, _ = self._bot_with_schedule()
        ticks = []
        with patch.object(bot_module, "SCHEDULER_TICK", 0.01):
            with patch.object(bot, "_scheduler_tick", side_effect=lambda: ticks.append(1)):
                bot.start_scheduler()
                deadline = time.monotonic() + 5
                while not ticks and time.monotonic() < deadline:
                    time.sleep(0.01)
                bot._stop_scheduler.set()
        self.assertTrue(ticks, "the scheduler thread never called the tick")

    def test_a_failed_manual_run_does_not_count_against_the_cadence(self):
        """Otherwise three failed /run attempts pause an unattended schedule
        the owner never touched."""
        bot, _, _ = self._bot_with_schedule(
            runner=lambda *a, **k: {"succeeded": 0, "total": 1, "records": []}
        )
        for _ in range(5):
            bot.handle(_message("/run ghost-stories 1"))
            self.assertTrue(_wait_idle(bot))
        self.assertEqual(bot.schedule._state["failures"], 0)
        self.assertTrue(bot.schedule.enabled)

    def test_the_announcement_escapes_the_pack_name(self):
        """It goes out with parse_mode=HTML, where one bare '<' makes Telegram
        drop the message -- and a silent scheduler is the whole failure this
        feature is meant not to have."""
        bot, client, _ = self._bot_with_schedule()
        job = bot_module.RenderJob(
            niche_id="ghost<b>&stories", count=1, chat_id=OWNER, scheduled=True
        )
        text = bot._scheduled_announcement(job)
        self.assertIn("&lt;b&gt;&amp;", text)
        self.assertNotIn("<b>&s", text)

    def test_the_unloadable_pack_notice_escapes_the_reason(self):
        """The reason is an exception string, which carries whatever the
        parser put in it."""
        bot, client, _ = self._bot_with_schedule(
            rotation=("bad-pack",), available=lambda: {"bad-pack"}
        )
        with patch.object(
            bot_module, "load_niche", side_effect=NicheError("bad <tag> & more")
        ):
            bot._scheduler_tick()
        text = client.texts_to(OWNER)
        self.assertIn("&lt;tag&gt;", text)
        self.assertNotIn("<tag>", text)

    def test_a_slot_that_never_became_a_batch_still_counts_as_a_failure(self):
        """A pack that will not load spends the slot and produces nothing.
        Those are the slots a broken pack burns twice a day, and they used to
        be invisible to the auto-pause."""
        bot, client, _ = self._bot_with_schedule(
            rotation=("bad-pack",), available=lambda: {"bad-pack"}
        )
        with patch.object(
            bot_module, "load_niche", side_effect=NicheError("nope")
        ):
            for _ in range(3):
                bot.schedule._state["last_run"] = 0.0
                bot._scheduler_tick()
        self.assertFalse(bot.schedule.enabled, "a burning pack never paused it")
        self.assertIn("ausei", client.texts_to(OWNER))

    def test_a_successful_scheduled_batch_clears_the_failure_count(self):
        """The mirror of the auto-pause: three failures spread over a month
        must never pause a schedule that is working."""
        bot, _, _ = self._bot_with_schedule()
        bot.schedule._state["failures"] = 2
        bot._scheduler_tick()
        self.assertTrue(_wait_idle(bot))
        self.assertEqual(bot.schedule._state["failures"], 0)
        self.assertTrue(bot.schedule.enabled)

    def test_a_batch_that_delivered_is_not_counted_as_a_failure(self):
        """The one that cost three real videos: the success count used to be
        read at the END of _report, after the uploads and the purge, so
        anything that raised in there -- an unreadable config.toml was enough
        -- reported a batch that had just put a video on the phone as having
        produced none. Three of those paused the schedule and told the owner
        no video came out, with the videos sitting in the chat above it.
        """
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        video = folder / "final-1.mp4"
        video.write_bytes(b"v" * 2048)

        def runner(niche_id, count, **_):
            return {
                "succeeded": 1,
                "total": 1,
                "records": [
                    {
                        "status": "succeeded",
                        "files": [str(video)],
                        "caption": "c",
                        "task_id": "",
                    }
                ],
            }

        bot, client, _ = self._bot_with_schedule(runner=runner)
        with patch.object(
            bot, "_purge_delivered", side_effect=UnicodeDecodeError(
                "utf-8", b"\xe7", 0, 1, "invalid"
            )
        ):
            bot._scheduler_tick()
            self.assertTrue(_wait_idle(bot))

        self.assertEqual(len(client.videos), 1, "the video never went out")
        self.assertEqual(
            bot.schedule._state["failures"], 0, "a delivered batch counted as a failure"
        )
        self.assertTrue(bot.schedule.enabled)


class TestAPlainMessageAsksForAVideo(unittest.TestCase):
    """Asking for a video should not need a command name. Typing what you
    want is the interface anyone expects from a chat."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _bot(self):
        started: list[tuple[str, str]] = []

        def runner(niche_id, count, **_):
            started.append(niche_id)
            return {"succeeded": 1, "total": 1, "records": []}

        bot = GrowthBot(FakeClient(), {OWNER}, runner=runner)
        return bot, started

    def _send(self, bot, text):
        bot.handle(_message(text))
        with bot._lock:
            return bot._job

    def test_a_subject_starts_a_video_about_it(self):
        bot, _ = self._bot()
        job = self._send(bot, "a lenda da Matinta Pereira")
        self.assertIsNotNone(job, "a plain subject did not start anything")
        self.assertEqual(job.theme, "a lenda da Matinta Pereira")
        _wait_idle(bot)

    def test_a_portuguese_subject_gets_the_portuguese_pack(self):
        """The wrong language is only noticed twenty minutes later, when a
        video meant for the Brazilian channel comes back in English."""
        bot, _ = self._bot()
        job = self._send(bot, "histórias de assombração em hospital antigo")
        self.assertEqual(job.niche_id, bot_module.FREE_THEME_NICHE_PT)
        _wait_idle(bot)

    def test_an_english_subject_gets_the_english_pack(self):
        bot, _ = self._bot()
        job = self._send(bot, "the lighthouse keeper who never left")
        self.assertEqual(job.niche_id, bot_module.FREE_THEME_NICHE)
        _wait_idle(bot)

    def test_a_pack_name_runs_that_pack(self):
        bot, _ = self._bot()
        job = self._send(bot, "ghost-stories")
        self.assertEqual(job.niche_id, "ghost-stories")
        self.assertEqual(job.theme, "", "a pack name became a free theme")
        _wait_idle(bot)

    def test_an_acknowledgement_does_not_spend_twenty_minutes(self):
        """The whole risk of this feature: every plain message starting a
        batch means "ok" or "valeu" costs a render and a slot of history."""
        for text in ("ok", "valeu", "obrigado", "oi", "boa noite", "👍", "blz"):
            with self.subTest(text):
                bot, started = self._bot()
                self.assertIsNone(self._send(bot, text), f"{text!r} started a render")
                self.assertEqual(started, [])

    def test_one_word_is_not_treated_as_a_subject(self):
        """An acknowledgement far more often than a subject, and the cost of
        guessing wrong is twenty minutes."""
        bot, started = self._bot()
        self.assertIsNone(self._send(bot, "terror"))
        self.assertEqual(started, [])
        self.assertIn("curto", bot.client.texts_to(OWNER))

    def test_the_hint_escapes_what_was_typed(self):
        """It echoes the message back, and it goes out as HTML."""
        bot, _ = self._bot()
        self._send(bot, "<b>")
        self.assertIn("&lt;b&gt;", bot.client.texts_to(OWNER))

    def test_an_unknown_command_still_says_so(self):
        """A slash means a command was intended, so guessing a subject out of
        it would be wrong."""
        bot, started = self._bot()
        self.assertIsNone(self._send(bot, "/naoexiste"))
        self.assertEqual(started, [])
        self.assertIn("comando", bot.client.texts_to(OWNER))

    def test_a_stranger_cannot_ask_by_plain_message_either(self):
        bot, started = self._bot()
        bot.handle(_message("a lenda da Matinta", chat_id=STRANGER, sender_id=STRANGER))
        self.assertEqual(started, [])

    def test_the_help_text_says_a_plain_message_works(self):
        """A feature nobody is told about does not exist."""
        bot, _ = self._bot()
        self.assertIn("escreve o assunto", bot._cmd_start(OWNER, []))


class TestTheCaptionArrivesReadyToPaste(unittest.TestCase):
    """Posting is done by hand from a phone. The caption rides along as the
    video's Telegram caption, which is the wrong shape for that: a media
    caption is awkward to select on a phone and is truncated at 1024
    characters."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.video = self.folder / "final-1.mp4"
        self.video.write_bytes(b"v" * 2048)

    def test_it_follows_the_video_in_its_own_message(self):
        bot = _bot()
        bot._send_video(OWNER, self.video, "a legenda #tag")
        self.assertIn("a legenda #tag", bot.client.texts_to(OWNER))

    def test_it_is_wrapped_so_telegram_makes_it_copyable(self):
        bot = _bot()
        bot._send_video(OWNER, self.video, "a legenda")
        self.assertIn("<pre>", bot.client.texts_to(OWNER))

    def test_markup_in_a_caption_cannot_break_the_message(self):
        """The caption carries a hook written by a language model. One bare
        '<' and Telegram drops the whole thing, so the caption would be the
        one part of the delivery that silently never arrives."""
        bot = _bot()
        bot._send_video(OWNER, self.video, "o <porão> da casa & o resto")
        text = bot.client.texts_to(OWNER)
        self.assertIn("&lt;porão&gt;", text)
        self.assertIn("&amp;", text)

    def test_a_video_that_did_not_send_gets_no_caption(self):
        """A caption with no video above it reads as a delivery that half
        happened."""
        bot = GrowthBot(
            FakeClient(upload_succeeds=False),
            {OWNER},
            runner=lambda *a, **k: {},
        )
        bot._send_video(OWNER, self.video, "a legenda")
        self.assertNotIn("a legenda", bot.client.texts_to(OWNER))

    def test_an_empty_caption_sends_nothing(self):
        bot = _bot()
        bot._send_video(OWNER, self.video, "   ")
        self.assertEqual(bot.client.messages, [])

    def test_a_caption_longer_than_a_telegram_message_is_trimmed(self):
        """Over 4096 characters Telegram rejects the message outright."""
        bot = _bot()
        bot._send_video(OWNER, self.video, "x" * 9000)
        for _, text in bot.client.messages:
            self.assertLess(len(text), 4096)


class TestDeletingAfterDelivery(unittest.TestCase):
    """What the chat is told about the disk. Every test here was unreachable
    until FakeClient.send_video started returning True."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def _record(self, name="final-1.mp4", size=4096):
        path = self.folder / name
        path.write_bytes(b"v" * size)
        return {
            "status": "succeeded",
            "files": [str(path)],
            "caption": "c",
            "task_id": "",
        }, path

    def _deliver(self, record, purge, upload_succeeds=True):
        client = FakeClient(upload_succeeds=upload_succeeds)
        bot = GrowthBot(
            client,
            {OWNER},
            runner=lambda *a, **k: {"succeeded": 1, "total": 1, "records": [record]},
        )
        job = bot_module.RenderJob(niche_id="ghost-stories", count=1, chat_id=OWNER)
        with patch.object(bot, "_deletion_enabled", return_value=True):
            with patch("growth.cleanup.purge_delivered", side_effect=purge):
                bot._report(job, {"succeeded": 1, "total": 1, "records": [record]})
        return bot, client

    def test_a_file_that_is_gone_is_reported_as_deleted(self):
        record, path = self._record()

        def purge(row):
            path.unlink()
            return 4096

        _, client = self._deliver(record, purge)
        self.assertIn("Apaguei do servidor 1", client.texts_to(OWNER))

    def test_an_empty_file_that_was_deleted_is_not_reported_as_kept(self):
        """A zero-byte file frees no bytes and really was removed. Judging on
        the byte count sent the owner to inspect an already-clean disk."""
        record, path = self._record(size=0)

        def purge(row):
            path.unlink()
            return 0

        _, client = self._deliver(record, purge)
        text = client.texts_to(OWNER)
        self.assertIn("Apaguei do servidor 1", text)
        self.assertNotIn("não consegui apagar nada", text)

    def test_a_file_still_on_disk_is_never_reported_as_deleted(self):
        """The message this replaced: '1 vídeo(s) … e liberei 0.0 MB' with the
        file still there."""
        record, path = self._record()
        _, client = self._deliver(record, lambda row: 0)
        text = client.texts_to(OWNER)
        self.assertTrue(path.is_file())
        self.assertIn("não consegui apagar nada", text)
        self.assertNotIn("Apaguei do servidor", text)

    def test_a_real_delete_under_a_tenth_of_a_megabyte_is_not_called_zero(self):
        record, path = self._record(size=2048)

        def purge(row):
            path.unlink()
            return 2048

        _, client = self._deliver(record, purge)
        self.assertNotIn("0.0 MB", client.texts_to(OWNER))

    def test_an_upload_that_failed_deletes_nothing(self):
        """A failed send leaves the server holding the only copy."""
        record, path = self._record()
        calls = []
        _, client = self._deliver(
            record, lambda row: calls.append(row) or 0, upload_succeeds=False
        )
        self.assertEqual(calls, [], "it purged a video the chat never received")
        self.assertTrue(path.is_file())

    def test_a_purge_that_raises_is_reported_rather_than_swallowed(self):
        record, path = self._record()

        def purge(row):
            raise OSError("read-only filesystem")

        _, client = self._deliver(record, purge)
        self.assertIn("não consegui apagar nada", client.texts_to(OWNER))


class TestAutoCommand(unittest.TestCase):
    """The owner has to be able to see and change the cadence from the phone;
    the server is the one place he will not be."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _bot(self):
        return GrowthBot(
            FakeClient(),
            {OWNER},
            runner=lambda *a, **k: {"succeeded": 0, "total": 0, "records": []},
            schedule=_schedule(self.tmp.name),
        )

    def test_it_reports_the_state(self):
        reply = self._bot()._cmd_auto(OWNER, [])
        self.assertIn("12h", reply)

    def test_off_then_on_round_trips(self):
        bot = self._bot()
        bot._cmd_auto(OWNER, ["off"])
        self.assertFalse(bot.schedule.enabled)
        bot._cmd_auto(OWNER, ["on"])
        self.assertTrue(bot.schedule.enabled)

    def test_an_interval_is_accepted_with_or_without_the_h(self):
        for argument in ("8", "8h"):
            bot = self._bot()
            bot._cmd_auto(OWNER, [argument])
            self.assertEqual(bot.schedule.interval_hours, 8.0)

    def test_a_clamped_interval_is_not_stored_silently(self):
        """Asking for half an hour and being given one, without being told, is
        the kind of thing discovered weeks later from the output."""
        from growth.schedule import MIN_INTERVAL_HOURS

        bot = self._bot()
        reply = bot._cmd_auto(OWNER, ["30min"])
        self.assertEqual(bot.schedule.interval_hours, MIN_INTERVAL_HOURS)
        # The asked-for value has to appear, not just the stored one. "1h"
        # alone is already in describe(), so deleting the whole notice left
        # this test green -- on the half it is named for.
        self.assertIn("30min", reply)
        self.assertIn("1h", reply)

    def test_minutes_are_accepted_in_the_spellings_people_use(self):
        """The hours-only form could not express a sub-hour cadence at all,
        and a bare 30 means thirty HOURS."""
        for text, hours in (("90min", 1.5), ("45m", 0.75), ("2h", 2.0)):
            with self.subTest(text):
                from growth.schedule import parse_interval

                self.assertAlmostEqual(parse_interval(text), hours)

    def test_an_hourly_cadence_is_allowed_and_says_what_it_costs(self):
        """The machine keeps up below four hours; the content behind it does
        not, and every video is posted by hand. Done as asked, with the cost
        said out loud rather than refused."""
        bot = self._bot()
        reply = bot._cmd_auto(OWNER, ["1h"])
        self.assertEqual(bot.schedule.interval_hours, 1.0)
        self.assertIn("24", reply)          # videos a day
        self.assertIn("à mão", reply)       # you post every one of them
        self.assertIn("repete assunto", reply)
        self.assertIn("/auto 12h", reply)   # the way back

    def test_the_sustainable_cadence_gets_no_lecture(self):
        """A warning on the default would be noise on every change."""
        bot = self._bot()
        reply = bot._cmd_auto(OWNER, ["12h"])
        self.assertNotIn("vale saber o que vem", reply)

    def test_a_config_key_can_turn_automatic_production_off(self):
        """/auto off was the only switch, and it writes to a state file. A box
        whose storage/ was cleared, or one being set up, would start a
        twenty-minute render two minutes after any restart with no way to say
        no from the server."""
        from growth.schedule import Schedule

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        off = Schedule(
            state_path=Path(folder.name) / "off.json", default_enabled=False
        )
        on = Schedule(state_path=Path(folder.name) / "on.json", default_enabled=True)
        self.assertFalse(off.enabled)
        self.assertTrue(on.enabled)

    def test_a_saved_state_beats_the_config_default(self):
        """Turning it on from the chat has to survive, or the config key would
        silently undo the owner's own /auto on at every restart."""
        from growth.schedule import Schedule

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "s.json"
        Schedule(state_path=path, default_enabled=False).enable(chat_id=OWNER)
        self.assertTrue(Schedule(state_path=path, default_enabled=False).enabled)

    def test_an_unreadable_config_leaves_production_on(self):
        """The opposite direction from the deletion setting, deliberately: a
        render nobody asked for costs twenty minutes, a video deleted by
        mistake is gone."""
        from growth.configure import auto_produce_default

        with patch("growth.configure.load_app_config", return_value=None):
            self.assertTrue(auto_produce_default())

    def test_the_pause_threshold_is_three(self):
        """Every other test derives its expectation from the constant, so the
        suite followed it wherever it went: raising it to four changed nothing
        anywhere. The number is policy -- three batches is a day and a half of
        an empty channel -- so it is pinned here."""
        from growth.schedule import AUTO_PAUSE_FAILURES

        self.assertEqual(AUTO_PAUSE_FAILURES, 3)

    def test_nonsense_gets_usage_rather_than_a_traceback(self):
        reply = self._bot()._cmd_auto(OWNER, ["banana"])
        self.assertIn("/auto", reply)

    def test_turning_it_on_adopts_the_asking_chat(self):
        """Otherwise /auto on, on a server whose config never listed an id,
        would enable a cadence with nowhere to send to."""
        bot = GrowthBot(
            FakeClient(),
            {OWNER},
            runner=lambda *a, **k: {"succeeded": 0, "total": 0, "records": []},
            schedule=_schedule(self.tmp.name, chat_id=0),
        )
        bot._cmd_auto(OWNER, ["on"])
        self.assertEqual(bot.schedule.chat_id, OWNER)

    def test_it_is_registered_as_a_command(self):
        self.assertIn("/auto", GrowthBot.COMMANDS)

    def test_the_help_text_mentions_it(self):
        """A command nobody is told about does not exist."""
        self.assertIn("/auto", self._bot()._cmd_start(OWNER, []))

    def test_without_a_schedule_it_explains_rather_than_crashes(self):
        reply = _bot()._cmd_auto(OWNER, [])
        self.assertTrue(reply)


class TestAutomaticPrune(unittest.TestCase):
    """Deleting on delivery cannot reach a render that was never delivered, so
    something has to collect those. On a box producing twice a day for a
    month, that something cannot be a person."""

    def test_it_is_due_at_startup(self):
        """The machine most likely to be out of space is the one nobody has
        logged into for a month, which is also the one that just rebooted."""
        self.assertTrue(_bot()._prune_is_due())

    def test_it_is_not_due_again_straight_away(self):
        bot = _bot()
        bot._last_prune = time.monotonic()
        self.assertFalse(bot._prune_is_due())

    def test_it_is_due_again_after_the_interval(self):
        bot = _bot()
        bot._last_prune = time.monotonic() - bot_module.PRUNE_EVERY_SECONDS - 1
        self.assertTrue(bot._prune_is_due())

    def test_a_tick_marks_it_before_running_it(self):
        """Marked after instead, a prune that hung or failed would be retried
        every minute for as long as it kept failing."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bot = GrowthBot(
            FakeClient(),
            {OWNER},
            runner=lambda *a, **k: {"succeeded": 0, "total": 0, "records": []},
            schedule=_schedule(tmp.name),
        )
        with patch.object(bot, "_run_prune") as prune:
            bot._scheduler_tick()
        self.assertTrue(prune.called)
        self.assertNotEqual(bot._last_prune, 0.0)

    def test_a_tick_that_prunes_does_not_also_start_a_render(self):
        """Walking every task directory while a render writes scenes into one
        makes both slower; the slot is claimed off the clock, so it waits."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        started = []
        bot = GrowthBot(
            FakeClient(),
            {OWNER},
            runner=lambda niche_id, count, **_: started.append(niche_id)
            or {"succeeded": 1, "total": 1, "records": []},
            schedule=_schedule(tmp.name),
        )
        with patch.object(bot, "_run_prune"):
            bot._scheduler_tick()
        self.assertEqual(started, [])

    def _drive_prune(self, bot, before, after, returncode=0):
        """Run _run_prune with the disk appearing to shrink by before-after.

        The report is keyed on the REAL tasks root, which is what the code
        reads. Keyed on an invented name the arithmetic silently saw zero on
        both sides, so these tests passed while measuring nothing.
        """
        from growth.cleanup import TASKS_DIR

        root = str(TASKS_DIR)
        other = str(bot_module.REPO_ROOT / "storage" / "growth" / "out")
        sizes = iter(
            [
                {root: before, other: 10_000, "total": before + 10_000},
                {root: after, other: 10_000, "total": after + 10_000},
            ]
        )
        completed = unittest.mock.Mock(returncode=returncode, stdout="", stderr="")
        with patch("growth.cleanup.disk_report", side_effect=lambda: next(sizes)):
            with patch("subprocess.run", return_value=completed):
                bot._run_prune(OWNER)

    def test_a_small_reclaim_is_not_announced(self):
        """A line in the chat every day reporting nothing is how an operator
        learns to skim past the ones that matter."""
        bot = _bot()
        self._drive_prune(bot, 1000, 0)
        self.assertEqual(bot.client.messages, [])

    def test_a_large_reclaim_is_announced(self):
        bot = _bot()
        self._drive_prune(bot, bot_module.PRUNE_REPORT_BYTES * 2, 0)
        self.assertIn("MB", bot.client.texts_to(OWNER))

    def test_space_freed_in_another_root_is_not_claimed_as_its_own(self):
        """prune only ever walks storage/tasks. A delivery purge removing a
        large video from storage/growth/out in the same window was reported to
        the owner as the cleanup's own work."""
        bot = _bot()
        from growth.cleanup import TASKS_DIR

        root = str(TASKS_DIR)
        other = str(bot_module.REPO_ROOT / "storage" / "growth" / "out")
        huge = bot_module.PRUNE_REPORT_BYTES * 6
        sizes = iter(
            [
                {root: 1000, other: huge, "total": 1000 + huge},
                {root: 1000, other: 0, "total": 1000},
            ]
        )
        completed = unittest.mock.Mock(returncode=0, stdout="", stderr="")
        with patch("growth.cleanup.disk_report", side_effect=lambda: next(sizes)):
            with patch("subprocess.run", return_value=completed):
                bot._run_prune(OWNER)
        self.assertEqual(bot.client.messages, [], "it claimed another root's delete")

    def test_a_real_reclaim_is_still_reported_when_another_root_grows(self):
        """The mirror image: a render filing a large cut into out/ between the
        two measurements used to hide a real reclaim behind max(..., 0)."""
        bot = _bot()
        from growth.cleanup import TASKS_DIR

        root = str(TASKS_DIR)
        other = str(bot_module.REPO_ROOT / "storage" / "growth" / "out")
        big = bot_module.PRUNE_REPORT_BYTES * 4
        sizes = iter(
            [
                {root: big, other: 0, "total": big},
                {root: 0, other: big * 2, "total": big * 2},
            ]
        )
        completed = unittest.mock.Mock(returncode=0, stdout="", stderr="")
        with patch("growth.cleanup.disk_report", side_effect=lambda: next(sizes)):
            with patch("subprocess.run", return_value=completed):
                bot._run_prune(OWNER)
        self.assertIn("MB", bot.client.texts_to(OWNER))

    def test_it_actually_runs_growth_prune_with_yes(self):
        """The argv is the whole contract with the subprocess. Swapping it for
        `growth doctor`, dropping --yes, losing cwd or losing the timeout were
        each invisible: both other tests patch subprocess.run and assert only
        on what the fake returned."""
        bot = _bot()
        seen = {}

        def fake_run(command, **kwargs):
            seen["command"] = list(command)
            seen["kwargs"] = kwargs
            return unittest.mock.Mock(returncode=0, stdout="", stderr="")

        with patch("growth.cleanup.disk_report", return_value={}):
            with patch("subprocess.run", side_effect=fake_run):
                bot._run_prune(OWNER)

        self.assertEqual(seen["command"][1:], ["-m", "growth", "prune", "--yes"])
        self.assertEqual(seen["command"][0], sys.executable)
        self.assertEqual(seen["kwargs"].get("cwd"), bot_module.REPO_ROOT)
        self.assertEqual(seen["kwargs"].get("timeout"), bot_module.PRUNE_TIMEOUT)

    def test_it_does_not_pass_include_foreign(self):
        """storage/tasks is shared with the api and webui, which serve a task
        directory as the only copy of its video. The unattended prune must
        never be the thing that decides those are expendable."""
        bot = _bot()
        seen = []

        def fake_run(command, **kwargs):
            seen.extend(command)
            return unittest.mock.Mock(returncode=0, stdout="", stderr="")

        with patch("growth.cleanup.disk_report", return_value={}):
            with patch("subprocess.run", side_effect=fake_run):
                bot._run_prune(OWNER)
        self.assertNotIn("--include-foreign", seen)

    def test_the_daily_interval_is_a_day(self):
        """Set to a minute, the suite stayed green and the box would walk every
        task directory every minute."""
        self.assertEqual(bot_module.PRUNE_EVERY_SECONDS, 24 * 3600)

    def test_a_prune_that_fails_does_not_raise(self):
        """It runs on a thread of its own, and the one thing worse than a full
        disk is a full disk and a dead scheduler."""
        bot = _bot()
        with patch("subprocess.run", side_effect=OSError("no exec")):
            bot._run_prune(OWNER)  # must simply return

    def test_a_prune_that_times_out_does_not_raise(self):
        bot = _bot()
        import subprocess as sp

        with patch("subprocess.run", side_effect=sp.TimeoutExpired("prune", 1)):
            bot._run_prune(OWNER)


if __name__ == "__main__":
    unittest.main()
