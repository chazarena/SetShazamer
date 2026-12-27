"""SetShazamer scanning engine.

Slices a long mix through ffmpeg pipes (no temp files, no full-file decode),
fingerprints each slice with shazamio, and folds the matches into a
deduplicated, timestamped tracklist. Nothing in here touches the GUI: progress
and results leave through an ``emit`` callback, and ``ScanWorker`` runs the
whole thing on its own thread with its own asyncio event loop.

Run ``python scanner.py <file>`` for a headless scan.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import queue
import random
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterator


def use_bundled_certificates() -> None:
    """Point OpenSSL at certifi's root certificates unless the user chose their own.

    python.org's Python and packaged apps have no usable roots by default, which
    makes every Shazam and Spotify request fail with CERTIFICATE_VERIFY_FAILED.
    """
    if not os.environ.get("SSL_CERT_FILE"):
        import certifi

        os.environ["SSL_CERT_FILE"] = certifi.where()


use_bundled_certificates()  # Before aiohttp, which loads its certificates on import.

import aiohttp  # noqa: E402
from aiohttp_retry import ExponentialRetry  # noqa: E402
from shazamio import (  # noqa: E402
    BadResponseStatus,
    FailedDecodeJson,
    HTTPClient,
    RateLimited,
    Shazam,
    SignatureError,
)

log = logging.getLogger("setshazamer.scanner")

SUPPORTED_EXTENSIONS = (".mp3", ".mp4", ".wav", ".m4a", ".flac", ".mkv", ".webm", ".ogg", ".opus", ".aac")

SLICE_SECONDS = 12  # Shazam's own window; 15 s and up returns no matches.
MIN_STEP_SECONDS = 30
MAX_STEP_SECONDS = 180
DEFAULT_STEP_SECONDS = 90
MIN_TAIL_SECONDS = 4.0  # A final slice shorter than this can't be fingerprinted.
GAP_THRESHOLD = 2  # Consecutive empty slices before an "ID" row is logged.
VERIFY_OFFSET_SECONDS = 30  # Where the double-check listens, after a new track is heard.
VERIFY_MIN_STEP_SECONDS = 45  # Below this the regular slices already overlap enough.
RETRY_OFFSET_SECONDS = 30  # On a miss, listen this far back, then this far forward.
# The end-of-scan re-check listens around each doubtful track, between the spots
# the scan and its double-checks already used.
RECHECK_OFFSETS = (15, -15, 45, 75)
RECHECK_PACE_SECONDS = 18.0  # Shazam settles at roughly one lookup per 15-20 s.
RECHECK_WINDOW_SECONDS = 600  # Hearing a track this close to its entry confirms it.
MAX_DROPPED_LOOKUPS = 2  # Lookups in a row that fail every retry before we stop asking.
DROPPED_PAUSE_SECONDS = 60.0  # Breather after the first of those.

JITTER_RANGE = (1.2, 1.8)
MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 5.0
MAX_COOLDOWN_SECONDS = 20.0  # Extra spacing added after a 429, decays on success.
COOLDOWN_DECAY_SECONDS = 0.5
REQUEST_TIMEOUT_SECONDS = 25.0
FFMPEG_TIMEOUT_SECONDS = 90.0
FFPROBE_TIMEOUT_SECONDS = 60.0

UNIX_TOOL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")

RETRYABLE_ERRORS: tuple[type[BaseException], ...] = (
    RateLimited,
    BadResponseStatus,
    FailedDecodeJson,
    aiohttp.ClientError,
    asyncio.TimeoutError,
    TimeoutError,
    ConnectionError,
)

# Keeps ffmpeg from flashing a console window from a --windowed Windows build.
_SUBPROCESS_KWARGS: dict[str, Any] = (
    {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
)


class MediaError(Exception):
    """ffmpeg/ffprobe could not read the source file."""


class ShazamUnavailable(Exception):
    """Shazam keeps refusing or can't be reached; carrying on would only annoy it."""


class ScanCancelled(Exception):
    """The stop signal was raised while a scan was running."""


# --------------------------------------------------------------------------- #
# Environment
# --------------------------------------------------------------------------- #


def ensure_tool_path() -> None:
    """Prepend the usual ffmpeg install dirs to PATH.

    Apps launched from Finder/Spotlight get launchd's bare PATH, which has
    neither Homebrew prefix, so ``ffmpeg`` would raise FileNotFoundError.
    """
    dirs: list[str] = []
    if getattr(sys, "frozen", False):
        # Lets a build ship its own ffmpeg next to the executable.
        exe_dir = Path(sys.executable).resolve().parent
        dirs += [str(exe_dir), str(exe_dir / "bin")]
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs += [meipass, os.path.join(meipass, "bin")]

    if sys.platform == "win32":
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        dirs += [
            r"C:\ffmpeg\bin",
            os.path.join(program_files, "ffmpeg", "bin"),
            r"C:\ProgramData\chocolatey\bin",
        ]
        if local_app_data:
            dirs.append(os.path.join(local_app_data, "Microsoft", "WinGet", "Links"))
    else:
        dirs += UNIX_TOOL_DIRS

    merged: list[str] = []
    for entry in dirs + os.environ.get("PATH", "").split(os.pathsep):
        if entry and entry not in merged:
            merged.append(entry)
    os.environ["PATH"] = os.pathsep.join(merged)


def missing_tools() -> list[str]:
    # ffprobe is optional: probe_duration can read the same facts from ffmpeg.
    return [tool for tool in ("ffmpeg",) if shutil.which(tool) is None]


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise MediaError(f"{name} was not found on PATH. Install FFmpeg (brew install ffmpeg).")
    return path


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_duration(seconds: float | None) -> str:
    """Compact human duration for the telemetry bar: 1h 04m, 3m 12s, 9s."""
    if seconds is None:
        return "--"
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


@dataclass(frozen=True)
class TrackEntry:
    seconds: float
    artist: str
    title: str
    label: str = "N/A"
    album: str = ""
    isrc: str = ""
    apple_music_url: str = ""
    spotify_uri: str = ""
    shazam_url: str = ""
    unidentified: bool = False
    uid: int = 0  # Stable identity while hits/verified change.
    hits: int = 1  # Slices (including double-checks) that matched this track.
    verified: bool | None = None  # Double-check outcome; None when none ran.

    @property
    def confidence(self) -> str:
        """High: heard 2+ times. Low: the double-check heard something else."""
        if self.unidentified:
            return ""
        if self.hits >= 2:
            return "High"
        if self.verified is False:
            return "Low"
        return "Medium"

    @property
    def timestamp(self) -> str:
        return format_timestamp(self.seconds)

    @property
    def has_label(self) -> bool:
        return bool(self.label) and self.label != "N/A"

    @property
    def display_line(self) -> str:
        if self.unidentified:
            return f"[{self.timestamp}] | ID - Unidentified"
        line = f"[{self.timestamp}] | {self.artist} - {self.title}"
        return f"{line} ({self.label})" if self.has_label else line


@dataclass(frozen=True)
class ScanConfig:
    filepath: str
    step_seconds: int = DEFAULT_STEP_SECONDS
    slice_seconds: int = SLICE_SECONDS
    gap_threshold: int = GAP_THRESHOLD
    verify: bool = True
    retry_misses: bool = True
    recheck: bool = False  # After the scan, listen again around every doubtful track.

    def __post_init__(self) -> None:
        if not MIN_STEP_SECONDS <= self.step_seconds <= MAX_STEP_SECONDS:
            raise ValueError(
                f"step_seconds must be between {MIN_STEP_SECONDS} and {MAX_STEP_SECONDS}"
            )


@dataclass(frozen=True)
class ProgressEvent:
    done: int
    total: int
    position: float
    duration: float
    elapsed: float
    remaining: float | None
    status: str

    @property
    def fraction(self) -> float:
        return self.done / self.total if self.total else 0.0


@dataclass(frozen=True)
class TrackEvent:
    entry: TrackEntry
    index: int | None = None  # Where it goes in the list; None means at the end.


@dataclass(frozen=True)
class TrackUpdatedEvent:
    """Same ``uid`` as an earlier entry; replaces it (hit count / confidence changed)."""

    entry: TrackEntry


@dataclass(frozen=True)
class TrackRemovedEvent:
    """A one-off misfire sandwiched inside another track was dropped."""

    uid: int


@dataclass(frozen=True)
class StatusEvent:
    message: str


@dataclass(frozen=True)
class FinishedEvent:
    reason: str  # "completed" | "cancelled" | "error"
    message: str
    entries: tuple[TrackEntry, ...]
    elapsed: float


ScanEvent = (ProgressEvent | TrackEvent | TrackUpdatedEvent | TrackRemovedEvent
             | StatusEvent | FinishedEvent)


# --------------------------------------------------------------------------- #
# Shazam response parsing
# --------------------------------------------------------------------------- #


def _section_metadata(track: dict[str, Any], key: str) -> str:
    sections = track.get("sections") or []
    # The spec's source of truth is sections[0]; later sections are a fallback.
    for section in sections:
        for item in section.get("metadata") or []:
            if (item.get("title") or "").strip().lower() == key.lower():
                text = (item.get("text") or "").strip()
                if text:
                    return text
    return ""


def _walk_uris(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        uri = node.get("uri")
        if isinstance(uri, str) and uri:
            yield uri
        for value in node.values():
            yield from _walk_uris(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_uris(value)


_MIXED_TAG = re.compile(r"\s*[\[(]\s*mixed\s*[\])]", re.IGNORECASE)


def clean_title(title: str) -> str:
    """Drop the "[Mixed]" tags DJ-mix compilations add, often more than once."""
    return _SPACES.sub(" ", _MIXED_TAG.sub("", title)).strip() or title.strip()


def parse_track(response: dict[str, Any], seconds: float) -> TrackEntry | None:
    track = response.get("track")
    if not response.get("matches") or not isinstance(track, dict):
        return None
    title = clean_title(track.get("title") or "")
    artist = (track.get("subtitle") or "").strip()
    if not title:
        return None

    hub = track.get("hub") or {}
    apple_music_url = ""
    spotify_uri = ""
    for uri in _walk_uris(hub):
        if not apple_music_url and uri.startswith("http") and "music.apple.com" in uri:
            apple_music_url = uri
        elif not spotify_uri and uri.startswith("spotify:"):
            spotify_uri = uri

    return TrackEntry(
        seconds=seconds,
        artist=artist or "Unknown Artist",
        title=title,
        label=_section_metadata(track, "Label") or "N/A",
        album=_section_metadata(track, "Album"),
        isrc=(track.get("isrc") or "").strip(),
        apple_music_url=apple_music_url,
        spotify_uri=spotify_uri,
        shazam_url=(track.get("url") or "").strip(),
    )


# --------------------------------------------------------------------------- #
# Deduplication
# --------------------------------------------------------------------------- #

_BRACKETED = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
_DASH_SUFFIX = re.compile(r"\s+[-\u2013\u2014]\s+.*$")
_FEAT_INLINE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", re.IGNORECASE)
_ARTIST_SPLIT = re.compile(
    r"\s*(?:,|&|\+|/|;|\bx\b|\bvs\.?|\band\b|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b)\s*",
    re.IGNORECASE,
)
_NON_WORD = re.compile(r"[^\w\s]+")
_SPACES = re.compile(r"\s+")
# Words that name a release version rather than the song.
_VERSION_WORDS = frozenset(
    "radio edit extended original mix club version remaster remastered remix vip dub "
    "rework mixed instrumental intro outro short long".split()
)


def _clean(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = _NON_WORD.sub(" ", stripped.lower().replace("&", " and "))
    return _SPACES.sub(" ", lowered).strip()


def normalize_title(title: str) -> str:
    """"Song '98 (feat. X) [Extended Mix] - Remastered 2011" -> "song"."""
    base = _FEAT_INLINE.sub("", title)
    base = _BRACKETED.sub(" ", base)
    base = _DASH_SUFFIX.sub("", base)
    words = _clean(base).split()
    core = [w for w in words if not w.isdigit() and w not in _VERSION_WORDS]
    return " ".join(core or words) or _clean(title)


def artist_names(artist: str) -> frozenset[str]:
    return frozenset(name for part in _ARTIST_SPLIT.split(artist) if (name := _clean(part)))


@dataclass(frozen=True)
class TrackKey:
    raw: str
    title: str
    artists: frozenset[str]

    @classmethod
    def of(cls, artist: str, title: str) -> "TrackKey":
        return cls(
            raw=f"{artist.lower().strip()} - {title.lower().strip()}",
            title=normalize_title(title),
            artists=artist_names(artist),
        )

    def _artists_match(self, other: "TrackKey") -> bool:
        if self.artists & other.artists:
            return True
        mine = " ".join(sorted(self.artists))
        theirs = " ".join(sorted(other.artists))
        return SequenceMatcher(None, mine, theirs).ratio() >= 0.9

    def same_track(self, other: "TrackKey") -> bool:
        if self.raw == other.raw:
            return True
        no_artists = not self.artists or not other.artists
        artists = no_artists or self._artists_match(other)
        if self.title == other.title or SequenceMatcher(None, self.title, other.title).ratio() >= 0.88:
            return artists
        # "horny" vs "horny 98 extended": one title's words inside the other's.
        mine, theirs = set(self.title.split()), set(other.title.split())
        return (not no_artists and artists and bool(mine) and bool(theirs)
                and (mine <= theirs or theirs <= mine))


class TracklistBuilder:
    """Turns a stream of per-slice results into transition-only entries.

    Every method returns the events describing what changed, so the GUI can
    mirror the list without re-reading it.
    """

    def __init__(self, gap_threshold: int = GAP_THRESHOLD) -> None:
        self.gap_threshold = max(1, gap_threshold)
        self.entries: list[TrackEntry] = []
        self.dropped: list[TrackEntry] = []  # One-off misfires; the re-check may restore them.
        self._heard_once: list[TrackEntry] = []  # Heard by the re-check, not on the list.
        self._next_uid = 1
        self._miss_run = 0
        self._miss_run_start = 0.0
        self._gap_logged = False

    @property
    def identified_count(self) -> int:
        return sum(1 for entry in self.entries if not entry.unidentified)

    def _uid(self) -> int:
        uid, self._next_uid = self._next_uid, self._next_uid + 1
        return uid

    def _identified_indexes(self) -> list[int]:
        return [i for i, entry in enumerate(self.entries) if not entry.unidentified]

    def _bump(self, index: int, **changes: Any) -> TrackUpdatedEvent:
        entry = self.entries[index]
        self.entries[index] = replace(entry, hits=entry.hits + 1, **changes)
        return TrackUpdatedEvent(self.entries[index])

    def add_match(self, entry: TrackEntry) -> list[ScanEvent]:
        self._miss_run = 0
        self._gap_logged = False
        key = TrackKey.of(entry.artist, entry.title)
        identified = self._identified_indexes()

        if identified:
            last = identified[-1]
            if TrackKey.of(self.entries[last].artist, self.entries[last].title).same_track(key):
                return [self._bump(last)]

            # A, B, A where B was heard once and nothing sits between them:
            # B was a misfire inside A, so drop it and count it toward A.
            if (len(identified) >= 2 and last == len(self.entries) - 1
                    and identified[-2] == last - 1 and self.entries[last].hits == 1):
                before = self.entries[last - 1]
                if TrackKey.of(before.artist, before.title).same_track(key):
                    misfire = self.entries.pop(last)
                    self.dropped.append(misfire)
                    return [TrackRemovedEvent(misfire.uid), self._bump(last - 1)]

        new = replace(entry, uid=self._uid(), hits=1, verified=None)
        self.entries.append(new)
        return [TrackEvent(new)]

    def add_miss(self, seconds: float) -> list[ScanEvent]:
        if self._miss_run == 0:
            self._miss_run_start = seconds
        self._miss_run += 1
        if self._miss_run < self.gap_threshold or self._gap_logged:
            return []
        self._gap_logged = True
        gap = TrackEntry(seconds=self._miss_run_start, artist="ID", title="Unidentified",
                         unidentified=True, uid=self._uid())
        self.entries.append(gap)
        return [TrackEvent(gap)]

    def repeats_last(self, entry: TrackEntry) -> bool:
        """Is ``entry`` the most recently identified track?"""
        last = next((e for e in reversed(self.entries) if not e.unidentified), None)
        return last is not None and TrackKey.of(last.artist, last.title).same_track(
            TrackKey.of(entry.artist, entry.title))

    def verify(self, uid: int, heard: TrackEntry) -> list[ScanEvent]:
        """Record what the double-check heard for the entry ``uid``."""
        index = next((i for i, e in enumerate(self.entries) if e.uid == uid), None)
        if index is None:
            return []
        entry = self.entries[index]
        if TrackKey.of(entry.artist, entry.title).same_track(TrackKey.of(heard.artist, heard.title)):
            return [self._bump(index, verified=True)]
        if entry.hits >= 2:
            return []
        self.entries[index] = replace(entry, verified=False)
        return [TrackUpdatedEvent(self.entries[index])]

    def doubtful(self) -> list[TrackEntry]:
        """Everything heard only once, including misfires that were dropped."""
        once = [e for e in self.entries if not e.unidentified and e.hits < 2]
        return sorted(once + self.dropped, key=lambda e: e.seconds)

    def _insert(self, entry: TrackEntry) -> TrackEvent:
        index = next((i for i, e in enumerate(self.entries) if e.seconds > entry.seconds),
                     len(self.entries))
        self.entries.insert(index, entry)
        return TrackEvent(entry, index)

    def recheck(self, heard: TrackEntry) -> list[ScanEvent]:
        """Use one re-check match: confirm an entry, restore a dropped one, or add a
        track the scan missed once it has been heard in two places."""
        key = TrackKey.of(heard.artist, heard.title)

        def matches(entry: TrackEntry) -> bool:
            return (not entry.unidentified
                    and TrackKey.of(entry.artist, entry.title).same_track(key))

        def near(entry: TrackEntry) -> bool:
            return abs(entry.seconds - heard.seconds) <= RECHECK_WINDOW_SECONDS

        known = [i for i, e in enumerate(self.entries) if matches(e)]
        close = [i for i in known if near(self.entries[i])]
        if close:
            index = min(close, key=lambda i: abs(self.entries[i].seconds - heard.seconds))
            return [self._bump(index, verified=True)]
        if known:
            return []
        for pool in (self.dropped, self._heard_once):
            for entry in pool:
                if matches(entry) and near(entry):
                    pool.remove(entry)
                    first = min(entry, heard, key=lambda e: e.seconds)
                    return [self._insert(replace(first, uid=entry.uid or self._uid(),
                                                 hits=2, verified=True))]
        self._heard_once.append(heard)
        return []


# --------------------------------------------------------------------------- #
# ffmpeg / ffprobe pipes
# --------------------------------------------------------------------------- #


async def _reap(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await asyncio.shield(proc.wait())


async def _run_pipe(cmd: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **_SUBPROCESS_KWARGS,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    finally:
        # Covers cancellation and timeouts: no ffmpeg outlives its slice.
        await _reap(proc)
    return proc.returncode or 0, stdout, stderr


async def _probe_with_ffmpeg(filepath: str) -> float:
    """Duration from ffmpeg's own banner, for installs that ship without ffprobe."""
    try:
        # Exits non-zero because there is no output file; the banner is what we want.
        _, _, stderr = await _run_pipe([_tool("ffmpeg"), "-nostdin", "-hide_banner", "-i", filepath],
                                       FFPROBE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise MediaError("ffmpeg timed out reading the file.") from exc
    text = stderr.decode(errors="replace")
    if "Input #0" not in text:
        lines = text.strip().splitlines()
        raise MediaError(f"ffmpeg could not read the file: {lines[-1] if lines else 'unknown error'}")
    if not re.search(r"^\s*Stream #.*: Audio:", text, re.MULTILINE):
        raise MediaError("The file has no audio stream.")
    found = re.search(r"^\s*Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", text, re.MULTILINE)
    if not found:
        raise MediaError("Could not determine the media duration.")
    hours, minutes, seconds = found.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


async def probe_duration(filepath: str) -> float:
    if shutil.which("ffprobe") is None:
        return await _probe_with_ffmpeg(filepath)
    cmd = [
        _tool("ffprobe"), "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,duration",
        "-of", "json", filepath,
    ]
    try:
        code, stdout, stderr = await _run_pipe(cmd, FFPROBE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise MediaError("ffprobe timed out reading the file.") from exc
    if code != 0:
        detail = stderr.decode(errors="replace").strip().splitlines()
        raise MediaError(f"ffprobe could not read the file: {detail[-1] if detail else code}")

    info = json.loads(stdout or b"{}")
    audio_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise MediaError("The file has no audio stream.")

    candidates = [info.get("format", {}).get("duration")]
    candidates += [s.get("duration") for s in audio_streams]
    for value in candidates:
        try:
            duration = float(value)
        except (TypeError, ValueError):
            continue
        if duration > 0:
            return duration
    raise MediaError("Could not determine the media duration.")


def _patch_wav_sizes(buf: bytearray) -> bytearray:
    """ffmpeg can't seek back on a pipe, so the RIFF/data sizes it writes are
    placeholders. Rewrite them from the real buffer length."""
    if len(buf) < 12 or buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
        return buf
    struct.pack_into("<I", buf, 4, len(buf) - 8)
    offset = 12
    while offset + 8 <= len(buf):
        chunk_id = bytes(buf[offset:offset + 4])
        if chunk_id == b"data":
            struct.pack_into("<I", buf, offset + 4, len(buf) - offset - 8)
            break
        (size,) = struct.unpack_from("<I", buf, offset + 4)
        offset += 8 + size + (size & 1)
    return buf


async def extract_slice(filepath: str, start: float, length: int = SLICE_SECONDS) -> bytes:
    """Decode ``length`` seconds at ``start`` to 16 kHz mono PCM WAV, in memory."""
    cmd = [
        _tool("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-t", str(length), "-i", filepath,
        "-vn", "-sn", "-dn",
        "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
        "-f", "wav", "pipe:1",
    ]
    try:
        code, stdout, stderr = await _run_pipe(cmd, FFMPEG_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise MediaError(f"ffmpeg timed out at {format_timestamp(start)}") from exc
    # 44-byte header + under a second of 16 kHz 16-bit audio isn't worth sending.
    if code != 0 or len(stdout) < 44 + 32000:
        detail = stderr.decode(errors="replace").strip().splitlines()
        raise MediaError(
            f"ffmpeg returned no audio at {format_timestamp(start)}"
            + (f": {detail[-1]}" if detail else "")
        )
    return bytes(_patch_wav_sizes(bytearray(stdout)))


def slice_offsets(duration: float, step: int, slice_len: int = SLICE_SECONDS) -> list[float]:
    if duration <= slice_len:
        return [0.0]
    offsets: list[float] = []
    t = 0.0
    while t < duration:
        if duration - t >= min(MIN_TAIL_SECONDS, slice_len):
            offsets.append(t)
        t += step
    return offsets


# --------------------------------------------------------------------------- #
# Scanner
# --------------------------------------------------------------------------- #


class TracklistScanner:
    def __init__(
        self,
        config: ScanConfig,
        emit: Callable[[ScanEvent], None],
        stop_event: threading.Event | None = None,
    ) -> None:
        self.config = config
        self.emit = emit
        self.stop_event = stop_event or threading.Event()
        self.builder = TracklistBuilder(config.gap_threshold)
        self.started = time.monotonic()
        self.failed_slices = 0
        self.cooldown = 0.0
        self.recheck_stopped = False
        self._dropped_run = 0  # Lookups given up on since the last one that worked.
        self._listened: list[float] = []

    @property
    def entries(self) -> tuple[TrackEntry, ...]:
        return tuple(self.builder.entries)

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def _check_cancel(self) -> None:
        if self.stop_event.is_set():
            raise ScanCancelled()

    def _progress(self, done: int, total: int, position: float, duration: float, status: str) -> None:
        elapsed = self.elapsed
        remaining = (elapsed / done) * (total - done) if done else None
        self.emit(ProgressEvent(done, total, position, duration, elapsed, remaining, status))

    async def _extract_or_none(self, start: float) -> bytes | None:
        try:
            return await extract_slice(self.config.filepath, start, self.config.slice_seconds)
        except MediaError as exc:
            log.warning("%s", exc)
            self.emit(StatusEvent(str(exc)))
            return None

    async def _recognize(self, shazam: Shazam, audio: bytes, position: float) -> dict[str, Any] | None:
        """Shazam's answer, or None when the slice failed for good (not a miss)."""
        stamp = format_timestamp(position)
        self._listened.append(position)
        for attempt in range(MAX_RETRIES + 1):
            self._check_cancel()
            try:
                response = await asyncio.wait_for(shazam.recognize(audio), REQUEST_TIMEOUT_SECONDS)
                self.cooldown = max(0.0, self.cooldown - COOLDOWN_DECAY_SECONDS)
                self._dropped_run = 0
                return response
            except SignatureError as exc:
                log.warning("Fingerprint failed at %s: %s", stamp, exc)
                self.emit(StatusEvent(f"Could not fingerprint {stamp}; skipping"))
                return None
            except RETRYABLE_ERRORS as exc:
                if _access_refused(exc):
                    raise ShazamUnavailable(
                        "Shazam refused access, so the scan stopped. Wait a few hours "
                        "before trying again.") from exc
                kind = "Network error"
                if isinstance(exc, RateLimited):
                    kind = "Rate limited"
                    self.cooldown = min(MAX_COOLDOWN_SECONDS, max(2.0, self.cooldown * 2))
                if attempt == MAX_RETRIES:
                    log.warning("Giving up on %s after %d retries: %r", stamp, MAX_RETRIES, exc)
                    self.emit(StatusEvent(f"{kind} at {stamp}; skipped, pausing for a minute"))
                    self._dropped_run += 1
                    if self._dropped_run >= MAX_DROPPED_LOOKUPS:
                        raise ShazamUnavailable(
                            f"{kind} on {self._dropped_run} lookups in a row, so the scan stopped "
                            "instead of asking again. Wait a while before retrying.") from exc
                    await asyncio.sleep(DROPPED_PAUSE_SECONDS)
                    return None
                delay = BACKOFF_BASE_SECONDS * (2 ** attempt) + random.uniform(0.0, 1.0)
                log.info("%s at %s (%r); retry %d in %.1fs", kind, stamp, exc, attempt + 1, delay)
                self.emit(StatusEvent(
                    f"{kind} at {stamp}; retry {attempt + 1}/{MAX_RETRIES} in {delay:.0f}s"
                ))
                await asyncio.sleep(delay)
        return None

    def _can_verify(self, position: float, duration: float) -> bool:
        return (self.config.verify
                and self.config.step_seconds >= VERIFY_MIN_STEP_SECONDS
                and position + VERIFY_OFFSET_SECONDS + MIN_TAIL_SECONDS < duration)

    def _can_retry(self, position: float, duration: float) -> bool:
        return (self.config.retry_misses
                and self.config.step_seconds >= VERIFY_MIN_STEP_SECONDS
                and (position >= RETRY_OFFSET_SECONDS
                     or position + RETRY_OFFSET_SECONDS + MIN_TAIL_SECONDS < duration))

    async def _listen(self, shazam: Shazam, at: float, pace: float = 0.0) -> TrackEntry | None:
        """One extra lookup at ``at``, rate-limit pause (at least ``pace``) included."""
        audio, _ = await asyncio.gather(
            self._extract_or_none(at),
            asyncio.sleep(max(pace, random.uniform(*JITTER_RANGE) + self.cooldown)),
        )
        self._check_cancel()
        response = await self._recognize(shazam, audio, at) if audio else None
        return parse_track(response, at) if response else None

    async def _retry_miss(self, shazam: Shazam, position: float, duration: float,
                          report: Callable[[str], None]) -> TrackEntry | None:
        """30 s back, then 30 s forward. The first new song heard wins."""
        back = position - RETRY_OFFSET_SECONDS
        if back >= 0:
            report(f"No match; trying {format_timestamp(back)}")
            heard = await self._listen(shazam, back)
            # Hearing the outgoing track again says nothing about this spot.
            if heard is not None and not self.builder.repeats_last(heard):
                return heard
        forward = position + RETRY_OFFSET_SECONDS
        if forward + MIN_TAIL_SECONDS < duration:
            report(f"No match; trying {format_timestamp(forward)}")
            return await self._listen(shazam, forward)
        return None

    async def _verify(self, shazam: Shazam, entry: TrackEntry, at: float) -> None:
        """Listen again a little later; agreement promotes the track to High confidence."""
        heard = await self._listen(shazam, at)
        # Silence or a blend proves nothing either way; only a match is evidence.
        if heard is not None:
            for event in self.builder.verify(entry.uid, heard):
                self.emit(event)

    async def _recheck(self, shazam: Shazam, duration: float) -> None:
        """Listen around every track heard only once until it is heard again."""
        targets = self.builder.doubtful()
        queue_ = [(target, offset) for offset in RECHECK_OFFSETS for target in targets]
        started = time.monotonic()

        def settled(uid: int) -> bool:
            return any(e.uid == uid and e.hits >= 2 for e in self.builder.entries)

        for i, (target, offset) in enumerate(queue_):
            self._check_cancel()
            at = target.seconds + offset
            if (settled(target.uid) or at < 0 or at + MIN_TAIL_SECONDS > duration
                    or any(abs(at - spot) < self.config.slice_seconds for spot in self._listened)):
                continue
            left = sum(1 for t, _ in queue_[i:] if not settled(t.uid))
            sure = sum(1 for t in targets if settled(t.uid))
            self.emit(ProgressEvent(
                i, len(queue_), at, duration, time.monotonic() - started,
                left * (RECHECK_PACE_SECONDS + 2),
                f"Re-checking {len(targets)} doubtful track{'s' if len(targets) != 1 else ''} at {format_timestamp(at)} "
                f"({sure} confirmed)"))
            heard = await self._listen(shazam, at, RECHECK_PACE_SECONDS)
            if heard is None:
                continue
            events = self.builder.recheck(heard)
            if not settled(target.uid) and offset == RECHECK_OFFSETS[0]:
                # Another song just after the track supposedly began counts against it.
                events = events + self.builder.verify(target.uid, heard)
            for event in events:
                self.emit(event)

    async def run(self) -> tuple[TrackEntry, ...]:
        self.started = time.monotonic()
        self._check_cancel()
        name = Path(self.config.filepath).name
        self.emit(StatusEvent(f"Probing {name}..."))
        duration = await probe_duration(self.config.filepath)
        offsets = slice_offsets(duration, self.config.step_seconds, self.config.slice_seconds)
        total = len(offsets)
        self._progress(0, total, 0.0, duration, f"{format_duration(duration)} mix, {total} slices")

        # One attempt per call: retries and backoff are ours, not aiohttp_retry's
        # (its default is 20 attempts, which would stall a scan for minutes).
        http_client = HTTPClient(retry_options=ExponentialRetry(attempts=1))
        shazam = Shazam(http_client=http_client)
        try:
            audio = await self._extract_or_none(offsets[0])
            for index, position in enumerate(offsets):
                self._check_cancel()
                stamp = format_timestamp(position)
                self._progress(index, total, position, duration, f"Recognizing {stamp}")

                response = await self._recognize(shazam, audio, position) if audio else None
                if response is None:
                    self.failed_slices += 1
                else:
                    def report(status: str, i: int = index, at: float = position) -> None:
                        self._progress(i, total, at, duration, status)

                    match = parse_track(response, position)
                    if match is None and self._can_retry(position, duration):
                        match = await self._retry_miss(shazam, position, duration, report)
                    events = self.builder.add_match(match) if match else self.builder.add_miss(position)
                    for event in events:
                        self.emit(event)
                    new = next((e.entry for e in events
                                if isinstance(e, TrackEvent) and not e.entry.unidentified), None)
                    if new is not None and self._can_verify(new.seconds, duration):
                        # Found 30 s back? The slice itself just missed, so check ahead of it.
                        check_at = max(new.seconds, position) + VERIFY_OFFSET_SECONDS
                        report(f"Double-checking {format_timestamp(check_at)}")
                        await self._verify(shazam, new, check_at)

                status = f"Scanned {stamp}"
                if index + 1 < total:
                    # Decode the next slice while we wait out the rate-limit delay.
                    audio, _ = await asyncio.gather(
                        self._extract_or_none(offsets[index + 1]),
                        asyncio.sleep(random.uniform(*JITTER_RANGE) + self.cooldown),
                    )
                self._progress(index + 1, total, position, duration, status)
            if self.config.recheck:
                try:
                    await self._recheck(shazam, duration)
                except ShazamUnavailable as exc:
                    # The scan itself is done; keep it and just skip the rest of the re-check.
                    log.warning("Re-check stopped: %s", exc)
                    self.recheck_stopped = True
        finally:
            # Shazam only closes clients it built itself; this one is ours.
            await http_client.close()
        return self.entries


def _access_refused(exc: BaseException) -> bool:
    """A real 401/403. RateLimited is always a 429, and its text holds random hex IDs."""
    return (isinstance(exc, BadResponseStatus) and not isinstance(exc, RateLimited)
            and bool(re.search(r"(answered |status=)40[13]\b", str(exc))))


class ScanWorker(threading.Thread):
    """Hosts a TracklistScanner on a private asyncio loop.

    Every event lands on ``events``; the GUI drains that queue on its own
    thread, so no widget is ever touched from here.
    """

    def __init__(self, config: ScanConfig, events: "queue.Queue[ScanEvent]") -> None:
        super().__init__(name="SetShazamerScan", daemon=True)
        self.events = events
        self.stop_event = threading.Event()
        self.scanner = TracklistScanner(config, events.put, self.stop_event)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[tuple[TrackEntry, ...]] | None = None
        self._lock = threading.Lock()

    def stop(self) -> None:
        self.stop_event.set()
        with self._lock:
            loop, task = self._loop, self._task
            if loop is not None and task is not None and not loop.is_closed():
                loop.call_soon_threadsafe(task.cancel)

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        reason, message = "completed", ""
        try:
            with self._lock:
                self._loop = loop
                self._task = loop.create_task(self.scanner.run())
            if self.stop_event.is_set():
                self._task.cancel()
            loop.run_until_complete(self._task)
            found = self.scanner.builder.identified_count
            message = f"Scan complete: {found} unique track{'s' if found != 1 else ''}"
            if self.scanner.failed_slices:
                message += f" ({self.scanner.failed_slices} slices failed)"
            if self.scanner.recheck_stopped:
                message += "; Shazam got too busy to finish the re-check"
        except (asyncio.CancelledError, ScanCancelled):
            reason, message = "cancelled", "Scan stopped"
        except (MediaError, ShazamUnavailable) as exc:
            reason, message = "error", str(exc)
        except Exception as exc:  # Surface anything else instead of dying silently.
            log.exception("Scan crashed")
            reason, message = "error", f"Unexpected error: {exc}"
        finally:
            with self._lock:
                self._task = None
                _close_loop(loop)
            self.events.put(FinishedEvent(reason, message, self.scanner.entries, self.scanner.elapsed))


def _close_loop(loop: asyncio.AbstractEventLoop) -> None:
    try:
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
    finally:
        asyncio.set_event_loop(None)
        loop.close()


# --------------------------------------------------------------------------- #
# Headless CLI
# --------------------------------------------------------------------------- #


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Extract a timestamped tracklist from a mix.")
    parser.add_argument("file", help="audio/video file, or a YouTube / SoundCloud link")
    parser.add_argument("--step", type=int, default=DEFAULT_STEP_SECONDS,
                        help=f"seconds between slices ({MIN_STEP_SECONDS}-{MAX_STEP_SECONDS})")
    parser.add_argument("--show-id", action="store_true", help="print unidentified gaps")
    parser.add_argument("--no-retry", action="store_true",
                        help="on a miss, don't try 30 s back and 30 s forward")
    parser.add_argument("--no-verify", action="store_true",
                        help="skip the double-check of each new track (faster, less reliable)")
    parser.add_argument("--no-recheck", action="store_true",
                        help="skip the re-check of doubtful tracks after the scan")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    ensure_tool_path()
    if missing := missing_tools():
        print(f"Missing {', '.join(missing)}. Install FFmpeg: brew install ffmpeg", file=sys.stderr)
        return 2

    source = args.file
    if source.startswith(("http://", "https://")):
        from downloader import DownloadCancelled, DownloadError, download_audio

        try:
            source = str(download_audio(
                source, on_progress=lambda p: print(f"  .. {p.message}", file=sys.stderr, flush=True)))
        except (DownloadError, DownloadCancelled) as exc:
            print(f"Download failed: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
        print(f"  .. saved to {source}", file=sys.stderr)

    events: queue.Queue[ScanEvent] = queue.Queue()
    worker = ScanWorker(ScanConfig(source, step_seconds=args.step, verify=not args.no_verify,
                                   retry_misses=not args.no_retry,
                                   recheck=not args.no_recheck), events)
    worker.start()
    try:
        while True:
            event = events.get()
            if isinstance(event, TrackEvent) and not event.entry.unidentified:
                print(f"  .. found {event.entry.display_line}", file=sys.stderr, flush=True)
            elif isinstance(event, StatusEvent):
                print(f"  .. {event.message}", file=sys.stderr, flush=True)
            elif isinstance(event, ProgressEvent):
                print(f"  {event.fraction:6.1%}  {event.status}  (eta {format_duration(event.remaining)})",
                      file=sys.stderr, flush=True)
            elif isinstance(event, FinishedEvent):
                for entry in event.entries:
                    if args.show_id or not entry.unidentified:
                        tag = f"  [{entry.confidence}]" if entry.confidence else ""
                        print(entry.display_line + tag, flush=True)
                print(event.message, file=sys.stderr)
                return 0 if event.reason != "error" else 1
    except KeyboardInterrupt:
        worker.stop()
        worker.join()
        return 130


if __name__ == "__main__":
    sys.exit(_cli())
