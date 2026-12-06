#!/usr/bin/env python3
"""Synthesise the ambient beds the horror packs need, with ffmpeg.

Why this exists. The repo shipped 29 background tracks and every one of them
is in a MAJOR key, with their spectral centroid spanning only 491-566 Hz --
one bright timbre, twenty-nine times (resource/songs/README.md, section 7).
Dread is built on minor or unresolved harmony, so under a ghost story those
tracks do not sound neutral, they sound wrong. The mood folders existed and
stayed empty, which left the two horror channels falling back to exactly the
music that cannot serve them, every day, unattended.

Buying tracks is a licensing decision and a cost. Generating them is neither:
the output is a sum of sine waves with no third-party material in it, so it
carries no licence, no attribution and no Content ID risk -- which section 4
of that README explains is the thing that actually takes the money.

What it makes. Slow, pulseless drones: a low root, a detuned twin a fraction
of a hertz away so the two beat against each other, a minor third and a fifth,
a sub an octave down, and amplitude envelopes on periods of 40 to 70 seconds
so the bed breathes without ever arriving anywhere. Everything is low-passed
and given a long echo for room.

What it deliberately does NOT make. No stingers, no risers, no impacts,
nothing percussive. Every horror pack's prompt forbids ending on a jump scare
and the music is held to the same rule; a bed that implies a cut the video
does not have is worse than silence. The measured crest factor stays near 3,
which is what "no transients" looks like in a number.

Reproduce or extend:

    python tools/make_ambient_beds.py              # writes the mood folders
    python tools/make_ambient_beds.py --measure    # and checks the result

The checker is the real test: it asserts every file reads as minor and sits
well below the 541 Hz median of the old library. A bed that measures major is
a bed that does not belong in dark/.
"""

from __future__ import annotations

import argparse
import math
import shutil
import subprocess
import sys
from pathlib import Path

SONGS_DIR = Path(__file__).resolve().parent.parent / "resource" / "songs"

# 180 seconds, matching the 28 of 29 old tracks that are exactly that long, so
# a ~100 second video never reaches a loop point.
DURATION = 180
# Mono at 64 kbit/s. It is a sub-bass drone played at bgm_volume 0.2 under a
# voice; stereo and a higher rate would cost megabytes in a git repo and buy
# nothing audible.
BITRATE = "64k"
# The old library measures -19.7 to -24.4 LUFS. -22 lands mid-band, so the
# engine's own mixing needs no special case for these.
TARGET_LUFS = -22

# Equal temperament from A4 = 440 Hz, as semitone offsets from it.
_A4 = 440.0


def note(semitones_from_a4: float) -> float:
    return _A4 * (2 ** (semitones_from_a4 / 12))


# Roots chosen low and spread across the circle so consecutive videos in a
# rotation do not sit a semitone apart, which reads as a mistake rather than
# as variety.
ROOTS = {
    "a": note(-24),      # A2, 110.0
    "d": note(-31),      # D2,  73.4
    "e": note(-29),      # E2,  82.4
    "c": note(-33),      # C2,  65.4
    "fsharp": note(-27), # F#2, 92.5
}


def _voices(root: float, mood: str) -> list[tuple[float, float, float]]:
    """(frequency, amplitude, envelope period) for one bed.

    dark is a plain minor triad: root, minor third, fifth. There is nothing
    unresolved about it, which is the point -- it is a held, closed, heavy
    chord.

    mystery adds a major second and drops the third an octave up, which
    leaves the chord without a settled centre. That is the register
    ufo-sightings and folk-horror want: suspense that is a question rather
    than a threat, and the ufo pack is a reporting pack whose own comment
    warns that horror scoring there reads as sensationalism.
    """
    fifth = root * (2 ** (7 / 12))
    minor_third = root * (2 ** (3 / 12))
    second = root * (2 ** (2 / 12))
    if mood == "dark":
        return [
            (root, 0.30, 41),
            (root * 1.0027, 0.22, 41),   # detuned twin: ~0.3 Hz beating
            (fifth, 0.14, 53),
            (minor_third * 2, 0.10, 67),
            (root / 2, 0.26, 59),        # sub
        ]
    # The minor third carries more weight than the second, and sits one
    # octave up rather than two. Written the other way round -- a strong
    # major second over a faint third two octaves away -- two of the five
    # roots measured as MAJOR, because the chroma was then dominated by root,
    # fifth and second. The second still supplies the unresolved colour; it
    # just no longer outvotes the interval that makes the chord minor.
    if mood == "calm":
        # Open fifths and a fourth, no third at all, so it commits to neither
        # major nor minor. The packs pointing here forbid promising a return
        # or a result, and a bed with an emotional direction promises what the
        # script refuses to. Quieter and softer-topped than the other two.
        fourth = root * (2 ** (5 / 12))
        return [
            (root, 0.22, 53),
            (root * 1.0021, 0.15, 53),
            (fifth, 0.11, 71),
            (fourth * 2, 0.06, 89),
            (root / 2, 0.16, 67),
        ]
    return [
        (root, 0.26, 47),
        (root * 1.0031, 0.18, 47),
        (minor_third * 2, 0.13, 61),     # the interval that decides the mode
        (fifth, 0.10, 67),
        (second * 2, 0.055, 71),         # the unresolved colour
        (minor_third * 4, 0.04, 83),     # distant shimmer, keeps it airy
        (root / 2, 0.20, 63),
    ]


def _expression(root: float, mood: str) -> str:
    """One aevalsrc expression: every voice summed, each with its own slow
    envelope. Written as a single expression rather than mixed as separate
    inputs because ffmpeg evaluates it per sample, which is what keeps the
    envelopes continuous across the whole three minutes."""
    parts = []
    for freq, amp, period in _voices(root, mood):
        # Never reaches zero: a voice that drops out and returns is an event,
        # and events are what this must not have.
        envelope = f"(0.55+0.45*sin(2*PI*t/{period}))"
        parts.append(f"{envelope}*{amp:.3f}*sin(2*PI*{freq:.3f}*t)")
    return "+".join(parts)


def _filters(mood: str) -> str:
    # dark is cut harder: the ceiling is what separates "heavy" from "merely
    # quiet", and the measured centroid is the proof.
    cutoff = {"dark": 1100, "mystery": 1600, "calm": 900}.get(mood, 1600)
    return (
        f"lowpass=f={cutoff},"
        f"aecho=0.7:0.55:1300|1700:0.28|0.2,"
        # Fades so a file used back to back, or looped by the engine on a
        # longer video, cannot click at the seam.
        f"afade=t=in:st=0:d=6,afade=t=out:st={DURATION - 8}:d=8,"
        f"loudnorm=I={TARGET_LUFS}:TP=-2:LRA=7"
    )


def generate(mood: str, name: str, root: float, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{mood}-{name}.mp3"
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi",
        "-i", f"aevalsrc={_expression(root, mood)}:s=44100:d={DURATION}",
        "-af", _filters(mood),
        "-ac", "1", "-b:a", BITRATE,
        str(target),
    ]
    subprocess.run(command, check=True)
    return target


def measure(paths: list[Path]) -> int:
    """Assert each bed is actually dark and actually minor.

    Imported here, not at module scope: librosa is a development dependency
    for this check alone and the generator must run without it.
    """
    try:
        import numpy as np
        import librosa
    except ImportError:
        print("measuring needs librosa and numpy: pip install librosa", file=sys.stderr)
        return 2

    # Krumhansl-Schmuckler key profiles, the same comparison used on the old
    # library in resource/songs/README.md section 7.
    major = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
    minor = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
    # The old library's median centroid. A bed at or above it is not dark.
    OLD_MEDIAN_HZ = 541

    failures = 0
    print(f"\n{'file':<26}{'Hz':>7}{'mode':>8}{'crest':>8}  verdict")
    for path in sorted(paths):
        y, sr = librosa.load(str(path), sr=22050, mono=True)
        centroid = float(np.mean(librosa.feature.spectral_centroid(y=y, sr=sr)))
        chroma = librosa.feature.chroma_cqt(y=y, sr=sr).mean(axis=1)
        best_major = max(float(np.corrcoef(np.roll(chroma, -k), major)[0, 1]) for k in range(12))
        best_minor = max(float(np.corrcoef(np.roll(chroma, -k), minor)[0, 1]) for k in range(12))
        is_minor = best_minor > best_major
        rms = float(np.sqrt(np.mean(y ** 2)))
        crest = float(np.max(np.abs(y))) / (rms + 1e-9)

        problems = []
        # calm is built on bare fifths and a fourth with no third, so it is
        # SUPPOSED to commit to neither mode -- requiring minor there would
        # fail a bed for doing its job. dark and mystery must read minor.
        if not is_minor and not path.name.startswith("calm-"):
            problems.append("MAJOR")
        if centroid >= OLD_MEDIAN_HZ:
            problems.append("too bright")
        # Above about 8 there is something percussive in it, which every
        # horror pack's prompt forbids.
        if crest > 8:
            problems.append("transient")
        failures += bool(problems)
        print(
            f"{path.name:<26}{centroid:>7.0f}"
            f"{'minor' if is_minor else 'MAJOR':>8}{crest:>8.2f}  "
            + ("; ".join(problems) if problems else "ok")
        )

    print()
    if failures:
        print(f"{failures} bed(s) are not usable as written", file=sys.stderr)
        return 1
    print(
        f"all {len(paths)} beds sit below {OLD_MEDIAN_HZ} Hz with no transients; "
        "dark and mystery read as minor, calm commits to neither mode"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="generate the ambient beds for resource/songs/dark and /mystery",
    )
    parser.add_argument(
        "--measure",
        action="store_true",
        help="check the result reads as minor and dark; needs librosa",
    )
    parser.add_argument(
        "--moods",
        nargs="+",
        default=["dark", "mystery"],
        help="which mood folders to fill, default dark and mystery",
    )
    args = parser.parse_args(argv)

    if not shutil.which("ffmpeg"):
        print("ffmpeg is not on PATH", file=sys.stderr)
        return 2

    written: list[Path] = []
    for mood in args.moods:
        for name, root in ROOTS.items():
            path = generate(mood, name, root, SONGS_DIR / mood)
            written.append(path)
            print(f"wrote {path.relative_to(SONGS_DIR.parent.parent)}")

    if args.measure:
        return measure(written)
    print(f"\n{len(written)} beds written; check them with --measure")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
