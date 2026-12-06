"""Reclaim the disk a finished video leaves behind.

A render costs far more disk than the video it delivers. The engine keeps a
working directory per task under `storage/tasks/<task_id>` holding
`combined-1.mp4` *and* `final-1.mp4`, plus audio.mp3, subtitle.srt, script.json
and every generated scene image; `growth.produce.collect` then copies the
finished file into `storage/growth/out`. Measured on this checkout, that is
76 MB of working files against 27 MB of delivered video, so deleting only the
delivered copy would leave three quarters of the waste in place.

On a free-tier VPS that gap is the whole budget, so this module removes both:
the working directory of a render, and what a delivered ledger row left behind.

This is the one module in the repo that destroys data, so every path is proven
to sit inside `REMOVABLE_ROOTS` before anything is removed, using the repo's
own containment check (`app.utils.file_security.resolve_path_within_directory`,
which realpaths both sides and compares with commonpath). Anything else -- an
absolute path elsewhere, a `..` escape, a symlink whose target leaves the tree,
a task id that is not a bare UUID -- is refused and logged, never deleted.
A path that is already gone is not an error: deletion is idempotent so that a
caller can retry after a partial failure.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Any

from loguru import logger

from app.utils import file_security, utils
from growth.produce import OUT_DIR

# The base `utils.task_dir()` joins a task id onto, resolved once so that the
# guards below compare real paths. The base is taken from `utils.storage_dir()`
# rather than by calling `utils.task_dir()` because that helper creates the
# directory as a side effect, which an import of a cleanup module should not do.
TASKS_DIR = (Path(utils.storage_dir()) / "tasks").resolve()

# Where `growth.produce.collect` files the finished videos it hands to the phone.
DELIVERED_DIR = OUT_DIR.resolve()

# The only directories anything may be deleted from. Nothing else: not the
# ledger, not the plans, not the niche packs, not the repo.
REMOVABLE_ROOTS: tuple[Path, ...] = (TASKS_DIR, DELIVERED_DIR)

# A task id becomes a path segment, so it is accepted only in the exact shape
# the engine generates: `utils.get_uuid()` returns `str(uuid4())`, cli.py's
# own `--task-id` validator refuses anything that is not a UUID for precisely
# this reason, and the WebUI normalises through `UUID(...)` too. The literal
# string is matched rather than parsed with `UUID()`, because that constructor
# also accepts `{...}`, `urn:uuid:...` and unhyphenated forms whose canonical
# value no longer names the directory the engine created on disk.
_TASK_ID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _released(info: os.stat_result) -> int:
    """What removing this file actually gives back to the filesystem.

    st_blocks where the platform reports it, st_size otherwise. The two differ
    for a sparse file -- a 100 MB preallocated or truncated download, which an
    interrupted ffmpeg output is one way to produce, holds 0 blocks and
    releases nothing -- and a plain st_size sum reported its full size as
    reclaimed. Same direction as the reflink case the docstring below admits
    to, but unbounded.
    """
    blocks = getattr(info, "st_blocks", None)
    if blocks is None:
        return info.st_size
    # Capped at the apparent size: a filesystem storing metadata inline, or
    # rounding up to a block, must not make a 30-byte file report 4 KB.
    return min(info.st_size, blocks * 512)


def tree_bytes(path: Path) -> int:
    """Public name for _tree_bytes, so the prune command's dry run and its
    delete report the same number from the same code."""
    return _tree_bytes(path)


def _tree_bytes(path: Path) -> int:
    """Bytes that removing this file or tree would actually release.

    Content only: a directory inode costs a block, but counting those would
    make the figure drift with the number of scene folders rather than with
    the video, so only file content is reported. A missing path holds nothing.

    Two things make a plain sum of file sizes a lie, and the owner is told this
    number in MB:

    * A hard link. Removing one link to an inode frees nothing while another
      link keeps the content alive, so an inode is counted once, and only when
      every link it has was found inside the tree being removed.
    * Symlinks, which count as the link itself and are never followed, so a
      link into /etc never inflates the figure (nor, below, gets followed when
      deleting).

    Reflinks are the one case left wrong, and deliberately so: a copy sharing
    extents on btrfs or XFS reports its full size and a link count of one, and
    stat offers no way to ask whose extents they are. On such a filesystem
    this is an upper bound, which is why nothing here promises more than that.
    """
    try:
        info = path.lstat()
    except OSError:
        return 0
    if path.is_symlink():
        # Through _released like everything else, so the top-level branch and
        # the walk below cannot disagree about the same link. On Linux a short
        # target is stored inside the inode, so the honest answer is usually
        # zero: removing the link gives no blocks back.
        return _released(info)
    if not path.is_dir():
        # Another link elsewhere means this delete releases nothing.
        return 0 if info.st_nlink > 1 else _released(info)

    # (device, inode) -> size, links found in the tree, links on the filesystem.
    found: dict[tuple[int, int], tuple[int, int, int]] = {}
    for parent, directories, files in os.walk(path, followlinks=False):
        # A symlink to a directory is listed among `directories`; counting it
        # here and never walking into it is what keeps the figure honest.
        for name in (*directories, *files):
            try:
                info = os.lstat(os.path.join(parent, name))
            except OSError:
                # Vanished mid-walk, or unreadable: it is not ours to count.
                continue
            if S_ISDIR(info.st_mode):
                continue
            key = (info.st_dev, info.st_ino)
            size, seen, links = found.get(key, (_released(info), 0, info.st_nlink))
            found[key] = (size, seen + 1, links)

    return sum(
        size for size, seen, links in found.values() if seen >= links
    )


def _resolve_removable(
    candidate: str | Path, what: str, roots: tuple[Path, ...] | None = None
) -> Path | None:
    """Resolve a path and prove it sits strictly inside one of REMOVABLE_ROOTS.

    `roots` narrows which of them are acceptable. A delivered file is supposed
    to name storage/growth/out; accepting storage/tasks for it as well let a
    ledger row reach into another task's working directory and take a live
    render's output, or the only diagnostic a failed one left behind.

    Returns the resolved real path, or None when it is empty, relative, a
    removable root itself, or outside the tree. Every refusal is logged; the
    caller removes nothing in that case.
    """
    # Not stripped. Trimming turned "<dir>/a.mp4\n" into a valid path naming a
    # DIFFERENT file -- the neighbour without the newline -- and deleted that
    # one while the file the row actually named survived, so the next purge did
    # it again. A row that did not parse cleanly is not a thing to normalise
    # right before an unlink.
    raw = str(candidate)
    if not raw.strip():
        logger.warning(f"cleanup refused an empty {what}")
        return None
    if raw != raw.strip():
        logger.warning(f"cleanup refused a {what} with surrounding whitespace: {raw!r}")
        return None
    # A relative path means something different from every working directory,
    # which is not a question to guess at right before deleting something.
    if not os.path.isabs(raw):
        logger.warning(f"cleanup refused a relative {what}: {raw!r}")
        return None

    for root in roots or REMOVABLE_ROOTS:
        try:
            # The repo's containment check: it realpaths both sides, so "..",
            # duplicate separators and symlinks are collapsed before the
            # comparison, and a symlink whose target escapes the root fails
            # here. require_file=False lets an already-deleted path resolve,
            # which is what keeps deletion idempotent.
            resolved = Path(
                file_security.resolve_path_within_directory(
                    str(root), raw, require_file=False
                )
            )
        except ValueError:
            continue
        # Compared against the RESOLVED root. The constants are resolved at
        # import, but a root that did not exist then and is later created as a
        # symlink leaves this process holding an unresolved one -- and the bot
        # imports this module weeks before it runs. Unresolved, the comparison
        # misses and a path that resolves back to the root wipes all of it.
        if resolved == root.resolve():
            logger.warning(f"cleanup refused to remove the root itself: {resolved}")
            return None
        # Same filesystem as its root, or it is a mount point. realpath follows
        # symlinks and nothing else, so a directory MOUNTED under a root
        # resolves to itself, passes containment, and rmtree then empties
        # storage that lives outside the roots entirely. An operator short of
        # disk mounting a bigger volume under storage/tasks is the ordinary way
        # to arrive here, and this command runs unattended.
        try:
            if resolved.stat().st_dev != root.stat().st_dev:
                logger.warning(
                    f"cleanup refused a {what} on another filesystem, "
                    f"it is a mount point: {resolved}"
                )
                return None
        except OSError:
            # Already gone, or unreadable. Deletion is idempotent, so letting
            # it through costs nothing; _remove finds nothing to do.
            pass
        return resolved

    roots = ", ".join(str(root) for root in REMOVABLE_ROOTS)
    logger.warning(f"cleanup refused a {what} outside [{roots}]: {raw}")
    return None


def _remove(path: Path) -> int:
    """Delete one already-validated path and return the bytes it freed.

    A path that is already gone frees nothing and raises nothing, so a caller
    retrying after a partial failure sees the same result as a clean run.
    """
    freed = _tree_bytes(path)
    try:
        if path.is_symlink():
            # `path` is a realpath, so this only catches a link that appeared
            # after the check. Drop the link, never what it points at.
            path.unlink()
        elif path.is_dir():
            # rmtree unlinks symlinks inside the tree instead of descending
            # into them, so nothing outside the root is reachable from here.
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
        else:
            return 0
    except OSError as exc:
        # Report and carry on: one unreadable file must not abort the purge of
        # everything else, and the caller can retry what is still there.
        logger.error(f"cleanup could not remove {path}: {exc}")
        return 0

    # A silent delete is indistinguishable from a bug when someone later asks
    # where a file went, so say what went and how much it was worth.
    logger.info(f"cleanup freed {freed} bytes: {path}")
    return freed


def purge_task(task_id: str) -> int:
    """Remove one render task's working directory. Returns bytes freed.

    This is the big win: the per-task directory holds both the intermediate
    `combined-*.mp4` and the final render, plus the audio, subtitles, script
    and scene images. Returns 0 -- without raising -- when the id is refused or
    the directory is already gone.
    """
    # Not stripped. Trimming whitespace would turn a malformed id into a valid
    # one -- "<uuid>\n" is what a row read a line at a time looks like -- and
    # acting on a row that did not parse cleanly is not a thing to do right
    # before an rmtree. The engine emits bare uuid4 strings; nothing it
    # produces needs trimming.
    task_id = task_id or ""
    if not _TASK_ID_PATTERN.fullmatch(task_id):
        # Covers an empty or missing id, "../..", and anything else that would
        # mean something other than a directory name under storage/tasks.
        logger.warning(f"cleanup refused a task id that is not a UUID: {task_id!r}")
        return 0

    # The id is proven to be a bare UUID and cannot escape, but the assembled
    # path still goes through containment: storage/tasks may itself be a link,
    # and the entry under it may be one too.
    entry = TASKS_DIR / task_id
    # Refused before resolving. tasks/A as a symlink to tasks/B is contained
    # either way, so containment lets it past -- and then purge_task(A) deletes
    # B's tree, reports B's bytes against A, and leaves A behind to do it again
    # on the next run. A task directory is a directory, never a link to one.
    if entry.is_symlink():
        logger.warning(f"cleanup refused a task directory that is a symlink: {entry}")
        return 0
    target = _resolve_removable(entry, "task directory")
    if target is None:
        return 0
    return _remove(target)


def purge_delivered(record: dict[str, Any]) -> int:
    """Remove what a delivered ledger row left behind. Returns bytes freed.

    A row names the collected copies under storage/growth/out in `files` and
    the render that produced them in `task_id`; both go. The row's
    `subtitle_path` lives inside that task directory and goes with it.

    Whether the video actually reached the phone is the caller's judgement --
    this only removes what the row names, and only from the removable roots.
    """
    freed = 0
    for entry in record.get("files") or []:
        delivered = _resolve_removable(
            entry, "delivered file", roots=(DELIVERED_DIR,)
        )
        if delivered is None:
            continue
        # A ledger row is data, and `files` is supposed to name the collected
        # videos. A row naming a directory would hand _remove a whole tree to
        # rmtree, inside a root where that call is allowed -- so containment
        # would not catch it. Checked here rather than in _resolve_removable
        # because purge_task resolves a directory on purpose.
        if not _is_regular_file(delivered):
            continue
        freed += _remove(delivered)

    freed += purge_task(str(record.get("task_id") or ""))
    return freed


def _is_regular_file(path: Path) -> bool:
    """True for a plain file, False for anything else that still exists.

    A path that is already gone passes: the row has nothing left to remove and
    saying so keeps a second purge of the same row a no-op rather than a
    warning.
    """
    try:
        return S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.warning(f"cleanup refused an unreadable delivered file {path}: {exc}")
        return False


def purge_empty_dirs() -> int:
    """Remove directories under the removable roots that hold nothing.

    Delivery removes the video but leaves the dated folder it sat in, and the
    rotation makes one per pack per day, so a box producing twice a day
    accumulates empty directories forever -- nothing else collects them,
    because every other path here is keyed on a task id or a ledger row.

    Only EMPTY ones, deepest first, and never a root. Returns how many went.
    Directories hold no content, so this frees inodes rather than bytes and
    reports a count rather than a size.
    """
    removed = 0
    for root in REMOVABLE_ROOTS:
        if not root.is_dir():
            continue
        try:
            # Deepest first, so a folder emptied by removing its children
            # becomes removable in the same pass.
            walked = sorted(
                (Path(parent) for parent, _, _ in os.walk(root, followlinks=False)),
                key=lambda path: len(path.parts),
                reverse=True,
            )
        except OSError as exc:
            logger.warning(f"could not scan {root} for empty directories: {exc}")
            continue
        for folder in walked:
            if folder == root or folder.is_symlink():
                continue
            try:
                # rmdir refuses a non-empty directory itself, which is the
                # guarantee that matters: no check-then-act race can make this
                # take something that has content.
                folder.rmdir()
                removed += 1
            except OSError:
                continue
    if removed:
        logger.info(f"cleanup removed {removed} empty directory(ies)")
    return removed


def disk_report() -> dict[str, int]:
    """Bytes currently held under each removable root, keyed by root path.

    Deletes nothing, so a caller can report what is being used -- and what a
    purge would be worth -- before touching anything.
    """
    return {str(root): _tree_bytes(root) for root in REMOVABLE_ROOTS}
