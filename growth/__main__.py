"""Command line for the niche layer.

    python -m growth niches
    python -m growth plan personal-finance --count 5
    python -m growth produce storage/growth/plans/personal-finance-<stamp>
    python -m growth run ai-tools --count 3
    python -m growth ledger --limit 10
    python -m growth auto --interval 12
    python -m growth prune --older-than 7 --yes
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from growth.configure import (
    ConfigError,
    apply_updates,
    auto_produce_default,
    build_updates,
    mask,
)
from growth.doctor import FAIL, OK, WARN, run_checks
from growth.niche import NicheError, load_all_niches
from growth.plan import PlanError, create_plan
from growth.produce import LEDGER_PATH, ProduceError, produce
from growth.review import review_all


def _cmd_niches(args: argparse.Namespace) -> int:
    packs = load_all_niches()
    if not packs:
        print("no niche packs found in ./niches", file=sys.stderr)
        return 1
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "id": n.id,
                        "name": n.name,
                        "cpm": [n.economics.cpm_low, n.economics.cpm_high],
                        "rpm": list(n.economics.rpm_range),
                        "competition": n.economics.competition,
                        "platforms": list(n.platforms),
                        "monetization": n.monetization.get("primary", ""),
                    }
                    for n in packs
                ],
                indent=2,
            )
        )
        return 0

    print(f"{'ID':<20} {'CPM (USD)':<12} {'RPM est.':<14} {'COMPETITION':<12} PRIMARY REVENUE")
    print("-" * 82)
    for n in packs:
        cpm = f"${n.economics.cpm_low:.0f}-${n.economics.cpm_high:.0f}"
        low, high = n.economics.rpm_range
        print(
            f"{n.id:<20} {cpm:<12} ${low:.2f}-${high:.2f}".ljust(48)
            + f"{n.economics.competition:<12} {n.monetization.get('primary', '')}"
        )
    print(
        "\nCPM is what advertisers pay per 1000 monetised views; RPM is your share.\n"
        "Neither applies until the channel is accepted into a partner programme."
    )
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    updates = build_updates(
        pexels=args.pexels,
        pixabay=args.pixabay,
        provider=args.llm,
        provider_key=args.llm_key,
        provider_model=args.llm_model,
        niche=args.niche,
        image_key=args.image_key,
        telegram_token=args.telegram_token,
        telegram_users=args.telegram_user,
        publish_key=args.publish_key,
        publish_user=args.publish_user,
        publish_platforms=args.publish_platform,
    )
    backup = apply_updates(updates)
    print("updated config.toml:")
    for key, value in updates.items():
        # Masked by what the KEY is, not by what the value looks like. Masking
        # every list masked the platform names too, so `--publish-platform
        # tiktok` printed "******" and read as a secret that had gone in wrong.
        secret = key.endswith(("_api_key", "_api_keys", "_token"))
        if isinstance(value, list):
            shown = ", ".join(mask(str(item)) if secret else str(item) for item in value)
            shown = f"[{shown}]"
        elif isinstance(value, bool):
            shown = "true" if value else "false"
        else:
            shown = mask(str(value)) if secret else value
        print(f"  {key} = {shown}")
    print(f"\nbackup: {backup.name}")
    print("\nverify it:\n  python -m growth doctor")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    results = run_checks(skip_network=args.skip_network, niche_id=args.niche)
    if getattr(args, "json", False):
        # Machine-readable so the bot can run this as a subprocess. That is how
        # it reads config.toml fresh: app/config loads the file once at import,
        # so a long-lived process never sees an edit.
        print(
            json.dumps(
                [
                    {"name": c.name, "status": c.status, "detail": c.detail, "fix": c.fix}
                    for c in results
                ],
                ensure_ascii=False,
            )
        )
        return 1 if any(c.status == FAIL for c in results) else 0
    marks = {OK: "\033[32m  ok  \033[0m", WARN: "\033[33m warn \033[0m", FAIL: "\033[31m FAIL \033[0m"}
    print()
    for check in results:
        print(f"[{marks[check.status]}] {check.name:<12} {check.detail}")
        if check.fix and check.status != OK:
            print(f"{'':>21}-> {check.fix}")
    failed = [c for c in results if c.status == FAIL]
    warned = [c for c in results if c.status == WARN]
    print()
    if failed:
        print(f"{len(failed)} check(s) failed; fix those before running a batch")
        return 1
    # Suggest the pack that was just checked. Naming a different one sends the
    # reader to render something the checks never covered.
    pack = args.niche or "ai-tools"
    if warned:
        print(f"ready to render, with {len(warned)} warning(s)")
    else:
        print(f"ready to render:  python -m growth run {pack} --count 1")
    return 0


def _planned_line(plan: dict, theme: str | None) -> str:
    """The line both `plan` and `run` print once briefs exist.

    The theme is echoed so a terminal recording shows which theme produced
    which plan.
    """
    subject = (theme or "").strip()
    suffix = f" (theme: {subject})" if subject else ""
    return f"planned {plan['count']} videos for {plan['niche_name']}{suffix}"


def _cmd_plan(args: argparse.Namespace) -> int:
    # Read like the other optional flags: this stays safe if the namespace
    # ever reaches here from a caller that does not define --theme.
    theme = getattr(args, "theme", None)
    plan = create_plan(
        args.niche,
        count=args.count,
        seed=args.seed,
        aspect=args.aspect,
        paragraphs=args.paragraphs,
        theme=theme,
    )
    print(_planned_line(plan, theme))
    for number, brief in enumerate(plan["briefs"], start=1):
        print(f"  {number}. [{brief['angle'][:28]}] {brief['subject']}")
    print(f"\nplan:     {plan['plan_file']}")
    print(f"manifest: {plan['manifest']}")
    print(f"\nrender it with:\n  python -m growth produce {Path(plan['plan_file']).parent}")
    return 0


def _cmd_produce(args: argparse.Namespace) -> int:
    result = produce(
        Path(args.plan_dir),
        stop_at=args.stop_at,
        timeout=args.timeout,
        quiet=args.quiet,
    )
    print(f"rendered {result['succeeded']}/{result['total']} videos")
    for record in result["records"]:
        mark = "ok  " if record["status"] == "succeeded" else "FAIL"
        detail = record["files"][0] if record["files"] else (record["error"] or "")
        print(f"  [{mark}] {record['subject'][:54]:<54} {detail}")
    if result["failed"]:
        return 1
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    theme = getattr(args, "theme", None)
    plan = create_plan(
        args.niche,
        count=args.count,
        seed=args.seed,
        aspect=args.aspect,
        paragraphs=args.paragraphs,
        theme=theme,
    )
    print(_planned_line(plan, theme))
    result = produce(
        Path(plan["plan_file"]).parent,
        stop_at="video",
        timeout=args.timeout,
        quiet=args.quiet,
    )
    print(f"rendered {result['succeeded']}/{result['total']} videos")
    for record in result["records"]:
        mark = "ok  " if record["status"] == "succeeded" else "FAIL"
        detail = record["files"][0] if record["files"] else (record["error"] or "")
        print(f"  [{mark}] {record['subject'][:54]:<54} {detail}")
    return 1 if result["failed"] else 0


def _cmd_review(args: argparse.Namespace) -> int:
    reviews = review_all(limit=args.limit)
    if not reviews:
        print("nothing produced yet; run `python -m growth run <niche>` first")
        return 0

    marks = {OK: "\033[32m  ok  \033[0m", WARN: "\033[33m warn \033[0m", FAIL: "\033[31m FAIL \033[0m"}
    print()
    stored = 0
    for review in reviews:
        # Delivery deletes the video from the server by default, so a verdict
        # for a file that is gone was recorded when it still existed. Printing
        # it unmarked reads as a measurement taken just now.
        age = ""
        if not review.path.is_file():
            stored += 1
            when = (review.reviewed_at or "")[:10]
            age = f"  [stored {when}]" if when else "  [stored]"
        print(
            f"[{marks[review.status]}] {review.subject[:50]:<50} "
            f"{review.duration:>5.0f}s  {review.width}x{review.height}  "
            f"{review.words} words{age}"
        )
        for _, message in review.issues:
            print(f"{'':>21}-> {message}")
    failed = [r for r in reviews if r.status == FAIL]
    print()
    if stored:
        print(
            f"{stored} verdict(s) marked [stored] were measured when the file "
            "still existed; it was removed after delivery and cannot be "
            "re-measured."
        )
    if failed:
        print(f"{len(failed)} of {len(reviews)} video(s) should not be published as is")
        return 1
    print(f"all {len(reviews)} video(s) pass; captions are in the same folder")
    return 0


def _cmd_bot(args: argparse.Namespace) -> int:
    from growth.bot import BotError, run

    try:
        return run()
    except BotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _cmd_ledger(args: argparse.Namespace) -> int:
    if not LEDGER_PATH.is_file():
        print("no ledger yet; run `python -m growth run <niche>` first")
        return 0
    rows = [
        json.loads(line)
        for line in LEDGER_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for row in rows[-args.limit :]:
        flag = "published" if row.get("published") else "unposted"
        print(f"[{row.get('status', '?'):<9}] [{flag:<9}] {row.get('niche_id', '')}: {row.get('subject', '')}")
    print(f"\n{len(rows)} videos in ledger: {LEDGER_PATH}")
    return 0


REPO_DIR = Path(__file__).resolve().parent.parent


def _short_path(path: Path | str) -> str:
    """A path the owner can paste, without the server's home directory in it."""
    try:
        return str(Path(path).resolve().relative_to(REPO_DIR))
    except ValueError:
        return str(path)


def _mb(size: float) -> str:
    # 1024-based, like growth/bot.py and like du: the same byte count used to
    # print as 165.2 MB here and 157.5 MB in the chat.
    return f"{size / 1024 / 1024:.1f} MB"


def _duration(hours: float) -> str:
    """A duration read without converting it.

    schedule.py formats its own, but that one is built for the chat and speaks
    Portuguese; this is the terminal's.
    """
    if hours < 1:
        return f"{hours * 60:.0f}min"
    if hours < 48:
        whole = int(hours)
        minutes = round((hours - whole) * 60)
        if minutes >= 60:  # 11.999h is 12h, never 11h60
            whole, minutes = whole + 1, 0
        return f"{whole}h{minutes:02d}" if minutes else f"{whole}h"
    return f"{hours / 24:.0f}d"


def _interval_hours(raw: str) -> float:
    """--interval accepts any number the schedule can clamp, but not a
    non-number: nan and inf would be stored as the default without the clamp
    ever reporting that the asked-for value was dropped.

    Minutes are accepted in the same spellings the chat takes (`30min`, `45m`,
    `2h`), because the hours-only form could not express a sub-hour cadence at
    all and a bare `30` means thirty HOURS.
    """
    from growth.schedule import parse_interval

    value = parse_interval(raw)
    if value is None:
        raise argparse.ArgumentTypeError(
            f"interval must be a finite number of hours, or minutes as "
            f"'30min'; got {raw!r}"
        )
    return value


def _days(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"days must be a number, got {raw!r}")
    if value != value or value < 0 or value == float("inf"):
        raise argparse.ArgumentTypeError(f"days must be zero or more, got {raw!r}")
    return value


# -- auto ------------------------------------------------------------------


def _cadence_note(default_hours: float) -> list[str]:
    """Why the default cadence is the default, where the owner will see it.

    Compressed from the reasoning at the top of growth/schedule.py; the whole
    argument is there and the numbers are not ours to round.
    """
    return [
        f"why {_duration(default_hours)}: buffer's analysis of 11.4M tiktok posts puts the best",
        "views-per-post band at 6-10 posts/week, and two slots a day is one video per",
        "day for each of the two language channels. a render costs ~20 min of two cores,",
        "so the box absorbs both overnight without competing with anything you are doing.",
    ]


def _cmd_auto(args: argparse.Namespace) -> int:
    # Imported on use, as in `bot`: the schedule pulls in the logger and the
    # niche directory, and neither is needed by the other subcommands.
    from growth.schedule import (
        AUTO_PAUSE_FAILURES,
        DEFAULT_INTERVAL_HOURS,
        HORROR_ROTATION,
        MAX_INTERVAL_HOURS,
        MIN_INTERVAL_HOURS,
        STATE_PATH,
        SUSTAINABLE_INTERVAL_HOURS,
        Schedule,
        interval_label,
    )

    # Same default the bot would start with, so `growth auto` on a box with no
    # saved state reports what the bot will actually do rather than a guess.
    schedule = Schedule(default_enabled=auto_produce_default())

    # Interval first, then the switch: `--on` counts the next slot from now, so
    # it has to see the cadence it is going to wait out.
    stored: float | None = None
    if args.interval is not None:
        stored = schedule.set_interval(args.interval)
    if args.on:
        schedule.enable()
    elif args.off:
        schedule.disable()

    interval = schedule.interval_hours
    per_day = 24 / interval if interval else 0.0
    remaining = schedule.seconds_until_next()
    rotation = list(HORROR_ROTATION)

    if args.json:
        print(
            json.dumps(
                {
                    "enabled": schedule.enabled,
                    "interval_hours": interval,
                    "videos_per_day": per_day,
                    "videos_per_week": per_day * 7,
                    "next_niche": schedule.next_niche(),
                    "seconds_until_next": max(remaining, 0.0),
                    "overdue": remaining <= 0,
                    "paused_reason": schedule.paused_reason,
                    "chat_id": schedule.chat_id,
                    "rotation": rotation,
                    "default_interval_hours": DEFAULT_INTERVAL_HOURS,
                    "min_interval_hours": MIN_INTERVAL_HOURS,
                    "max_interval_hours": MAX_INTERVAL_HOURS,
                    "auto_pause_failures": AUTO_PAUSE_FAILURES,
                    "state_path": str(STATE_PATH),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    print()
    print(f"auto:      {'on' if schedule.enabled else 'off'}")
    print(
        f"interval:  {_duration(interval)}"
        f"  ({per_day:.0f} video(s)/day, {per_day * 7:.0f}/week)"
    )
    print(f"next pack: {schedule.next_niche()}")
    if not schedule.enabled:
        print("next slot: not scheduled, auto is off")
    elif remaining <= 0:
        print("next slot: now, the bot takes it on its next tick")
    else:
        print(f"next slot: in {_duration(remaining / 3600)}")
    if schedule.paused_reason:
        print(f"paused:    {schedule.paused_reason}")
    print(f"rotation:  {' -> '.join(rotation)}")
    print(f"state:     {_short_path(STATE_PATH)}")
    print()
    for line in _cadence_note(DEFAULT_INTERVAL_HOURS):
        print(line)

    # Said last, and on stderr, because it is the one line that contradicts
    # what was asked for; exit stays 0 because a value really was stored.
    if stored is not None and abs(stored - args.interval) > 1e-9:
        print(
            # Echoed the way it was asked for: "0.5h" is a number to decode
            # when what was typed was "30min".
            f"\nwarning: {interval_label(args.interval)} is outside the "
            f"allowed {MIN_INTERVAL_HOURS:g}-{MAX_INTERVAL_HOURS:g}h band; "
            f"stored {interval_label(stored)} instead",
            file=sys.stderr,
        )
    return 0


# -- prune -----------------------------------------------------------------

# A task directory touched this recently is treated as a render in flight and
# is never a candidate, whatever --older-than says. The bot and the timer both
# render unattended, so a batch in progress is the normal case, and a render
# takes about twenty minutes with quiet stretches inside it (one long model
# call, one long voice call) during which nothing under the directory changes.
_PRUNE_MIN_QUIET_SECONDS = 3600.0

# The shape purge_task() accepts; anything else under storage/tasks is left
# alone rather than listed as a candidate it would then silently refuse.
_TASK_DIR_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _tree_newest(path: Path) -> float:
    """The newest mtime anywhere in a tree. Decides whether it may be deleted.

    The SIZE is not computed here. It used to be, with a plain sum of
    st_size, while the delete reported its bytes through
    cleanup._tree_bytes -- which discounts hard links and measures what the
    filesystem actually releases. The two disagreed in the same run: a dry
    run offering to free 1.0 MB, then `--yes` reporting 0.0 MB freed, for the
    same directory. The dry run is what an operator reads before deciding, so
    both numbers now come from the one function that gets it right.

    Symlinks count as the link and are never followed, so a link out of the
    tree does not vote on how live it is.
    """
    try:
        info = path.lstat()
    except OSError:
        return 0.0
    newest = info.st_mtime
    if path.is_symlink() or not path.is_dir():
        return newest

    for parent, directories, files in os.walk(path, followlinks=False):
        for name in (*directories, *files):
            try:
                info = os.lstat(os.path.join(parent, name))
            except OSError:
                # Vanished mid-walk: a tree changing under us is exactly what
                # the mtime guard is for.
                continue
            newest = max(newest, info.st_mtime)
    return newest


def _tree_stats(path: Path) -> tuple[int, float]:
    """Releasable bytes and the newest mtime, from the same source the delete
    will report."""
    from growth.cleanup import tree_bytes

    return tree_bytes(path), _tree_newest(path)


def _ledger_by_task() -> dict[str, dict[str, Any]]:
    """Ledger rows keyed by task id, so a leftover directory can be named.

    The directory alone says nothing about whether a video came out of it; the
    ledger is the only place that knows, and the owner cares which.
    """
    if not LEDGER_PATH.is_file():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for line in LEDGER_PATH.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            # A row half-written by a crash must not block reclaiming disk.
            continue
        task_id = str(row.get("task_id") or "") if isinstance(row, dict) else ""
        if task_id:
            rows[task_id] = row
    return rows


def _classify(row: dict[str, Any] | None) -> tuple[str, str]:
    """What this leftover directory is, and what the owner loses with it.

    A row is read as untrusted data: the ledger is append-only JSONL that a
    failed write, an editor or an older build can leave misshapen, and one bad
    row used to raise out of here and abort the whole prune --- which, run
    daily from the bot, meant the disk silently stopped being reclaimed and the
    chat said nothing.
    """
    if row is None:
        return "foreign", "not in growth's ledger; another tool rendered this"
    subject = f"{row.get('niche_id', '')}: {row.get('subject', '')}".strip(": ")
    if row.get("published"):
        return "delivered", f"{subject} (already sent to telegram)"
    files = row.get("files")
    if row.get("status") == "succeeded" and files:
        kept = ""
        if isinstance(files, list) and files and isinstance(files[0], str):
            kept = _short_path(files[0])
        return "rendered", f"{subject} (video kept at {kept})" if kept else subject
    stage = row.get("failed_stage") or row.get("error") or "unknown stage"
    return "failed", f"{subject} (render failed: {str(stage)[:48]})"


def _disk_lines(report: dict[str, int]) -> list[str]:
    lines = [f"  {_short_path(root):<28} {_mb(size):>10}" for root, size in report.items()]
    lines.append(f"  {'total':<28} {_mb(sum(report.values())):>10}")
    return lines


def _cmd_prune(args: argparse.Namespace) -> int:
    # Imported on use, as in `bot`: cleanup reaches into the engine's config,
    # and a broken install there must not cost the other subcommands.
    from growth.cleanup import TASKS_DIR, disk_report, purge_task

    # The quiet floor wins over --older-than, so `--older-than 0 --yes` still
    # cannot take the directory of the render that is running right now.
    quiet_seconds = max(args.older_than * 86400.0, _PRUNE_MIN_QUIET_SECONDS)
    cutoff = time.time() - quiet_seconds

    rows = _ledger_by_task()
    candidates: list[dict[str, Any]] = []
    held = 0
    foreign = 0
    foreign_bytes = 0
    try:
        entries = sorted(TASKS_DIR.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not _TASK_DIR_PATTERN.fullmatch(entry.name):
            continue
        size, touched = _tree_stats(entry)
        if touched > cutoff:
            held += 1
            continue
        kind, detail = _classify(rows.get(entry.name))
        # storage/tasks is NOT growth's private scratch space: it is
        # utils.task_dir(), shared with the engine's API and WebUI, which serve
        # storage/tasks/<id>/final-1.mp4 as the only copy of a video nobody
        # copied out. A directory with no row in growth's ledger was rendered
        # by something else, and this command runs unattended from the bot
        # every day --- so deleting it is somebody's video gone, with a line in
        # a log nobody reads. Growth's own renders always file a row, failures
        # included, so "not in the ledger" really does mean "not ours".
        if kind == "foreign" and not args.include_foreign:
            foreign += 1
            foreign_bytes += size
            continue
        candidates.append(
            {"path": entry, "id": entry.name, "bytes": size, "kind": kind, "detail": detail}
        )

    print("\ndisk now:")
    for line in _disk_lines(disk_report()):
        print(line)

    window = _duration(quiet_seconds / 3600)
    if foreign:
        print(
            f"\n{foreign} directory(ies) holding {_mb(foreign_bytes)} were rendered by "
            "something other than growth (no ledger row) and are left alone."
        )
        print("  the api and webui serve those as the only copy of their video.")
        print("  on a box that runs nothing else: growth prune --include-foreign --yes")
    if not candidates:
        print(f"\nnothing to prune: no task directory has been idle for {window}")
        if held:
            print(f"{held} directory(ies) still active, left alone")
        return 0

    total = sum(item["bytes"] for item in candidates)
    failures = 0
    freed = 0
    # Deleted first and reported after, so cleanup's own log of what it removed
    # does not land in the middle of the table the owner is reading.
    for item in candidates:
        if not args.yes:
            continue
        # Re-measured right before the delete: scanning costs a walk per
        # directory, and a render may have started writing in one since.
        _, touched = _tree_stats(item["path"])
        if touched > time.time() - _PRUNE_MIN_QUIET_SECONDS:
            item["kind"] = "skip"
            item["detail"] = "touched while this ran, left alone"
            held += 1
            continue
        freed += purge_task(item["id"])
        if item["path"].exists():
            failures += 1
            item["kind"] = "FAIL"
            item["detail"] = "not removed; see the log above"

    # Counted from what the loop actually did, not from the candidate list:
    # the header used to say "removed 3" above rows marked [skip] and [FAIL].
    done = sum(1 for item in candidates if item["kind"] not in ("skip", "FAIL"))
    verb = f"removed {done}" if args.yes else f"would remove {len(candidates)}"
    print(f"\n{verb} task directory(ies) idle for over {window}:")
    for item in candidates:
        print(f"  [{item['kind']:<9}] {item['id'][:8]} {_mb(item['bytes']):>10}  {item['detail']}")

    print()
    if held:
        print(f"{held} directory(ies) still active or newer than that, left alone")
    if args.yes:
        print(f"freed {_mb(freed)}")
        # Delivery removes the video and leaves the dated folder it sat in,
        # one per pack per day, and nothing else collects those.
        from growth.cleanup import purge_empty_dirs

        empty = purge_empty_dirs()
        if empty:
            print(f"removed {empty} empty folder(s) left behind by delivery")
        print("\ndisk after:")
        for line in _disk_lines(disk_report()):
            print(line)
        if failures:
            print(f"error: {failures} directory(ies) could not be removed", file=sys.stderr)
            return 1
        return 0

    print(f"dry run: nothing was removed; would free {_mb(total)}")
    print(f"\nto remove them:\n  python -m growth prune --older-than {args.older_than:g} --yes")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="growth",
        description="Plan and render batches of niche videos on the render engine.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    configure = subparsers.add_parser(
        "config", help="set api keys in config.toml without editing it by hand"
    )
    configure.add_argument("--pexels", help="pexels api key")
    configure.add_argument("--pixabay", help="pixabay api key")
    configure.add_argument("--llm", help="llm provider id, e.g. gemini")
    configure.add_argument("--llm-key", help="api key for the provider given by --llm")
    configure.add_argument(
        "--llm-model",
        help="explicit model name; needed when the provider default is not on your plan",
    )
    configure.add_argument(
        "--niche",
        help="apply this pack's generated-image style, for packs that declare one",
    )
    configure.add_argument(
        "--image-key", help="api key for the image endpoint given by --niche"
    )
    configure.add_argument("--telegram-token", help="bot token from @BotFather")
    configure.add_argument(
        "--telegram-user",
        action="append",
        metavar="USER_ID",
        help="telegram user allowed to drive the bot; repeat for more than one",
    )
    configure.add_argument(
        "--publish-key",
        help=(
            "api key from upload-post.com; turns on automatic posting to the "
            "accounts you connected there, which is the last step nothing but "
            "you can take"
        ),
    )
    configure.add_argument(
        "--publish-user",
        help="your upload-post.com profile name, if it is not the default",
    )
    configure.add_argument(
        "--publish-platform",
        action="append",
        metavar="NAME",
        help="where to post; repeat for more, e.g. --publish-platform tiktok",
    )
    configure.set_defaults(func=_cmd_config)

    doctor = subparsers.add_parser(
        "doctor", help="check this machine and config before rendering"
    )
    doctor.add_argument(
        "--skip-network",
        action="store_true",
        help="only run local checks, no provider calls",
    )
    doctor.add_argument(
        "--niche",
        default=None,
        help="check the material source this pack uses, not the global default",
    )
    doctor.add_argument(
        "--json", action="store_true", help="machine-readable results"
    )
    doctor.set_defaults(func=_cmd_doctor)

    listing = subparsers.add_parser("niches", help="list niche packs by earning profile")
    listing.add_argument("--json", action="store_true", help="machine readable output")
    listing.set_defaults(func=_cmd_niches)

    planning = subparsers.add_parser("plan", help="generate briefs and a batch manifest")
    planning.add_argument("niche", help="niche pack id, see `growth niches`")
    planning.add_argument("--count", type=int, default=5, help="number of videos")
    planning.add_argument("--seed", type=int, default=None, help="reproducible variation")
    planning.add_argument(
        "--aspect",
        choices=["9:16", "16:9", "1:1"],
        default=None,
        help="override the pack default; 16:9 is the long-form cut",
    )
    planning.add_argument(
        "--paragraphs",
        type=int,
        default=None,
        help="script length in paragraphs, 1-10; raise it for long-form",
    )
    planning.add_argument(
        "--theme",
        default=None,
        metavar="TEXT",
        help=(
            "narrow this batch to one subject, in your own words; the pack "
            "still supplies the style, the angles and the guardrails"
        ),
    )
    planning.set_defaults(func=_cmd_plan)

    producing = subparsers.add_parser("produce", help="render an existing plan directory")
    producing.add_argument("plan_dir", help="directory containing plan.json")
    producing.add_argument(
        "--stop-at",
        default="video",
        choices=["script", "terms", "audio", "subtitle", "materials", "video"],
        help="stop the pipeline early, for dry runs",
    )
    producing.add_argument("--timeout", type=int, default=6 * 60 * 60)
    producing.add_argument(
        "--quiet", action="store_true", help="hide the engine's render log"
    )
    producing.set_defaults(func=_cmd_produce)

    running = subparsers.add_parser("run", help="plan and render in one step")
    running.add_argument("niche")
    running.add_argument("--count", type=int, default=3)
    running.add_argument("--seed", type=int, default=None)
    running.add_argument("--aspect", choices=["9:16", "16:9", "1:1"], default=None)
    running.add_argument("--paragraphs", type=int, default=None)
    running.add_argument(
        "--theme",
        default=None,
        metavar="TEXT",
        help=(
            "narrow this batch to one subject, in your own words; the pack "
            "still supplies the style, the angles and the guardrails"
        ),
    )
    running.add_argument("--timeout", type=int, default=6 * 60 * 60)
    running.add_argument(
        "--quiet", action="store_true", help="hide the engine's render log"
    )
    running.set_defaults(func=_cmd_run)

    reviewer = subparsers.add_parser(
        "review", help="check produced videos against the rules that let them earn"
    )
    reviewer.add_argument(
        "--limit", type=int, default=10, help="how many recent videos to check"
    )
    reviewer.set_defaults(func=_cmd_review)

    telegram = subparsers.add_parser(
        "bot", help="drive the pipeline from telegram and receive the videos there"
    )
    telegram.set_defaults(func=_cmd_bot)

    ledger = subparsers.add_parser("ledger", help="show what has been produced")
    ledger.add_argument("--limit", type=int, default=20)
    ledger.set_defaults(func=_cmd_ledger)

    auto = subparsers.add_parser(
        "auto", help="show or change the cadence the bot renders on without being asked"
    )
    switch = auto.add_mutually_exclusive_group()
    switch.add_argument(
        "--on", action="store_true", help="render on the cadence from now on"
    )
    switch.add_argument(
        "--off", action="store_true", help="stop rendering unasked; settings are kept"
    )
    auto.add_argument(
        "--interval",
        type=_interval_hours,
        default=None,
        metavar="HOURS",
        help=(
            "time between videos: hours (12, 12h) or minutes (30min). "
            "1h to 168h; outside that band it is clamped"
        ),
    )
    auto.add_argument("--json", action="store_true", help="machine readable output")
    auto.set_defaults(func=_cmd_auto)

    pruning = subparsers.add_parser(
        "prune", help="reclaim the disk left by failed renders and timer batches"
    )
    pruning.add_argument(
        "--yes",
        action="store_true",
        help="actually delete; without it this only reports what it would delete",
    )
    pruning.add_argument(
        "--older-than",
        type=_days,
        default=7.0,
        metavar="DAYS",
        help="only touch directories idle for longer than this, default 7",
    )
    pruning.add_argument(
        "--include-foreign",
        action="store_true",
        help=(
            "also remove task directories with no row in growth's ledger. "
            "storage/tasks is shared with the api and webui, which serve those "
            "as the only copy of their video; only pass this on a box that "
            "renders nothing but growth batches"
        ),
    )
    pruning.set_defaults(func=_cmd_prune)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (NicheError, PlanError, ProduceError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ImportError as exc:
        # `auto` and `prune` load their modules on use, so a half-installed
        # checkout fails here rather than at startup; a traceback would read
        # like a crash when the answer is a missing dependency.
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        # Piping into head/less closes stdout early; that is not a failure.
        sys.stdout = None
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
