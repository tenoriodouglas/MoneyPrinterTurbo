"""Drive the pipeline from Telegram, and receive the videos there.

A render takes twenty minutes on a small server and produces a file you have
to watch before deciding anything. Doing that over SSH means being at a
computer; doing it over Telegram means a phone. The bot starts batches,
reports what the engine is doing, and sends each finished video to the chat
that asked for it.

It polls rather than serving a webhook, so the host needs no open port, no
domain and no certificate. That matters on a free-tier VPS, where opening a
port is the fiddliest part of the setup.
"""

from __future__ import annotations

import html
import json
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests
from loguru import logger

from growth.configure import AUTO_PRODUCE_KEY as _CONFIGURE_AUTO_KEY
from growth.configure import auto_produce_default, load_app_config
from growth.doctor import FAIL as CHECK_FAIL
from growth.doctor import OK as CHECK_OK
from growth.niche import NicheError, load_all_niches, load_niche
from growth.plan import PlanError, create_plan, scene_count
from growth.produce import REPO_ROOT, ProduceError, produce
from growth.progress import ProgressTracker
from growth.review import FAIL, review_all
from growth.schedule import (
    MAX_INTERVAL_HOURS,
    MIN_INTERVAL_HOURS,
    SUSTAINABLE_INTERVAL_HOURS,
    Schedule,
    interval_label,
    parse_interval,
)

API_ROOT = "https://api.telegram.org"
# Bots may upload at most 50 MB. A 90-second vertical video lands near 24 MB,
# so the ceiling is only reached by long-form cuts.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# Long-poll window. Telegram holds the request open until an update arrives.
POLL_TIMEOUT = 30
# Uploading tens of megabytes over a home-grade uplink is not quick.
UPLOAD_TIMEOUT = 600
# Back-off after a network failure, so a flapping connection does not spin.
RETRY_DELAY = 5
# Rejections in a row before giving up. A couple of retries cover a webhook
# being removed as the bot starts; beyond that the cause is not transient.
MAX_REJECTIONS = 3
# How often to speak up unprompted while a render runs, and how often to check
# whether it is time to. The final render phase can go twelve minutes without
# printing a single line, and silence that long reads as a crash.
HEARTBEAT_SECONDS = 300
HEARTBEAT_TICK = 15
# Scenes between updates while images are being drawn. One message per scene
# would be twenty in seven minutes; the phase change alone would report 0/20
# and then say nothing until the next phase.
SCENES_PER_REPORT = 5
# The checks call three providers; a slow one must not hang the thread.
DOCTOR_TIMEOUT = 120
# How often the scheduler looks at the clock. A slot is hours wide, so a minute
# of slack is invisible in the cadence, and a thread that wakes once a minute
# costs nothing on a box whose real work is a twenty-minute render.
SCHEDULER_TICK = 60

# How often the bot reclaims the disk by itself, and how long that may take.
#
# Delivery already removes a video once it reaches the chat, but it cannot
# touch what never got delivered: the working directory of a render that
# failed. Those are kept on purpose -- they are the only diagnostic evidence
# there is, since the engine logs to a terminal nobody is attached to -- so
# something has to collect them eventually. `growth prune` does, and its own
# idle floor is what decides when a directory is cold enough to take.
#
# Daily rather than hourly because that is the timescale the disk fills on,
# and because the walk costs a stat per file in every task directory.
PRUNE_EVERY_SECONDS = 24 * 3600
PRUNE_TIMEOUT = 600
# Below this, freeing space is housekeeping and saying so is noise. A line in
# the chat every single day, reporting nothing worth reading, is how an
# operator learns to skim past the messages that do matter.
PRUNE_REPORT_BYTES = 50 * 1024 * 1024

# Config key, in the [app] table of config.toml, that keeps delivered videos on
# the server instead of deleting them:
#
#     [app]
#     delete_after_send = false
#
# Default on. A render leaves far more behind than the file that gets sent —
# the task directory keeps the intermediate cut, the narration, the subtitles
# and every generated scene — and on a free-tier disk a week of that fills the
# machine. Turning it off is for a server used as the archive; the copy in the
# chat is the archive otherwise.
DELETE_AFTER_SEND_KEY = "delete_after_send"

# Config key, in the [app] table, that decides whether unattended production
# is on when there is no saved schedule state yet:
#
#     [app]
#     auto_produce = false
#
# Default on, because the feature is videos arriving without being asked for.
# The switch exists because /auto off was the only one, and it writes to a
# state file: a box whose storage/ was cleared, or one being set up, would
# start a twenty-minute render two minutes after any restart with no way to
# say no from the server. Once the state file exists it wins over this.
AUTO_PRODUCE_KEY = _CONFIGURE_AUTO_KEY
# Anything else, including a missing key, reads as on.
_FALSE_WORDS = frozenset({"0", "false", "no", "off", "nao", "não"})


class BotError(RuntimeError):
    """Raised when the bot cannot start or cannot reach Telegram."""


# Phases worth interrupting someone for. The four before these take about
# two minutes together, so announcing each would be noise.
NOTABLE_PHASES = frozenset({"materials", "combining", "rendering"})

# The engine records one of these on a failed task. Naming the stage in the
# chat is the difference between a fixable message and a shrug: there is no
# log file to fall back on, since the only loguru sink is the terminal and the
# bot runs the engine quietly.
STAGE_NAMES: dict[str, str] = {
    "preflight": "conferência da configuração",
    "script": "escrita do roteiro",
    "terms": "escolha das cenas",
    "audio": "gravação da narração",
    "materials": "geração das imagens",
    "video": "montagem do vídeo",
    "pipeline": "execução da tarefa",
    "runtime": "execução da tarefa",
    "unknown": "etapa não identificada",
}
# Room for the heading and a couple of records inside Telegram's 4096 limit.
MAX_ERROR_CHARS = 700
MAX_FAILURES_SHOWN = 3

# The pack that carries an arbitrary theme: it supplies the format, the voice
# and the guardrails, while the theme typed in the chat supplies the subject.
FREE_THEME_NICHE = "free-theme"
# Same pack, narrated in the other market's language. Which one a theme gets
# is a choice, not a default: the operator runs both, and a video in the wrong
# language is only noticed after twenty minutes of render.
FREE_THEME_NICHE_PT = "free-theme-pt"
# Words that pick the Portuguese pack, matched case-insensitively as the first
# argument. "pt" alone is also a plausible theme, so a bare "/tema pt" is
# treated as a language with no subject and asks for one.
PT_FLAGS = frozenset({"pt", "pt-br", "ptbr", "br", "portugues", "português"})
# Short enough to be a typo, long enough to be a pasted article: neither is a
# subject, and both waste twenty minutes of render.
MIN_THEME_CHARS = 3
MAX_THEME_CHARS = 200

# Messages that are a reply to the bot rather than a request for a video.
# Matched whole, lowercased and stripped of trailing punctuation, so a
# subject that merely contains one of these words is unaffected.
_SMALL_TALK = frozenset({
    "ok", "okay", "oka", "beleza", "blz", "valeu", "vlw", "obrigado",
    "obrigada", "obg", "thanks", "thx", "oi", "ola", "olá", "eai", "e ai",
    "e aí", "bom dia", "boa tarde", "boa noite", "tudo bem", "show",
    "legal", "perfeito", "isso", "sim", "nao", "não", "no", "yes",
    "top", "massa", "boa", "certo", "entendi", "ata", "ah", "hm", "hmm",
    "👍", "👌", "🙏", "❤️", "😂", "🔥",
})

# Words and letters that appear in Portuguese and effectively never in an
# English sentence of the same length. Used only to pick which free-theme
# pack a plain message gets, where guessing wrong costs a twenty-minute
# render narrated in the wrong language.
_PT_MARKERS = frozenset({
    "a", "o", "as", "os", "um", "uma", "de", "do", "da", "dos", "das", "em",
    "no", "na", "nos", "nas", "que", "para", "pra", "por", "com", "sem",
    "sobre", "e", "ou", "mas", "se", "quando", "onde", "como", "porque",
    "história", "historia", "histórias", "historias", "lenda", "lendas",
    "assombração", "assombracao", "causo", "causos", "medo", "noite",
    "velho", "velha", "antigo", "antiga", "cidade", "casa", "estrada",
    "faz", "fazer", "quero", "manda", "me",
})
_PT_LETTERS = frozenset("ãõáéíóúâêôàçÃÕÁÉÍÓÚÂÊÔÀÇ")


def _as_bool(value: Any, default: bool = True) -> bool:
    """Read a config flag. TOML gives a real bool; a hand-typed "false" is a
    string, and treating that as on would delete files the operator kept."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in _FALSE_WORDS


def _root_bytes(report: Any, root: str) -> int:
    """Bytes held under one storage root, from a disk report."""
    if not isinstance(report, dict):
        return 0
    value = report.get(root)
    # A bool is an int; a flag in the report is not a byte count.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(int(value), 0)


def _looks_portuguese(text: str) -> bool:
    """Which free-theme pack a plain message should use.

    Deliberately crude and biased toward Portuguese: the owner writes in it,
    and the two errors are not symmetrical. A Portuguese subject narrated in
    English is a wasted render on the wrong channel; an English subject
    narrated in Portuguese is the same, but the owner can say so in the next
    message, whereas he would have to notice the first one himself. Anyone
    who wants certainty has /tema, where the language is explicit.
    """
    if any(letter in _PT_LETTERS for letter in text):
        return True
    words = [word.strip(".,!?;:\"'()").lower() for word in text.split()]
    return any(word in _PT_MARKERS for word in words)


def _record_files_are_gone(record: dict[str, Any]) -> bool:
    """Whether every file a delivered row names has left the server.

    The honest test of a delete, where the byte count is not: an empty file
    and a file another hard link still holds both free nothing and are both
    genuinely removed.
    """
    for entry in record.get("files") or []:
        try:
            if Path(str(entry)).exists():
                return False
        except (OSError, ValueError):
            # Unreadable is not proof of removal, and this decides what the
            # chat is told about the disk.
            return False
    return True


def _succeeded_count(result: Any) -> int:
    """How many videos a batch produced, read defensively.

    This number decides whether the schedule counts a failure, so an
    unreadable one reads as none rather than raising on the render thread.
    """
    if not isinstance(result, dict):
        return 0
    try:
        return max(int(result.get("succeeded", 0)), 0)
    except (TypeError, ValueError):
        return 0


def _mb(size: float) -> str:
    """Bytes as megabytes. Disk talk in bytes is unreadable on a phone."""
    return f"{size / 1024 / 1024:.1f}"


def _short_path(name: str) -> str:
    """A storage root as the docs name it: storage/tasks, not its full path.

    disk_report keys are absolute, which on a phone wraps over two lines and
    repeats the same prefix on each row. A path outside the repo is left
    whole, because then the prefix is the news.
    """
    try:
        return str(Path(name).relative_to(REPO_ROOT))
    except ValueError:
        return name


@dataclass(frozen=True)
class _Check:
    """One row of the doctor's json output."""

    name: str
    status: str
    detail: str
    fix: str = ""


@dataclass
class RenderJob:
    """One batch, tracked so /status can answer while it runs."""

    niche_id: str
    count: int
    chat_id: int
    # Free subject for this batch, empty when the pack decides the subject.
    theme: str = ""
    # Nobody asked for this one: it came from the cadence. The outcome has to
    # go back to the schedule, which is the only thing that can notice a
    # configuration producing nothing twice a day.
    scheduled: bool = False
    tracker: ProgressTracker = field(default_factory=ProgressTracker)
    started_at: float = field(default_factory=time.monotonic)
    # When the chat last heard anything, so the heartbeat stays quiet while
    # phase changes are already carrying the news.
    last_report: float = field(default_factory=time.monotonic)
    # Scene count at the last update, so one is never sent twice.
    scenes_reported: int = 0
    # Set by the log watcher, cleared by the thread that does the talking.
    report_pending: bool = False
    # Rendering is done; the files are being uploaded, which also takes a while.
    delivering: bool = False

    @property
    def elapsed_seconds(self) -> float:
        return time.monotonic() - self.started_at

    @property
    def elapsed_minutes(self) -> float:
        return self.elapsed_seconds / 60


class TelegramClient:
    """The slice of the Bot API this needs, over plain HTTP."""

    def __init__(self, token: str):
        if not token.strip():
            raise BotError("the telegram bot token is empty")
        self._base = f"{API_ROOT}/bot{token.strip()}"

    def _call(
        self, method: str, *, http_timeout: int = 30, **payload: Any
    ) -> dict[str, Any]:
        """Call one Bot API method.

        The HTTP timeout is named apart from the payload because getUpdates
        takes a Telegram parameter also called ``timeout``: sharing the name
        made the two collide as soon as the first poll ran.
        """
        response = requests.post(
            f"{self._base}/{method}", data=payload, timeout=http_timeout
        )
        body = response.json()
        # A proxy or captive portal can answer with valid JSON that is not an
        # object. Left alone, .get() would raise AttributeError past every
        # handler that expects a BotError, and kill the thread that called it.
        if not isinstance(body, dict):
            raise BotError(f"{method}: the api returned {type(body).__name__}, not an object")
        if not body.get("ok"):
            # The description names the cause; the token must never be echoed.
            raise BotError(f"{method}: {body.get('description', 'unknown error')}")
        return body.get("result", {})

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe")

    def get_webhook_info(self) -> dict[str, Any]:
        result = self._call("getWebhookInfo")
        return result if isinstance(result, dict) else {}

    def delete_webhook(self) -> None:
        """Telegram refuses getUpdates while a webhook is registered."""
        self._call("deleteWebhook")

    def get_updates(self, offset: int | None) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": POLL_TIMEOUT}
        if offset is not None:
            payload["offset"] = offset
        # Wait longer than the long poll itself, or every poll would time out.
        result = self._call(
            "getUpdates", http_timeout=POLL_TIMEOUT + 15, **payload
        )
        return result if isinstance(result, list) else []

    def send_message(self, chat_id: int, text: str) -> None:
        self._call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML")

    def send_video(self, chat_id: int, path: Path, caption: str = "") -> bool:
        """Upload a rendered video. True only when the bytes themselves went.

        False means the chat was told where the file is instead of being given
        it, which leaves the copy on the server the only one in existence. The
        caller needs to tell the two apart before deleting anything.
        """
        size = path.stat().st_size
        if size > MAX_UPLOAD_BYTES:
            self.send_message(
                chat_id,
                f"📦 {html.escape(path.name)} tem {size / 1024 / 1024:.0f} MB e o "
                f"telegram só deixa um bot enviar {MAX_UPLOAD_BYTES // 1024 // 1024} MB.\n"
                f"Ele está no servidor em <code>{html.escape(str(path))}</code>\n"
                "📥 Esse eu guardo — baixa por SSH quando puder.",
            )
            return False
        with path.open("rb") as handle:
            response = requests.post(
                f"{self._base}/sendVideo",
                data={
                    "chat_id": chat_id,
                    "caption": caption[:1024],
                    "supports_streaming": True,
                },
                files={"video": (path.name, handle, "video/mp4")},
                timeout=UPLOAD_TIMEOUT,
            )
        body = response.json()
        # Same reason as _call: a proxy or captive portal can answer with valid
        # JSON that is not an object, and .get() on that raises AttributeError
        # past every handler that is waiting for a BotError.
        if not isinstance(body, dict):
            raise BotError(
                f"sendVideo: the api returned {type(body).__name__}, not an object"
            )
        if not body.get("ok"):
            raise BotError(f"sendVideo: {body.get('description', 'unknown error')}")
        # An ok flag with no message behind it is not a delivery. This return
        # value is the sole authority for deleting the only copy of the video
        # off the server, so it asks for the message Telegram says it created
        # rather than taking the flag's word for it.
        result = body.get("result")
        if not isinstance(result, dict) or not result.get("message_id"):
            raise BotError("sendVideo: the api answered ok but created no message")
        return True


class GrowthBot:
    """Command handling and the one-batch-at-a-time render queue."""

    def __init__(
        self,
        client: TelegramClient,
        allowed_users: set[int],
        runner: Callable[..., dict[str, Any]] | None = None,
        schedule: Schedule | None = None,
    ):
        self.client = client
        self.allowed_users = allowed_users
        # Injected so the render can be exercised without spending twenty
        # minutes and an api quota.
        self._runner = runner or self._render
        # Optional, and None in every test that only drives commands: a bot
        # without one simply never starts a batch nobody asked for.
        self.schedule = schedule
        self._job: RenderJob | None = None
        self._lock = threading.Lock()
        # Handed out by start_scheduler so a caller — a test, a shutdown — can
        # end that thread without waiting out a tick.
        self._stop_scheduler = threading.Event()
        # "Nowhere to deliver" stays true until somebody messages the bot, so
        # it is worth one line in the journal rather than one every minute.
        self._warned_without_chat = False
        # Monotonic, and 0.0 means never: see _prune_is_due. Deliberately not
        # persisted. A restart running one extra prune is harmless, because
        # prune only takes directories that have been cold for days, while
        # persisting it risks a state file saying the disk was cleaned on a
        # machine that has since been rebuilt.
        self._last_prune = 0.0
        # start_scheduler is idempotent; see there.
        self._scheduler_started = False
        # The key that stops the deleting is worth saying once, with the first
        # delete. Repeating it on every batch would train him to skip the line.
        self._explained_deletion = False

    # -- rendering ---------------------------------------------------------

    def _render(
        self,
        niche_id: str,
        count: int,
        on_line: Callable[[str], None] | None = None,
        theme: str = "",
    ) -> dict[str, Any]:
        # The theme is read off the running job rather than handed to the
        # runner. The runner is injectable and every stand-in for it declares
        # exactly these three parameters, so an extra argument at that call
        # would break each one; the job already carries the theme, and this
        # runs on the same object that holds the job.
        job = self._job
        theme = theme or (job.theme if job else "")
        # Planning runs in this process, unlike the render, which is a fresh
        # subprocess. Without this the bot would keep calling the provider
        # configured when it started, however many times the file changed.
        plan = create_plan(
            niche_id,
            count=count,
            app_config=load_app_config(),
            theme=theme or None,
        )
        return produce(
            Path(plan["plan_file"]).parent, quiet=True, on_line=on_line
        )

    def _theme_line(self, job: RenderJob) -> str:
        """The subject line for a free-theme job, escaped: a person typed it."""
        return f"\n🎯 tema: {html.escape(job.theme)}" if job.theme else ""

    def _progress_report(self, job: RenderJob) -> None:
        """Tell the chat where the render is, and reset the heartbeat clock.

        The clock is reset only on a message that actually went out. Resetting
        on the attempt would let one failed send buy another five minutes of
        silence, which is the thing this is here to prevent.
        """
        progress = job.tracker.snapshot()
        sent = self._say(
            job.chat_id,
            f"⏳ {progress.describe()}\n🕐 já faz {job.elapsed_minutes:.0f} min",
        )
        if sent:
            job.last_report = time.monotonic()

    def _heartbeat(self, job: RenderJob, done: threading.Event) -> None:
        """Do all the talking for a running render, on a thread of its own.

        Two reasons it, and not the log watcher, sends every update. A stage
        can go twelve minutes without printing a line, and only a clock
        notices that. And the watcher runs on the thread draining the engine's
        stdout: a slow Telegram there stops that pipe being read, which stalls
        the engine and eats into its own timeout.
        """
        while not done.wait(HEARTBEAT_TICK):
            try:
                due = time.monotonic() - job.last_report >= HEARTBEAT_SECONDS
                if job.report_pending or due:
                    job.report_pending = False
                    self._progress_report(job)
            except Exception:  # this thread dying is the silence it prevents
                logger.exception("progress heartbeat failed")

    def _run_job(self, job: RenderJob) -> None:
        """Render, then report. Runs on its own thread, so nothing here may
        raise: an escaping exception would leave the chat waiting forever for
        a message that never comes."""
        def watch(line: str) -> None:
            """Note what the log said. Never sends: see _heartbeat."""
            if job.tracker.feed(line):
                if job.tracker.snapshot().phase in NOTABLE_PHASES:
                    job.report_pending = True
                return
            # Not a stage change, so the only news is another few scenes.
            drawn = job.tracker.snapshot().scenes_done
            if drawn >= job.scenes_reported + SCENES_PER_REPORT:
                job.scenes_reported = drawn
                job.report_pending = True

        done = threading.Event()
        # Zero until a batch is proven to have produced something. Every path
        # out of here that is not a finished report is a batch with no video in
        # it, and the schedule has to be told that, not left to guess.
        succeeded = 0
        try:
            # Started inside the guard: if the machine is out of threads, the
            # finally below still frees the queue. Leaving it outside would
            # wedge the bot on a job that is not running.
            threading.Thread(
                target=self._heartbeat, args=(job, done), daemon=True
            ).start()
            result = self._runner(job.niche_id, job.count, on_line=watch)
            done.set()
            job.delivering = True
            # Read here, before anything is delivered. How many videos the
            # batch produced is a fact about the RENDER; taking it from the
            # end of _report made it a fact about the delivery too, so a raise
            # anywhere after the uploads --- an unreadable config.toml inside
            # the purge was enough --- reported a batch that had just put a
            # video on the phone as having produced none. Three of those and
            # the schedule paused itself and told the owner no video came out,
            # while three videos sat in the chat above the message.
            succeeded = _succeeded_count(result)
            self._report(job, result)
        except (PlanError, ProduceError, NicheError) as exc:
            self._say(
                job.chat_id,
                f"❌ O render falhou 😕\n<code>{html.escape(str(exc))}</code>",
            )
        except Exception as exc:  # a crash must not take the bot down with it
            logger.exception("render job failed")
            self._say(
                job.chat_id,
                f"💥 Algo inesperado quebrou:\n<code>{html.escape(str(exc))}</code>",
            )
        finally:
            done.set()
            # Recorded BEFORE the queue is freed, which is the order that
            # makes "no job running" mean "this batch is fully accounted
            # for". The other way round, the next tick could claim a slot
            # while this batch's failure had not been counted yet, and a test
            # that waits for the queue to clear raced the state file write.
            # In the finally, not on the happy path: a batch that crashed
            # produced zero videos and has to count as a failure, or the
            # auto-pause never fires on the one failure mode that matters —
            # a broken key that burns two slots a day in silence.
            self._record_scheduled(job, succeeded)
            with self._lock:
                self._job = None

    def _report(self, job: RenderJob, result: Any) -> int:
        """Summarise the batch, deliver its files, and return how many came
        out. The count goes back to the schedule, so it is the report's answer
        rather than something the caller digs out of the result again."""
        if not isinstance(result, dict):
            raise BotError(f"the renderer returned {type(result).__name__}, not a result")
        succeeded = result.get("succeeded", 0)
        total = result.get("total", 0)
        if succeeded:
            self._say(
                job.chat_id,
                f"✅ <b>Prontinho!</b> {succeeded} de {total} vídeo(s) em "
                f"{job.elapsed_minutes:.0f} min."
                f"{self._theme_line(job)}\n📤 Mandando agora…",
            )
        else:
            self._say(
                job.chat_id,
                f"😕 Terminei em {job.elapsed_minutes:.0f} min e nenhum dos "
                f"{total} vídeo(s) saiu.{self._theme_line(job)}\n\n"
                + self._why_it_failed(result),
            )
        delivered: list[dict[str, Any]] = []
        for record in result.get("records", []):
            if record.get("status") != "succeeded":
                continue
            # A list, not a generator: every file is sent before the row is
            # judged, so one that cannot go does not cancel the ones after it.
            sent = [
                self._send_video(job.chat_id, Path(file_path), record.get("caption", ""))
                for file_path in record.get("files", [])
            ]
            # A row is only delivered when all of it is. Deleting a task
            # directory because one of its two cuts arrived would take the
            # other one with it.
            if sent and all(sent):
                delivered.append(record)

        # Last, after every upload and after the summary above: whatever goes
        # wrong in here, the chat has already been told the batch is done.
        self._purge_delivered(job.chat_id, delivered)
        try:
            return int(succeeded)
        except (TypeError, ValueError):
            # The engine always reports a number, but this value decides
            # whether the schedule counts a failure; unreadable reads as none.
            return 0

    def _missing_config(self, niche: Any) -> str:
        """Why this pack cannot render yet, or an empty string if it can.

        Local only, no network: this blocks the reply to /run, and the point
        is to answer in a second rather than promise twenty minutes and fail
        in five. The engine's own preflight is reused rather than restated,
        so the two cannot drift apart.
        """
        if niche.video.video_source != "openai_image":
            return ""
        from app.services.material import is_openai_image_enabled

        # From disk, not from the process: app/config reads config.toml once at
        # import, so a bot running since before the fix would refuse forever
        # and the only escape would be a restart.
        if is_openai_image_enabled(load_app_config()):
            return ""
        pack = html.escape(niche.id)
        return (
            f"⚙️ O pack <code>{pack}</code> desenha as próprias cenas, mas o "
            "endereço e o modelo de imagem ainda não estão no config.\n\n"
            "Rode uma vez no servidor:\n"
            f"<code>python -m growth config --niche {pack}</code>\n\n"
            "🔑 Se o provedor de texto também não estiver configurado, resolve "
            "os dois de uma vez:\n"
            f"<code>python -m growth config --llm pollinations --llm-key "
            f"&lt;sua-chave&gt; --niche {pack}</code>\n\n"
            "Depois manda <code>/doctor</code> aqui mesmo pra conferir.\n"
            "✅ Não precisa reiniciar o bot."
        )

    def _why_it_failed(self, result: dict[str, Any]) -> str:
        """Report the stage and reason the engine recorded, not a shrug.

        Both already travel in every record. Telling the operator to read a
        log was worse than useless: the only loguru sink is the terminal, so
        under the bot the engine's own output goes nowhere.
        """
        failed = [
            record
            for record in result.get("records", [])
            if record.get("status") != "succeeded"
        ]
        if not failed:
            return "Não consegui recuperar o motivo. Rode <code>python -m growth doctor</code>."

        lines: list[str] = []
        for record in failed[:MAX_FAILURES_SHOWN]:
            stage = str(record.get("failed_stage") or "unknown")
            reason = str(record.get("error") or "").strip() or "sem detalhe"
            if len(reason) > MAX_ERROR_CHARS:
                reason = reason[:MAX_ERROR_CHARS] + "…"
            lines.append(
                f"🧩 Parou em: <b>{html.escape(STAGE_NAMES.get(stage, stage))}</b>\n"
                f"<code>{html.escape(reason)}</code>"
            )
        if len(failed) > MAX_FAILURES_SHOWN:
            lines.append(f"…e mais {len(failed) - MAX_FAILURES_SHOWN} com falha.")
        lines.append("Depois de ajustar, <code>/doctor</code> confere sem gastar render.")
        return "\n\n".join(lines)

    def _send_video(self, chat_id: int, path: Path, caption: str) -> bool:
        """Send one video, and say whether its bytes reached the chat.

        Only a True here may be followed by a delete. A send that failed, and
        a file too big to upload that went out as a path, both leave the
        server holding the only copy — and an unknown answer from a client
        that reports nothing is read as a no, because a file kept by mistake
        costs disk and a file deleted by mistake is gone.
        """
        if not path.is_file():
            return False
        try:
            sent = bool(self.client.send_video(chat_id, path, caption))
        except (BotError, requests.RequestException) as exc:
            self._say(
                chat_id,
                f"⚠️ Não consegui enviar {html.escape(path.name)}: {html.escape(str(exc))}",
            )
            return False
        if sent:
            self._send_caption(chat_id, caption)
        return sent

    def _send_caption(self, chat_id: int, caption: str) -> None:
        """Repeat the caption as its own tap-to-copy message.

        It already rides along as the video's Telegram caption, which is the
        wrong shape for the job: a media caption is awkward to select on a
        phone and Telegram truncates it at 1024 characters. Posting is done by
        hand, twice a day, from that phone -- so the caption has to be one tap
        from the clipboard, and <code> is what Telegram renders that way.

        Never fails the delivery: the video is already there, and a caption
        that did not arrive is in captions.txt on the server either way.
        """
        text = (caption or "").strip()
        if not text:
            return
        # Telegram's own ceiling for a message is 4096; the fence and the line
        # above it need room, and a caption this long is a bug upstream anyway.
        if len(text) > 3500:
            text = text[:3500].rstrip() + "…"
        self._say(
            chat_id,
            "📋 <b>Legenda pra postar</b> — toca pra copiar:\n"
            f"<pre>{html.escape(text)}</pre>",
        )

    def _deletion_setting(self) -> bool | None:
        """The delete-after-send setting as the file has it, or None when the
        file itself could not be read.

        Those are two different answers and they cannot share one bool: "he
        asked me to keep everything" and "I cannot tell what he asked" read
        identically to a caller that only sees False, and /disk would then
        report a config.toml line it never managed to read.

        Read from disk every time, not from the process's snapshot: app/config
        caches at import and this process runs for days, so a value changed on
        the server would otherwise never be seen without a restart.
        """
        app_config = load_app_config()
        if app_config is None:
            return None
        # An absent key is the documented default, and the default is on. Only
        # an unreadable file is the unknown case.
        return _as_bool(app_config.get(DELETE_AFTER_SEND_KEY))

    def _deletion_enabled(self) -> bool:
        """Whether a delivered video may be taken off the server."""
        setting = self._deletion_setting()
        if setting is None:
            # Fail closed, and loudly. An unreadable config.toml is precisely
            # the moment the bot cannot see the setting that says "keep them",
            # and deleting then obeys a value nobody can read. Disk that fills
            # up is an afternoon of cleanup; the only copy of a video is gone.
            logger.warning(
                f"keeping the delivered files: config.toml is unreadable, so "
                f"{DELETE_AFTER_SEND_KEY} cannot be read"
            )
            return False
        return setting

    def _purge_delivered(self, chat_id: int, records: list[dict[str, Any]]) -> None:
        """Remove what the chat already has, and say how much that freed.

        Nothing here may raise: it runs on the render thread, after the chat
        has been promised a finished batch.
        """
        if not records or not self._deletion_enabled():
            return
        try:
            # Imported on use: a cleanup module that is missing or broken must
            # cost disk, not the delivery of the videos themselves.
            from growth.cleanup import purge_delivered
        except ImportError as exc:
            logger.warning(f"keeping the files, cleanup is unavailable: {exc}")
            return

        freed = 0
        removed = 0
        kept = 0
        broke = 0
        for record in records:
            try:
                freed += int(purge_delivered(record) or 0)
            except Exception:  # one unreadable row must not strand the rest
                logger.exception("could not purge a delivered record")
                broke += 1
                continue
            # Judged on whether the files are gone, not on the bytes returned.
            # Bytes were the wrong question twice over: a zero-byte file, and a
            # file whose content another link still holds, both free nothing and
            # both really were deleted --- so the chat told the owner it could
            # not delete anything and sent him to inspect a disk that was
            # already clean.
            if _record_files_are_gone(record):
                removed += 1
            else:
                kept += 1
        if not removed:
            # Claiming a delete that did not happen is worse than saying
            # nothing: the disk keeps filling while the chat says it is not.
            detail = f"{kept} ainda no disco" if kept else ""
            if broke:
                detail = f"{detail}, {broke} deram erro" if detail else f"{broke} deram erro"
            self._say(
                chat_id,
                "⚠️ Entreguei tudo, mas não consegui apagar nada do servidor"
                + (f" ({detail})" if detail else "")
                + ".\nVeja o espaço com /disk.",
            )
            return
        self._say(chat_id, self._freed_message(freed, removed, kept + broke))

    def _freed_message(self, freed: int, count: int, kept: int = 0) -> str:
        """Account for the delete. Silence here is indistinguishable from a
        bug the day he goes looking for a file and finds the folder empty."""
        # "0.0 MB" after a real delete reads as a bug. Under a tenth of a
        # megabyte is said in words instead of rounded away to a flat zero.
        size = f"liberei {_mb(freed)} MB" if freed >= 100_000 else "liberei pouca coisa"
        text = (
            f"🧹 Apaguei do servidor {count} vídeo(s) já entregue(s) aqui e {size}."
        )
        if kept:
            # Said out loud, because the disk still holds these: a report that
            # only counts the successes is the same lie in a smaller size.
            text += (
                f"\n📁 Outro(s) {kept} eu não consegui apagar — esse(s) "
                "continuam ocupando espaço. Confere com /disk."
            )
        if not self._explained_deletion:
            self._explained_deletion = True
            text += (
                "\n💾 Eles continuam aqui no telegram. Pra guardar também no "
                f"servidor, põe <code>{html.escape(DELETE_AFTER_SEND_KEY)} = false</code> "
                "em <code>[app]</code> no config.toml."
            )
        return text

    def _say(self, chat_id: int, text: str) -> bool:
        """Send, and say whether it arrived. Callers decide what a loss costs."""
        try:
            self.client.send_message(chat_id, text)
            return True
        except (BotError, requests.RequestException) as exc:
            logger.warning(f"could not reply to {chat_id}: {exc}")
            return False

    # -- the unattended cadence --------------------------------------------

    def start_scheduler(self) -> threading.Event:
        """Begin watching the clock for batches nobody asked for.

        Returns the event that stops the thread. A bot built without a
        schedule starts nothing and returns the same idle event, so callers
        need no special case for it.
        """
        if self.schedule is None:
            return self._stop_scheduler
        # Idempotent. A second call used to start a second loop over the same
        # stop event, which triples the tick rate and lets two ticks race the
        # prune check. run() calls it once today; nothing in the signature
        # said it had to.
        with self._lock:
            if self._scheduler_started:
                logger.warning("the scheduler is already running; ignoring")
                return self._stop_scheduler
            self._scheduler_started = True
        threading.Thread(target=self._scheduler_loop, daemon=True).start()
        return self._stop_scheduler

    def _scheduler_loop(self) -> None:
        """Tick until stopped. Daemon, so a Ctrl-C does not wait on it."""
        while not self._stop_scheduler.wait(SCHEDULER_TICK):
            try:
                self._scheduler_tick()
            except Exception:
                # Nothing restarts this thread and nobody is watching it, so
                # an escape here would end the whole feature in silence: the
                # videos would simply stop arriving, with no message to say so.
                logger.exception("the scheduler tick failed")

    def _prune_is_due(self) -> bool:
        """Whether it is time to reclaim the disk.

        Due at startup as well, because the machine most likely to be short of
        space is the one that has been producing unattended for a month, and
        that is also the one nobody has logged into to run it by hand.
        """
        if self._last_prune == 0.0:
            return True
        return time.monotonic() - self._last_prune >= PRUNE_EVERY_SECONDS

    def _run_prune(self, chat_id: int) -> None:
        """Reclaim what delivery cannot, and say so only if it mattered.

        A subprocess rather than a direct call, for the reason _run_doctor is
        one: cleanup reads the engine's config, and app/config caches it at
        import, so this long-lived process holds whatever config.toml said on
        the day it started. It also makes the result identical to the command
        the operator would run by hand.

        Nothing here may raise: it runs on a thread of its own, and the one
        thing worse than a full disk is a full disk plus a dead scheduler.
        """
        try:
            from growth.cleanup import TASKS_DIR, disk_report

            # Only the root prune touches. Summing both roots attributed
            # anything else that freed space in the window to the prune -- a
            # delivery purge removing a 300 MB video mid-run was reported as
            # "a faxina liberou 310 MB" -- and a render filing a large cut
            # into out/ between the two measurements hid a real 2 GB reclaim
            # behind max(..., 0) and said nothing at all.
            root = str(TASKS_DIR)
            before = _root_bytes(disk_report(), root)
            completed = subprocess.run(
                [sys.executable, "-m", "growth", "prune", "--yes"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=PRUNE_TIMEOUT,
            )
            if completed.returncode != 0:
                logger.warning(
                    f"automatic prune exited {completed.returncode}: "
                    f"{(completed.stderr or '').strip()[:300]}"
                )
            after = _root_bytes(disk_report(), root)
        except subprocess.TimeoutExpired:
            logger.warning("automatic prune timed out; it will run again tomorrow")
            return
        except Exception:
            logger.exception("automatic prune failed")
            return

        freed = max(before - after, 0)
        logger.info(f"automatic prune freed {freed} bytes")
        if freed < PRUNE_REPORT_BYTES:
            return
        self._say(
            chat_id,
            f"🧹 Faxina automática: liberei {_mb(freed)} MB de renders antigos "
            "que não chegaram a ser entregues.\n"
            "💾 Veja o espaço com /disk.",
        )

    def _scheduler_tick(self) -> None:
        """Start the slot that is due, if one is and nothing else is running."""
        schedule = self.schedule
        if schedule is None:
            return

        chat_id = schedule.chat_id
        if not chat_id:
            if not self._warned_without_chat:
                self._warned_without_chat = True
                logger.warning(
                    "the schedule has nowhere to deliver: message the bot once "
                    "and it will remember this chat"
                )
            return

        # Housekeeping before production. Running it while nothing renders is
        # the point: prune walks every task directory, and competing for the
        # disk with a render that is writing scenes would slow both.
        if self._prune_is_due():
            # Checked and marked inside the same lock. Read outside it, two
            # threads could both pass the check before either wrote, and both
            # launch `growth prune --yes`: the deletes are idempotent, but
            # each measures the disk around the other and reports the other's
            # work as its own.
            with self._lock:
                launch = self._job is None and self._prune_is_due()
                if launch:
                    self._last_prune = time.monotonic()
            if launch:
                threading.Thread(
                    target=self._run_prune, args=(chat_id,), daemon=True
                ).start()
                # This tick does not also claim a slot; the next one, a minute
                # later, will, and the prune may still be walking then. That
                # is deliberate rather than airtight: prune re-measures each
                # directory immediately before deleting it and has an idle
                # floor no --older-than can lower, so a render that starts
                # mid-prune is safe --- they just share the disk for a while.
                # The slot is claimed off the clock, so the minute is free.
                return

        unloadable = ""
        job: RenderJob | None = None
        with self._lock:
            if self._job is not None:
                # A manual batch is never interrupted, and the slot does not
                # expire: claim() reads the clock, so a skipped tick costs at
                # most a minute. Forcing it would put two renders on two cores
                # and make both slower than either alone.
                return
            # Claimed inside the guard, because a claim that is then dropped
            # loses the slot until the next one: the rotation has already moved
            # on and the clock has already been reset.
            slot = schedule.claim()
            if slot is None:
                return
            try:
                niche = load_niche(slot.niche_id)
                # Inside the same guard as load_niche. Anything that raises
                # between the claim and the job --- a pack whose target_seconds
                # is infinite makes load_niche raise OverflowError, not
                # NicheError --- used to escape the tick entirely: the slot was
                # already spent, nothing reached the chat, and record() was
                # never called, so the auto-pause that exists for a
                # configuration producing nothing could not fire. A systemic
                # cause produced nothing, twice a day, for as long as it took
                # someone to look.
                tracker = ProgressTracker(scenes_total=scene_count(niche))
            except Exception as exc:
                unloadable = f"{slot.niche_id}: {exc}"
            else:
                # Wired exactly as /run does it: plan decides how many scenes,
                # so the chat's denominator is the number really drawn.
                job = RenderJob(
                    niche_id=niche.id,
                    count=slot.count,
                    chat_id=chat_id,
                    tracker=tracker,
                    scheduled=True,
                )
                self._job = job

        if unloadable:
            # The slot is spent rather than retried: a pack that will not load
            # would otherwise hold the rotation on itself at every tick.
            logger.warning(f"scheduled slot skipped: {unloadable}")
            self._say(
                chat_id,
                f"🧩 Ia fazer um vídeo agora, mas não consegui ler o pack:\n"
                f"<code>{html.escape(unloadable)}</code>\n"
                "Sigo pro próximo da fila na próxima vez.\n"
                "🩺 <code>/doctor</code> mostra o que está faltando.",
            )
            # A spent slot that produced nothing is a failed batch, and it has
            # to count: these are the slots a broken pack burns twice a day,
            # and without this the auto-pause never sees them.
            self._record_scheduled(None, 0, schedule=schedule, chat_id=chat_id)
            return
        if job is None:  # unreachable, and cheaper than trusting that
            return

        # Announced before the thread starts, as in /run: begun first, the
        # render can report a stage above the message that says it started.
        self._say(chat_id, self._scheduled_announcement(job))
        try:
            threading.Thread(target=self._run_job, args=(job,), daemon=True).start()
        except Exception:
            # Out of threads, the job would stay set forever: every later batch
            # refused for it, and nobody watching to notice. The loop logs it.
            with self._lock:
                if self._job is job:
                    self._job = None
            raise

    def _scheduled_announcement(self, job: RenderJob) -> str:
        """The unprompted batch, worded so it cannot be mistaken for an echo of
        a /run. He has to be able to tell at a glance which batches he started
        and which ones the cadence did."""
        return (
            "🌙 <b>Lote automático</b> — ninguém pediu, é a produção na hora dela.\n"
            f"🎬 Fazendo {job.count} vídeo(s) de <code>{html.escape(job.niche_id)}</code>\n"
            f"⏱ Leva uns {20 * job.count} min.\n"
            "😴 Pode ignorar e seguir sua vida: mando o vídeo aqui quando sair.\n"
            "⏸ Se preferir que eu pare, <code>/auto off</code>."
        )

    def _record_scheduled(
        self,
        job: RenderJob | None,
        succeeded: int,
        schedule: Any = None,
        chat_id: int = 0,
    ) -> None:
        """Tell the schedule how an unattended batch ended.

        `job` is None for a slot that was claimed but never became a batch --
        a pack that would not load. That still spent the slot and produced no
        video, so it counts; leaving it out is how a broken pack burned two
        slots a day without ever tripping the auto-pause.

        Nothing here may raise: it runs in the render thread's finally, where
        an exception has no handler left above it.
        """
        if job is not None and not job.scheduled:
            return
        schedule = schedule or self.schedule
        if schedule is None:
            return
        target = chat_id or (job.chat_id if job else 0)
        try:
            notice = schedule.record(succeeded)
        except Exception:
            logger.exception("could not record how the scheduled batch ended")
            return
        if notice and target:
            self._say(target, notice)

    # -- commands ----------------------------------------------------------

    def _cmd_start(self, chat_id: int, _: list[str]) -> str:
        return (
            "👋 <b>Oi! Eu faço os vídeos pra você.</b>\n\n"
            "✍️ <b>Só escreve o assunto</b> e eu faço o vídeo. Sem comando:\n"
            "   <i>a lenda da Matinta Pereira</i>\n"
            "   <i>histórias de assombração em hospital antigo</i>\n"
            "   Ou o nome de um pack: <i>ghost-stories</i>\n\n"
            "🎬 /run &lt;nicho&gt; [quantos] — começar um lote\n"
            "🎯 /tema [pt] &lt;assunto&gt; — igual, mas escolhendo o idioma\n"
            "🌙 /auto [on|off|horas] — a produção automática\n"
            "📊 /status — o que estou fazendo agora\n"
            "🩺 /doctor [nicho] — conferir se está tudo configurado\n"
            "🗂 /niches — os packs e quanto rendem\n"
            "🔍 /review — conferir os vídeos antes de postar\n"
            "📤 /last [n] — reenviar os vídeos mais recentes\n"
            "💾 /disk — quanto espaço os vídeos estão ocupando\n\n"
            "Vou avisando o progresso por aqui, mando o vídeo quando ficar "
            "pronto e a legenda logo depois, pronta pra colar 😉\n\n"
            "👻 Os vídeos de terror saem sozinhos, sem você pedir — veja em "
            "<code>/auto</code>."
        )

    def _cmd_niches(self, _: int, __: list[str]) -> str:
        packs = load_all_niches()
        if not packs:
            return "🤔 Não achei nenhum pack de nicho."
        lines = ["🗂 <b>Packs disponíveis</b>, maior retorno estimado primeiro:\n"]
        for pack in packs:
            low, high = pack.economics.rpm_range
            lines.append(
                f"• <code>{html.escape(pack.id)}</code>\n"
                f"   💰 RPM ${low:.2f}-${high:.2f} · 🥊 concorrência "
                f"{html.escape(pack.economics.competition)}"
            )
        lines.append("\nPara usar: <code>/run &lt;nicho&gt;</code>")
        return "\n".join(lines)

    def _busy_reply(self, job: RenderJob) -> str:
        """The one-at-a-time refusal, worded once for every command that renders."""
        return (
            f"⏳ Calma aí! Já estou fazendo <code>{html.escape(job.niche_id)}</code> "
            f"há {job.elapsed_minutes:.0f} min.{self._theme_line(job)}\n"
            f"{job.tracker.snapshot().describe()}\n\n"
            "Faço um de cada vez pra não travar a máquina 🙂"
        )

    def _cmd_run(self, chat_id: int, args: list[str]) -> str:
        if not args:
            return "🤔 Me diz qual nicho: <code>/run &lt;nicho&gt; [quantos]</code>\nVeja a lista em /niches"
        niche_id = args[0]
        try:
            niche = load_niche(niche_id)
        except NicheError as exc:
            return f"❌ {html.escape(str(exc))}\n\nVeja os nomes válidos em /niches"

        count = 1
        if len(args) > 1:
            try:
                count = max(1, min(int(args[1]), 5))
            except ValueError:
                return "🔢 A quantidade precisa ser um número, tipo <code>/run ufo-sightings 2</code>"

        # Refuse before promising twenty minutes. The engine checks the same
        # thing, but only after the batch has started and the chat has been
        # told to wait.
        blocked = self._missing_config(niche)
        if blocked:
            return blocked

        with self._lock:
            if self._job is not None:
                return self._busy_reply(self._job)
            # One image per scene, and plan decides how many. Asking it keeps
            # the chat's denominator equal to the number really drawn.
            job = RenderJob(
                niche_id=niche.id,
                count=count,
                chat_id=chat_id,
                tracker=ProgressTracker(scenes_total=scene_count(niche)),
            )
            self._job = job

        # Acknowledged before the thread starts: begun first, the render can
        # report a stage above the message that says it started.
        self._say(
            chat_id,
            f"▶️ Beleza! Fazendo {count} vídeo(s) de <code>{html.escape(niche.id)}</code> 🎬\n"
            f"⏱ Leva uns {20 * count} min.\n"
            "Vou te avisando aqui a cada etapa — ou pergunte /status quando quiser 😉",
        )
        threading.Thread(target=self._run_job, args=(job,), daemon=True).start()
        return ""

    def _cmd_tema(self, chat_id: int, args: list[str]) -> str:
        """Render one video about anything, with no pack written for it.

        The packs pay for themselves, but a subject that occurs to someone on
        a walk has no pack and is not worth writing one for. This borrows the
        free-theme pack's format and guardrails and supplies the subject from
        the chat.
        """
        if not args:
            return (
                "💡 Me diz o tema: <code>/tema &lt;assunto&gt;</code>\n"
                "Exemplo: <code>/tema a história do café no Brasil</code> ☕"
            )

        # A leading language word picks the pack; everything after it is the
        # subject. Without this the bot could only ever reach one market.
        pack_id = FREE_THEME_NICHE
        if args and args[0].lower().strip(",.") in PT_FLAGS:
            pack_id = FREE_THEME_NICHE_PT
            args = args[1:]
            if not args:
                return (
                    "✍️ Faltou o tema depois do <code>pt</code>.\n"
                    "Tenta <code>/tema pt histórias de assombração</code> 👻"
                )

        theme = " ".join(args).strip()
        if len(theme) < MIN_THEME_CHARS:
            return (
                f"✍️ Tema curto demais (mínimo {MIN_THEME_CHARS} letras).\n"
                "Tenta algo como <code>/tema mistérios do fundo do mar</code> 🌊"
            )
        if len(theme) > MAX_THEME_CHARS:
            return (
                f"✂️ Tema longo demais: {len(theme)} caracteres, e o limite é "
                f"{MAX_THEME_CHARS}.\nResume a ideia em uma frase 🙂"
            )

        # The pack ships with the repo, so a missing one means a server that
        # is out of date. Saying that beats a traceback nobody can read.
        try:
            niche = load_niche(pack_id)
        except NicheError:
            return (
                f"🧩 Não achei o pack <code>{html.escape(pack_id)}</code>, que é o que dá "
                "formato aos temas livres.\n"
                f"Ele precisa estar em <code>niches/{html.escape(pack_id)}.toml</code> "
                "no servidor.\n"
                "Enquanto isso dá pra usar <code>/run &lt;nicho&gt;</code> — a lista "
                "está em /niches 🙂"
            )

        # Same preflight as /run: refuse in a second rather than promise
        # twenty minutes and fail in five.
        blocked = self._missing_config(niche)
        if blocked:
            return blocked

        with self._lock:
            if self._job is not None:
                return self._busy_reply(self._job)
            # One video per theme: the subject is the batch, and a second take
            # on the same subject is a second /tema.
            job = RenderJob(
                niche_id=niche.id,
                count=1,
                chat_id=chat_id,
                theme=theme,
                tracker=ProgressTracker(scenes_total=scene_count(niche)),
            )
            self._job = job

        # Acknowledged before the thread starts, as in /run. The theme is
        # typed by a person, so it is escaped before it goes out as HTML.
        self._say(
            chat_id,
            f"▶️ Fechado! Fazendo 1 vídeo sobre <b>{html.escape(theme)}</b> 🎬\n"
            "⏱ Leva uns 20 min. Tema livre sai sempre 1 de cada vez.\n"
            "Vou te avisando aqui a cada etapa — ou pergunte /status quando quiser 😉",
        )
        threading.Thread(target=self._run_job, args=(job,), daemon=True).start()
        return ""

    def _auto_usage(self) -> str:
        """The three things /auto takes, in one line each."""
        return (
            "🌙 <b>Produção automática</b>\n"
            "<code>/auto</code> — como está agora\n"
            "<code>/auto on</code> · <code>/auto off</code> — ligar e desligar\n"
            "<code>/auto 12</code> ou <code>/auto 12h</code> — 1 lote a cada 12 horas"
        )

    def _cmd_auto(self, chat_id: int, args: list[str]) -> str:
        """Read and change the cadence from the phone.

        The schedule decides itself when to render; this is the only way to see
        what it decided, and the only way to stop it without an SSH session.
        """
        schedule = self.schedule
        if schedule is None:
            # A bot built without a schedule has no cadence to report. Saying
            # so beats a traceback on a worker thread.
            return (
                "🤷 A produção automática não está ativa neste processo.\n"
                "Dá pra começar um lote na mão com <code>/run &lt;nicho&gt;</code> 🎬"
            )
        if not args:
            return schedule.describe()

        option = args[0].strip().lower()
        if option == "on":
            # The calling chat, so turning it on here is also saying "deliver
            # here" — the only chat we can be sure he is reading.
            schedule.enable(chat_id)
            return "▶️ Liguei a produção automática.\n\n" + schedule.describe()
        if option == "off":
            schedule.disable("desligada aqui no chat")
            return "⏸ Desliguei a produção automática.\n\n" + schedule.describe()

        asked = parse_interval(option)
        if asked is None:
            return self._auto_usage()

        stored = schedule.set_interval(asked)
        notice = ""
        if abs(stored - asked) > 0.01:
            # Storing 4 when he asked for 1 and saying nothing is the kind of
            # thing that gets found out weeks later, from a cadence that never
            # matched the one he set.
            notice = (
                f"⚠️ Você pediu {interval_label(asked)}, mas eu só consigo "
                f"entre {MIN_INTERVAL_HOURS:g}h e {MAX_INTERVAL_HOURS:g}h.\n"
                f"Abaixo de {MIN_INTERVAL_HOURS:g}h o render ainda está "
                "rodando quando o próximo horário chega, então ele é pulado e "
                "na prática a máquina só renderiza sem parar.\n"
                f"Guardei {interval_label(stored)}.\n\n"
            )
        elif stored < SUSTAINABLE_INTERVAL_HOURS:
            # Done as asked, with the cost said out loud. The machine can keep
            # up below four hours; the content behind it cannot, and he posts
            # every one of these by hand.
            per_day = 24 / stored
            lasts = int(60 / (per_day / 4)) if per_day > 4 else 60
            notice = (
                f"⚠️ <b>{per_day:.0f} vídeos por dia.</b> A máquina aguenta, "
                "mas vale saber o que vem:\n"
                f"• você posta todos à mão — são {per_day:.0f} por dia\n"
                f"• cada pack repete assunto em ~{lasts} dias (hoje são "
                "60 recusados por pack)\n"
                "• o TikTok limita 15 posts/dia por conta\n"
                "• a mediana de views por post da Buffer <i>cai</i> conforme a "
                "cadência sobe — mais posts compram mais bilhetes, não posts "
                "melhores\n"
                f"Pra voltar: <code>/auto 12h</code>\n\n"
            )
        return (
            notice
            + f"🗓 Pronto: 1 lote a cada {interval_label(stored)}.\n\n"
            + schedule.describe()
        )

    def _cmd_plain(self, chat_id: int, text: str) -> str:
        """Treat a message with no command as a request for a video.

        Three readings, in this order:

        1. the name of a pack -> render that pack, as /run would
        2. something too short or conversational to be a subject -> a hint,
           and NO render
        3. anything else -> the subject of one video, as /tema would

        Reading 2 is the one that earns its place. Every plain message
        starting a batch means "ok", "valeu" or a stray emoji spends twenty
        minutes of machine and a slot in the rotation's history. A subject is
        several words; an acknowledgement is one.
        """
        cleaned = text.strip()
        lowered = cleaned.lower().strip(" .!?,")

        # A pack name. Matched against FILENAMES rather than by parsing all
        # twenty packs: this runs on every message the owner types, and a
        # full load costs a TOML parse each plus a line in the journal for
        # every pack whose mood folder is empty. _cmd_run does the real load
        # and reports properly if the pack is broken.
        try:
            from growth.schedule import _installed_packs

            packs = _installed_packs()
        except Exception:  # a broken niches dir must not eat the message
            packs = set()
        if lowered in packs:
            return self._cmd_run(chat_id, [lowered])

        if lowered in _SMALL_TALK:
            return (
                "🙂 Tô por aqui. Pra fazer um vídeo, escreve o assunto — por "
                "exemplo <b>a lenda da Matinta Pereira</b>.\n"
                "Ou manda /help pra ver tudo."
            )
        # One word is an acknowledgement far more often than a subject, and
        # the cost of guessing wrong is twenty minutes.
        if len(cleaned) < MIN_THEME_CHARS or len(cleaned.split()) < 2:
            return (
                f"🤔 <b>{html.escape(cleaned[:40])}</b> é curto pra virar vídeo.\n"
                "Escreve o assunto em algumas palavras, tipo "
                "<b>histórias de assombração em hospital antigo</b> 👻\n"
                "🗂 Pra um pack inteiro: /niches"
            )

        # A subject. The language is read from the text rather than assumed,
        # because the wrong one is only noticed twenty minutes later, when a
        # video meant for the Brazilian channel comes back narrated in
        # English.
        pt = _looks_portuguese(cleaned)
        args = (["pt"] if pt else []) + cleaned.split()
        return self._cmd_tema(chat_id, args)

    def _cmd_status(self, _: int, __: list[str]) -> str:
        with self._lock:
            job = self._job
        if job is None:
            return (
                "😴 Tudo parado por aqui, nada rodando.\n"
                "Manda um <code>/run &lt;nicho&gt;</code> que eu começo 🎬"
            )
        if job.delivering:
            return (
                f"📤 <b>{html.escape(job.niche_id)}</b> — render pronto, "
                f"enviando os vídeos agora.{self._theme_line(job)}\n"
                f"🕐 rodando há {job.elapsed_minutes:.0f} min"
            )
        return (
            f"🎬 <b>{html.escape(job.niche_id)}</b> — {job.count} vídeo(s)"
            f"{self._theme_line(job)}\n"
            f"{job.tracker.snapshot().describe()}\n"
            f"🕐 rodando há {job.elapsed_minutes:.0f} min"
        )

    def _cmd_review(self, _: int, args: list[str]) -> str:
        limit = 5
        if args:
            try:
                limit = max(1, min(int(args[0]), 20))
            except ValueError:
                pass
        reviews = review_all(limit=limit)
        if not reviews:
            return "📭 Ainda não produzi nada. Manda um <code>/run</code> 🎬"
        lines = ["🔍 <b>Últimos vídeos</b>:\n"]
        stored = 0
        for item in reviews:
            mark = "❌" if item.status == FAIL else "✅"
            # A delivered video is deleted from the server by default, so most
            # rows here are verdicts recorded when the file still existed.
            # Showing them as if they had just been measured is the kind of
            # quiet lie that gets believed: the reader would take a pass as
            # current proof of a file nobody can check any more.
            age = ""
            # Keyed on there being a stored verdict, not merely on the file
            # being gone: review_record also returns rows for a file that
            # vanished and was never measured, and marking those "guardado"
            # contradicted the "the file is missing" line printed under them.
            # Escaped because reviewed_at comes from a ledger row, and one
            # stray "<" makes Telegram drop the whole /review reply.
            if not item.path.is_file() and item.reviewed_at:
                stored += 1
                age = f" · 🗄 medido {html.escape(item.reviewed_at[:10])}"
            lines.append(
                f"{mark} {html.escape(item.subject[:48])} — "
                f"{item.duration:.0f}s, {item.words} palavras{age}"
            )
            for _level, message in item.issues:
                lines.append(f"   ↳ {html.escape(message)}")
        if stored:
            lines.append(
                f"\n🗄 {stored} veredito(s) vêm do que ficou guardado: o arquivo "
                "já saiu do servidor depois de ser entregue aqui, então não dá "
                "pra medir de novo."
            )
        return "\n".join(lines)

    def _cmd_last(self, chat_id: int, args: list[str]) -> str:
        count = 1
        if args:
            try:
                count = max(1, min(int(args[0]), 5))
            except ValueError:
                pass
        reviews = review_all(limit=count)
        if not reviews:
            return "📭 Ainda não produzi nada. Manda um <code>/run</code> 🎬"

        # The ledger keeps its rows after a delivered file is deleted, so a
        # row here is not a file. Without this the chat got "enviando 3
        # vídeo(s)" and then nothing at all, which reads as a broken bot.
        wanted = reviews[-count:]
        present = [item for item in wanted if item.path.is_file()]
        if not present:
            return (
                f"🗑 Os {len(wanted)} vídeo(s) mais recentes já saíram do servidor: "
                "eu apago cada um depois de te entregar aqui, senão o disco enche.\n"
                "📱 Eles continuam nesta conversa — é só rolar pra cima.\n"
                f"💾 Pra eu parar de apagar, põe <code>{html.escape(DELETE_AFTER_SEND_KEY)} "
                "= false</code> em <code>[app]</code> no config.toml."
            )

        self._say(chat_id, f"📤 Enviando {len(present)} vídeo(s)…")
        for item in present:
            self._send_video(chat_id, item.path, item.subject)
        missing = len(wanted) - len(present)
        if missing:
            self._say(
                chat_id,
                f"🗑 Outro(s) {missing} já tinha(m) sido apagado(s) do servidor "
                "depois de entregue(s) — rola pra cima que eles estão aqui.",
            )
        return ""

    def _cmd_disk(self, _: int, __: list[str]) -> str:
        """What the renders are holding, root by root.

        A free-tier disk fills in a week of batches, and the machine gives no
        warning before it does: the next render simply fails somewhere in the
        middle. Asking from the phone is the only check that gets made.
        """
        try:
            # Imported on use, as in _purge_delivered.
            from growth.cleanup import disk_report

            rows = {
                str(name): float(size)
                for name, size in (disk_report() or {}).items()
                # A bool is an int; a flag in the report is not a byte count.
                if isinstance(size, (int, float)) and not isinstance(size, bool)
            }
        except Exception as exc:
            logger.exception("disk report failed")
            return f"💥 Não consegui medir o disco:\n<code>{html.escape(str(exc))}</code>"

        total = rows.pop("total", None)
        if total is None:
            total = sum(rows.values())
        if not rows and not total:
            return "💾 Nada ocupando espaço ainda. Manda um <code>/run</code> 🎬"

        lines = ["💾 <b>Espaço ocupado pelos vídeos</b>\n"]
        for name, size in sorted(rows.items(), key=lambda row: -row[1]):
            lines.append(f"• <code>{html.escape(_short_path(name))}</code> — {_mb(size)} MB")
        lines.append(f"\n📦 <b>Total: {_mb(total)} MB</b>")
        # The setting, not the decision: "cannot read the file" also means no
        # deleting, but blaming it on a config line nobody managed to read
        # would send him looking for something that is not there.
        #
        # Guarded, because this reads config.toml and /disk is the command the
        # owner reaches for when something is already wrong. An exception here
        # was swallowed by the poll loop and the chat got nothing at all --
        # a silent /disk on the one day it mattered.
        try:
            setting = self._deletion_setting()
        except Exception as exc:
            logger.exception("could not read the deletion setting")
            lines.append(
                f"⚠️ Não consegui ler o config.toml ({html.escape(type(exc).__name__)}), "
                "então por enquanto não apago nada."
            )
            return "\n".join(lines)
        if setting is None:
            lines.append(
                "⚠️ Não consegui ler o config.toml, então por enquanto não "
                "apago nada — prefiro gastar disco a jogar fora um vídeo que "
                "você queria guardar."
            )
        elif setting:
            lines.append("🧹 Apago cada vídeo depois de te entregar ele aqui.")
        else:
            lines.append(
                "📥 Guardando tudo: está com "
                f"<code>{html.escape(DELETE_AFTER_SEND_KEY)} = false</code> no config.toml."
            )
        return "\n".join(lines)

    def _cmd_doctor(self, chat_id: int, args: list[str]) -> str:
        """Run the preflight checks from the chat.

        Every failure the operator hit today was one of these, and each cost a
        trip to a terminal to find. The network checks take a few seconds, so
        this answers first and reports when it is done.
        """
        niche_id = args[0] if args else None
        if niche_id:
            try:
                load_niche(niche_id)
            except NicheError as exc:
                return f"❌ {html.escape(str(exc))}"

        self._say(chat_id, "🩺 Conferindo tudo, uns 10 segundos…")
        # On its own thread: the checks call out to the network, and blocking
        # the poll loop would stop the bot answering anything meanwhile.
        threading.Thread(
            target=self._run_doctor, args=(chat_id, niche_id), daemon=True
        ).start()
        return ""

    def _run_doctor(self, chat_id: int, niche_id: str | None) -> None:
        """Run the checks in a fresh process, and report what it found.

        A subprocess rather than a direct call, because the checks reach the
        engine's config, which app/config reads from disk once at import. In
        this long-lived process those values are whatever config.toml said at
        startup, so an in-process check would call a config the operator has
        already fixed broken. It also makes the answer identical to running
        the command by hand.
        """
        command = [sys.executable, "-m", "growth", "doctor", "--json"]
        if niche_id:
            command += ["--niche", niche_id]
        try:
            completed = subprocess.run(
                command,
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=DOCTOR_TIMEOUT,
            )
            checks = [
                _Check(**row) for row in json.loads(completed.stdout.strip().splitlines()[-1])
            ]
        except subprocess.TimeoutExpired:
            self._say(chat_id, "⏰ Os checks demoraram demais. A rede está fora?")
            return
        except Exception as exc:  # never leave the chat waiting on a thread
            logger.exception("doctor failed")
            self._say(chat_id, f"💥 Não consegui conferir:\n<code>{html.escape(str(exc))}</code>")
            return

        marks = {CHECK_OK: "✅", CHECK_FAIL: "❌"}
        lines = []
        for check in checks:
            lines.append(
                f"{marks.get(check.status, '⚠️')} <b>{html.escape(check.name)}</b> — "
                f"{html.escape(check.detail[:120])}"
            )
            if check.status != CHECK_OK and check.fix:
                lines.append(f"   ↳ {html.escape(check.fix)}")
        broken = [c for c in checks if c.status == CHECK_FAIL]
        lines.append(
            "🎬 Tudo pronto, pode mandar /run"
            if not broken
            else f"\n⚠️ {len(broken)} check(s) com falha — corrija antes de gastar um render."
        )
        self._say(chat_id, "\n".join(lines))

    COMMANDS: dict[str, str] = {
        "/start": "_cmd_start",
        "/help": "_cmd_start",
        "/niches": "_cmd_niches",
        "/run": "_cmd_run",
        "/tema": "_cmd_tema",
        "/auto": "_cmd_auto",
        "/status": "_cmd_status",
        "/doctor": "_cmd_doctor",
        "/review": "_cmd_review",
        "/last": "_cmd_last",
        "/disk": "_cmd_disk",
    }

    def handle(self, message: dict[str, Any]) -> None:
        """Dispatch one incoming message."""
        chat_id = int(message.get("chat", {}).get("id", 0))
        sender_id = int((message.get("from") or {}).get("id", 0))
        text = str(message.get("text", "")).strip()
        if not chat_id or not text:
            return

        # Authorise the sender, not the conversation. In a private chat the two
        # ids are the same number, but a group's chat id belongs to the group:
        # allowing that would let every member of it start renders. A message
        # with no sender (a channel post) has nobody to authorise.
        if not sender_id or sender_id not in self.allowed_users:
            logger.warning(
                f"ignoring message from unlisted user {sender_id} in chat {chat_id}"
            )
            self._say(
                chat_id,
                "🔒 Este bot só responde ao dono.\n"
                f"Seu id de usuário no telegram é <code>{sender_id or 'desconhecido'}</code>.",
            )
            return

        # Learn where the unattended batches go, from an authorised sender
        # only: a server whose config.toml never listed a chat id would
        # otherwise have nowhere to deliver, and a stranger's chat must never
        # become the one it delivers to.
        if self.schedule is not None:
            self.schedule.adopt_chat(chat_id)

        parts = text.split()
        # Telegram appends @botname to commands in groups.
        command = parts[0].split("@", 1)[0].lower()
        handler_name = self.COMMANDS.get(command)
        if handler_name is None:
            if text.startswith("/"):
                self._say(chat_id, "🤨 Não conheço esse comando. Tenta /help 🙂")
                return
            # Plain text, no command. Asking for a video should not require
            # remembering a command name: typing what you want is the whole
            # interface anyone expects from a chat.
            reply = self._cmd_plain(chat_id, text)
            if reply:
                self._say(chat_id, reply)
            return
        reply = getattr(self, handler_name)(chat_id, parts[1:])
        if reply:
            self._say(chat_id, reply)


def poll_forever(bot: GrowthBot, client: TelegramClient, stop: threading.Event | None = None) -> None:
    """Read updates until stopped, surviving transient network failures."""
    stop = stop or threading.Event()
    offset: int | None = None
    rejections = 0
    while not stop.is_set():
        try:
            updates = client.get_updates(offset)
        except requests.RequestException as exc:
            logger.warning(f"telegram unreachable: {exc}")
            stop.wait(RETRY_DELAY)
            continue
        except BotError as exc:
            # A rejection is a configuration problem, not a hiccup: a webhook
            # still registered, or a second poller on the same token. Retrying
            # cannot fix either, so say what to do and stop rather than log the
            # same line every few seconds forever.
            rejections += 1
            logger.error(f"telegram rejected the poll: {exc}")
            if rejections >= MAX_REJECTIONS:
                if "webhook" in str(exc).lower():
                    logger.error(
                        "a webhook is registered for this token. Restart the bot: "
                        "it removes one at startup."
                    )
                else:
                    logger.error(
                        "another process is polling the same token; stop it first. "
                        "Telegram allows only one."
                    )
                return
            stop.wait(RETRY_DELAY)
            continue

        rejections = 0
        for update in updates:
            offset = int(update.get("update_id", 0)) + 1
            message = update.get("message") or update.get("edited_message")
            if message:
                try:
                    bot.handle(message)
                except Exception:  # one bad message must not end the loop
                    logger.exception("failed to handle an update")


def load_settings(app_config: dict[str, Any] | None = None) -> tuple[str, set[int]]:
    """Read the token and the telegram users allowed to drive it."""
    if app_config is None:
        from app.config import config

        app_config = config.app

    token = str(app_config.get("telegram_bot_token", "") or "").strip()
    if not token:
        raise BotError(
            "telegram_bot_token is not set; get one from @BotFather then run "
            "python -m growth config --telegram-token <token>"
        )

    # telegram_allowed_chats is the name this shipped with; in a private chat
    # it holds the same number, so it is still honoured.
    raw = (
        app_config.get("telegram_allowed_users")
        or app_config.get("telegram_allowed_chats")
        or []
    )
    if isinstance(raw, (str, int)):
        raw = [raw]
    users: set[int] = set()
    for value in raw:
        try:
            users.add(int(str(value).strip()))
        except (TypeError, ValueError):
            continue
    return token, users


def run(app_config: dict[str, Any] | None = None) -> int:
    """Start the bot and poll until interrupted."""
    token, allowed = load_settings(app_config)
    client = TelegramClient(token)
    identity = client.get_me()
    name = identity.get("username", "unknown")

    # Telegram refuses getUpdates while a webhook is registered, and a token
    # that was ever pointed at one keeps it until it is deleted. Report the url
    # before removing it, so nothing disappears silently.
    webhook = client.get_webhook_info().get("url", "")
    if webhook:
        logger.warning(f"removing the webhook registered at {webhook}; polling needs it gone")
        client.delete_webhook()

    if not allowed:
        logger.warning(
            "telegram_allowed_users is empty: the bot will answer no one. "
            "Message the bot, then add the user id it replies with."
        )
    logger.info(f"telegram bot @{name} polling; allowed users: {sorted(allowed) or 'none'}")

    # One allowed user is the normal case, and in a private chat his user id is
    # also the chat id — so the first unattended batch has somewhere to go
    # before anyone has typed anything. With several there is no way to tell
    # whose chat is meant, and a guess would deliver every video to the wrong
    # person; adopt_chat learns it from the first message instead.
    schedule = Schedule(
        default_chat_id=next(iter(allowed)) if len(allowed) == 1 else 0,
        default_enabled=auto_produce_default(),
    )
    bot = GrowthBot(client, allowed, schedule=schedule)
    bot.start_scheduler()
    # Logged at startup, because the cadence is the one setting nobody will
    # ever see happen: the next batch is hours away and silent until it lands.
    logger.info(
        f"unattended production {'on' if schedule.enabled else 'off'}: one batch "
        f"every {schedule.interval_hours:.0f}h, next pack {schedule.next_niche()}, "
        f"delivering to chat {schedule.chat_id or 'nobody yet'}"
    )

    try:
        poll_forever(bot, client)
    except KeyboardInterrupt:
        logger.info("stopped")
    return 0
