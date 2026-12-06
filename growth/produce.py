"""Run a plan through the render engine and record what came out.

`cli.py --batch-file` already renders a manifest and prints a JSON summary.
This module drives it, joins the summary back to the briefs that produced it,
and leaves behind two things the engine does not: finished files collected in
one predictable place, and a ledger row per video with the caption, hashtags
and call to action needed to actually post it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from growth.niche import load_niche

REPO_ROOT = Path(__file__).resolve().parent.parent
STORAGE_DIR = REPO_ROOT / "storage" / "growth"
OUT_DIR = STORAGE_DIR / "out"
LEDGER_PATH = STORAGE_DIR / "ledger.jsonl"

# A batch of long videos on a small VPS can run for hours; the engine still
# renders one task at a time, so the ceiling is generous rather than tight.
DEFAULT_TIMEOUT_SECONDS = 6 * 60 * 60

# How a pack's generated-image style reaches the render. The engine reads that
# style from one global config key (app/services/material.py), so it cannot
# travel in the manifest, and the cadence rotates four packs that exist to look
# nothing like each other. app/config honours this variable, which makes the
# style per batch -- and a batch is always one pack.
IMAGE_TEMPLATE_ENV = "MPT_OPENAI_IMAGE_PROMPT_TEMPLATE"


class ProduceError(RuntimeError):
    """Raised when the batch cannot be run or its output cannot be read."""


def _diagnostics(*streams: str | None, lines: int = 12) -> str:
    """Surface the reason a batch was rejected.

    The engine logs to both streams and colourises them, so the useful line is
    easily buried. Keep error lines first, then the tail of whatever is left.
    """
    collected: list[str] = []
    for stream in streams:
        for line in (stream or "").splitlines():
            clean = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
            if clean:
                collected.append(clean)
    errors = [line for line in collected if "ERROR" in line or "error:" in line]
    chosen = errors[-lines:] if errors else collected[-lines:]
    return "\n".join(chosen) or "(no output)"


def _caption(brief: dict[str, Any], niche_hashtags: list[str]) -> str:
    """Platform caption: the hook sells the video, tags do the routing."""
    hook = str(brief.get("hook", "")).strip()
    cta = str(brief.get("call_to_action", "")).strip()
    tags = " ".join(niche_hashtags)
    body = " ".join(part for part in (hook, cta) if part)
    return f"{body}\n\n{tags}".strip()


def _read_stdout(
    process: subprocess.Popen,
    timeout: int,
    echo: bool,
    on_line: Callable[[str], None] | None,
) -> str:
    """Consume the engine's output as it arrives and keep it for the summary.

    Reading line by line rather than with communicate() is what makes a render
    observable while it runs, whether that means echoing it to a terminal or
    handing each line to a caller tracking progress. The deadline is enforced
    per line, so a stalled engine is killed rather than waited on forever.
    """
    deadline = time.monotonic() + timeout
    collected: list[str] = []
    assert process.stdout is not None
    try:
        for line in process.stdout:
            collected.append(line.rstrip("\n"))
            if echo:
                print(line, end="", file=sys.stderr, flush=True)
            if on_line is not None:
                try:
                    on_line(line)
                except Exception:  # a watcher must not kill the render
                    logger.exception("progress callback failed")
            if time.monotonic() > deadline:
                raise subprocess.TimeoutExpired(cmd="cli.py", timeout=timeout)
        remaining = max(1, int(deadline - time.monotonic()))
        process.wait(timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait()
        raise ProduceError(f"batch timed out after {timeout}s") from exc
    return "\n".join(collected)


def run_batch(
    manifest: Path,
    stop_at: str = "video",
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    quiet: bool = False,
    on_line: Callable[[str], None] | None = None,
    image_prompt_template: str = "",
) -> dict[str, Any]:
    """Invoke the render CLI on a manifest and return its JSON summary.

    image_prompt_template is the pack's generated-image style, and it has to
    travel here because the engine reads it from ONE global config key rather
    than from the task. A manifest cannot carry it, so without this every pack
    rendered in whatever style the last `growth config --niche` wrote --- the
    four horror channels, which exist to look nothing like each other, all came
    out in one look. A batch is always a single pack, so the environment of
    this subprocess is exactly the right scope for it.

    quiet keeps the engine's log off the terminal; on_line receives every line
    either way, which is how a caller follows a render it is not watching.
    """
    if not manifest.is_file():
        raise ProduceError(f"manifest not found: {manifest}")
    command = [
        sys.executable,
        str(REPO_ROOT / "cli.py"),
        "--batch-file",
        str(manifest),
        "--stop-at",
        stop_at,
    ]
    # The engine installs its own log sink on stdout and prints its JSON
    # summary there too, so stdout carries both and must be read line by line:
    # to find the summary, to keep the render visible, and to follow progress.
    # stderr is discarded when quiet rather than piped and ignored, which would
    # deadlock the child once the pipe filled.
    # Inherit the environment and add the override, rather than replacing it:
    # the child needs PATH, HOME and the proxy settings to render at all.
    env = dict(os.environ)
    if image_prompt_template.strip():
        env[IMAGE_TEMPLATE_ENV] = image_prompt_template.strip()
    try:
        process = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if quiet else None,
            text=True,
            bufsize=1,
            env=env,
        )
    except OSError as exc:
        raise ProduceError(f"could not start the render CLI: {exc}") from exc

    stdout = _read_stdout(process, timeout, echo=not quiet, on_line=on_line)

    # Exit 1 means some tasks failed but a summary was still printed; exit 2
    # means the manifest was rejected before anything ran and there is none.
    if process.returncode == 2 or not (stdout or "").strip():
        detail = _diagnostics(stdout)
        if not quiet:
            # Its log went straight to the terminal, so point there instead of
            # claiming there was no output.
            detail = detail if detail != "(no output)" else "see the log above"
        raise ProduceError(
            f"batch did not produce a summary (exit {process.returncode}):\n{detail}"
        )
    try:
        return json.loads(stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:
        raise ProduceError(f"could not parse batch summary: {exc}") from exc


def _verdicts(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Review the files this row produced, while they are still on disk.

    Duration and black frames can only be read from the file, and finished
    videos are deleted once they reach the phone. Measuring here is what lets
    a review answer for a video the box no longer holds.

    Costs one ffprobe plus one decode pass per video (growth.review
    .black_fraction), seconds against a render that takes minutes.
    """
    # Imported here rather than at module scope: growth.review reads
    # LEDGER_PATH from this module, so the two cannot import each other early.
    from growth.review import review_record

    try:
        return [review.as_dict() for review in review_record(record)]
    except Exception:  # a review that fails must not cost the ledger row
        logger.exception("could not review the rendered files")
        return []


def collect(plan_file: Path, summary: dict[str, Any]) -> list[dict[str, Any]]:
    """Join the render summary back to its briefs and file the outputs."""
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    briefs: list[dict[str, Any]] = plan.get("briefs", [])
    niche = load_niche(plan["niche_id"])
    hashtags = list(plan.get("hashtags", []))
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    destination = OUT_DIR / plan["niche_id"] / day
    destination.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, Any]] = []
    for task in summary.get("tasks", []):
        # cli.py numbers batch tasks from 1; briefs are a 0-based list.
        index = int(task.get("index", 0))
        position = index - 1 if index > 0 else 0
        brief = briefs[position] if 0 <= position < len(briefs) else {}
        result = task.get("result") or {}
        videos = result.get("videos") or []

        filed: list[str] = []
        for number, source in enumerate(videos, start=1):
            source_path = Path(source)
            if not source_path.is_file():
                continue
            # Slug keeps the subject readable in a file listing without
            # trusting model output as a path.
            slug = "".join(
                char if char.isalnum() else "-"
                for char in str(brief.get("subject", f"video-{index}")).lower()
            ).strip("-")[:60] or f"video-{index}"
            target = destination / f"{index:02d}-{slug}-{number}.mp4"
            shutil.copy2(source_path, target)
            filed.append(str(target))

        record: dict[str, Any] = {
            "niche_id": plan["niche_id"],
            "subject": brief.get("subject", ""),
            "angle": brief.get("angle", ""),
            "hook": brief.get("hook", ""),
            "call_to_action": brief.get("call_to_action", ""),
            "caption": _caption(brief, hashtags),
            "hashtags": hashtags,
            "platforms": list(niche.platforms),
            "voice_name": brief.get("voice_name", ""),
            "status": task.get("status", "unknown"),
            "error": task.get("error"),
            "failed_stage": task.get("failed_stage"),
            "task_id": task.get("task_id", ""),
            "files": filed,
            "subtitle_path": result.get("subtitle_path", ""),
            # One verdict per entry in files, measured below before the file
            # can be deleted; empty when nothing was filed.
            "reviews": [],
            "produced_at": datetime.now(timezone.utc).isoformat(),
            "published": False,
        }
        if filed:
            record["reviews"] = _verdicts(record)
        records.append(record)
    return records


def append_ledger(records: list[dict[str, Any]]) -> None:
    """One row per video, so nothing is posted twice or lost."""
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER_PATH.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def produce(
    plan_dir: Path,
    stop_at: str = "video",
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    quiet: bool = False,
    on_line: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Render a plan directory end to end and record the results."""
    plan_file = plan_dir / "plan.json"
    manifest = plan_dir / "manifest.jsonl"
    if not plan_file.is_file():
        raise ProduceError(f"plan.json not found in {plan_dir}")

    # The pack decides the look, so it is read here and handed to the render
    # rather than left to whatever `growth config --niche` last wrote globally.
    # A pack that cannot be read is not fatal: the render falls back to the
    # global template, which is the behaviour this replaces.
    template = ""
    try:
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        template = load_niche(str(plan.get("niche_id", ""))).images.prompt_template
    except Exception as exc:
        logger.warning(f"rendering with the global image style: {exc}")

    summary = run_batch(
        manifest,
        stop_at=stop_at,
        timeout=timeout,
        quiet=quiet,
        on_line=on_line,
        image_prompt_template=template,
    )
    records = collect(plan_file, summary)
    append_ledger(records)

    succeeded = [r for r in records if r["status"] == "succeeded"]
    # A caption file next to the videos is what makes the batch postable
    # without opening the ledger.
    if succeeded:
        captions = OUT_DIR / json.loads(plan_file.read_text(encoding="utf-8"))["niche_id"]
        captions_file = (
            captions / datetime.now(timezone.utc).strftime("%Y-%m-%d") / "captions.txt"
        )
        captions_file.parent.mkdir(parents=True, exist_ok=True)
        with captions_file.open("a", encoding="utf-8") as handle:
            for record in succeeded:
                files = ", ".join(Path(f).name for f in record["files"]) or "(no file)"
                handle.write(f"=== {files}\n{record['caption']}\n\n")

    return {
        "total": summary.get("total", len(records)),
        "succeeded": len(succeeded),
        "failed": len(records) - len(succeeded),
        "records": records,
    }
