"""vhs-tool upload — build an Internet Archive / YouTube upload folder from a final encode.

Port of tools/8_upload.sh (Step 3 of the publish pipeline).

  IA:       upload/<Tape>_IA/
            ├── Capture_Data/   RF data (video downsampled to 20 MSPS 8-bit,
            │                   hifi, linear, headswitch, info.txt)
            ├── Video/          final MKV + .preview.mp4 (archive.org player)
            ├── Pipeline/       vapoursynth_vhs.vpy (the filter chain)
            ├── [teletext/]     manually added for now (picked up if present)
            ├── Notes.txt       auto-filled from MKV metadata + prompts
            ├── _rules.conf     CAT.ALL
            └── archive.sha256  checksums of all payload files

  YouTube:  upload/<Tape>_YT/
            ├── <Tape>_youtube.mkv   2880x2160 upscale encode
            └── description.txt      metadata + chapters extracted from MKV
                                     (YouTube ignores MKV metadata/chapters)

Everything derivable from the folder structure / MKV metadata is pre-filled;
interactive prompts cover the rest. Re-runs are safe: existing heavy outputs
(RF downsample, preview) are skipped, an existing YouTube encode asks before
overwriting, text files are regenerated.

The actual archive.org upload (ia CLI) is a separate script — out of scope.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ..common import (
    RF_EXTENSIONS,
    ToolError,
    ask,
    check_deps,
    confirm,
    expand_wildcards,
    find_capture,
    format_tag,
    human_size,
    run,
    seconds_to_hms,
    split_capture_name,
    video_duration,
)
from ..config import get_config
from ..encoding import FFMPEG_PROFILES, FfmpegProfile, ffmpeg_encode
from ..templates import render
from . import rf_resample

_CFG = get_config()

# Files excluded from archive.sha256 (metadata, not payload)
CHECKSUM_EXCLUDE = {"archive.sha256", "Notes.txt", "_rules.conf"}

# Placeholder for cross-platform links (IA/YouTube): the auto-derived URL is
# usually wrong, so prompt with a placeholder the user fills in by hand instead.
LINK_PLACEHOLDER = "[insert link]"

# vhs-tool capture: "-2026-06-05_17_17_14", MISRC GUI: "_2026.12.29_01.03.43"
_CAPTURE_DATE_RE = re.compile(r"[-_](\d{4})[-.](\d{2})[-.](\d{2})_\d{2}[_.]\d{2}[_.]\d{2}")
_ATTACHMENT_RE = re.compile(r"^Attachment ID (\d+):.*file name '([^']+)'")


def hr() -> None:
    print("=" * 60)


# =============================================================================
# Pure helpers (testable)
# =============================================================================


def normalize_platform(platform: str) -> str:
    p = platform.lower()
    if p in ("ia", "archive", "archive.org"):
        return "ia"
    if p in ("yt", "youtube"):
        return "youtube"
    raise ToolError(f"Unknown platform '{platform}' (expected: ia, youtube)")


def parse_capture_date(base: str) -> tuple[str, str]:
    """Capture date from the filename timestamp → (ISO, German) date strings."""
    match = _CAPTURE_DATE_RE.search(base)
    if not match:
        return "unknown", "unbekannt"
    year, month, day = match.groups()
    return f"{year}-{month}-{day}", f"{day}.{month}.{year}"


def detect_tv_system(base: str) -> str:
    return "NTSC" if "NTSC" in base.upper() else "PAL"


def detect_tape_format(base: str) -> str:
    upper = base.upper()
    return "S-VHS" if "SVHS" in upper or "S-VHS" in upper else "VHS"


def ia_identifier(base: str) -> str:
    """Default archive.org identifier derived from the base name."""
    return re.sub("-+", "-", base.lower().replace("_", "-"))


def build_youtube_description(
    *,
    base: str,
    recording_date: str,
    capture_date_de: str,
    ia_url: str,
    teletext: bool,
    extra_text: str,
    chapters: list[tuple[float, str]],
) -> str:
    return render(
        "youtube_description.txt.j2",
        base=base,
        recording_date=recording_date,
        capture_date_de=capture_date_de,
        ia_url=ia_url,
        teletext=teletext,
        extra_text=extra_text,
        chapters=chapters,
        links=_CFG.links.youtube,
    )


def build_notes(
    *,
    tape_notes: str,
    tag_title: str,
    tape_format: str,
    tape_speed: str,
    tv_system: str,
    colour: str,
    has_hifi_rf: bool,
    has_hifi: bool,
    has_linear: bool,
    teletext: bool,
    runtime: str,
    recording_date: str,
    capture_date_iso: str,
    vhs_decode_version: str,
    extra_params: str,
) -> str:
    return render(
        "notes.txt.j2",
        tape_notes=tape_notes,
        tag_title=tag_title,
        tape_format=tape_format,
        tape_speed=tape_speed,
        tv_system=tv_system,
        colour=colour,
        has_hifi_rf=has_hifi_rf,
        has_hifi=has_hifi,
        has_linear=has_linear,
        teletext=teletext,
        runtime=runtime,
        recording_date=recording_date,
        capture_date_iso=capture_date_iso,
        vhs_decode_version=vhs_decode_version,
        extra_params=extra_params,
        hw=_CFG.hardware,
    )


# =============================================================================
# MKV / filesystem probing
# =============================================================================


def mkv_audio_tracks(mkv: Path) -> list[tuple[int, str]]:
    """(channels, track name) for each audio stream in the MKV."""
    result = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=channels:stream_tags=title",
            "-print_format",
            "json",
            mkv,
        ],  # fmt: skip
        capture=True,
    )
    data = json.loads(result.stdout or "{}")
    return [
        (int(stream.get("channels", 0)), (stream.get("tags") or {}).get("title", ""))
        for stream in data.get("streams", [])
    ]


def mkv_chapters(mkv: Path) -> list[tuple[float, str]]:
    """(start seconds, title) for each titled chapter in the MKV."""
    result = run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_chapters", mkv],
        capture=True,
    )
    data = json.loads(result.stdout or "{}")
    return [
        (float(chapter.get("start_time", 0.0)), title)
        for chapter in data.get("chapters", [])
        if (title := (chapter.get("tags") or {}).get("title")) is not None
    ]


def mkv_attachments(mkv: Path) -> list[tuple[int, str]]:
    """(attachment ID, file name) for each attachment listed by mkvmerge -i."""
    result = run(["mkvmerge", "-i", mkv], capture=True, check=False)
    return [
        (int(match.group(1)), match.group(2))
        for line in result.stdout.splitlines()
        if (match := _ATTACHMENT_RE.match(line))
    ]


def walk_capture_dirs(capture_dirs: list[str]) -> Iterator[tuple[Path, list[str]]]:
    """(directory, file names) for everything in the capture dirs (depth 3, symlinks ok)."""
    for directory in capture_dirs:
        root = Path(directory)
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
            if len(Path(dirpath).relative_to(root).parts) > 2:
                dirnames.clear()
                continue
            yield Path(dirpath), filenames


def find_rf(capture_dirs: list[str], base: str, suffix: str) -> Path | None:
    """Find the file '<base><suffix>' in the capture dirs."""
    target = f"{base}{suffix}"
    for directory, filenames in walk_capture_dirs(capture_dirs):
        if target in filenames:
            return directory / target
    return None


def find_rf_channel(capture_dirs: list[str], base: str, channel: str) -> Path | None:
    """Find the FLAC capture of one channel ("video", "hifi", ...) in the capture dirs."""
    for directory, _filenames in walk_capture_dirs(capture_dirs):
        if file := find_capture(directory, base, channel):
            return file
    return None


def find_uncompressed_rf(capture_dirs: list[str], base: str) -> list[Path]:
    """RF capture files for this tape that are NOT FLAC-compressed.

    The IA upload accepts only compressed (FLAC) RF. Any file named like an RF
    channel for this tape (<base>-video/-hifi/-linear/-headswitch or the MISRC GUI
    equivalent) but carrying a raw/other extension (.u8, .wav, .ldf, ...) is
    collected so the run can abort early with a clear message instead of silently
    shipping/omitting it.
    """
    raw_extensions = tuple(ext for ext in RF_EXTENSIONS if ext != ".flac")
    found: list[Path] = []
    for directory, filenames in walk_capture_dirs(capture_dirs):
        for name in filenames:
            name_base, channel = split_capture_name(name)
            if channel and name_base == base and name.endswith(raw_extensions):
                found.append(directory / name)
    return found


def detect_vhs_decode_version(decoded_dir: Path, base: str) -> str:
    """Detect the vhs-decode version from decode artifacts (.tbc.json, logs)."""
    version = ""
    json_file = decoded_dir / f"{base}-video.tbc.json"
    if json_file.is_file():
        size = json_file.stat().st_size
        with open(json_file, "rb") as f:
            chunk = f.read(65536)
            if size > 65536:
                f.seek(max(65536, size - 65536))
                chunk += f.read(65536)
        text = chunk.decode("utf-8", errors="replace")
        for key in ("vhsDecodeVersion", "buildString", "version", "gitBranch"):
            match = re.search(rf'"{key}"\s*:\s*"([^"]+)"', text)
            if match:
                version = match.group(1)
                break
    if not version:
        for log in sorted(decoded_dir.glob(f"{base}*.log")):
            text = log.read_text(encoding="utf-8", errors="replace")
            match = re.search(r'vhs-decode[ _-]*v?\d+\.\d+[^ ",)]*', text, re.IGNORECASE)
            if match:
                inner = re.search(r'v?\d+\.\d+[^ ",)]*', match.group(0))
                version = inner.group(0) if inner else ""
                if version:
                    break
    if version and version[0].isdigit():
        version = f"v{version}"
    return version


def copy_into(src: Path, dstdir: Path) -> None:
    """Copy with progress (rsync if available), skip if destination already exists."""
    dst = dstdir / src.name
    if dst.is_file():
        print(f"  exists, skipping: {dst}")
        return
    print(f"  copying: {src.name} ({human_size(src)})")
    if shutil.which("rsync"):
        # --no-o/--no-g: don't preserve owner/group (chgrp fails as non-root and
        # aborts the copy; the archive folder doesn't need source ownership).
        # rsync writes to a temp name and renames, so the copy is atomic.
        run(["rsync", "-a", "--no-o", "--no-g", "--info=progress2", src, dst])
    else:
        # Copy to a temp name and rename, so an interrupted copy never leaves a
        # half-written file on the final name (which a re-run would then skip).
        tmp = dst.with_name(dst.name + ".part")
        try:
            shutil.copy(src, tmp)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        tmp.replace(dst)


def encode_atomic(
    src: Path, dst: Path, profile: FfmpegProfile, *, loglevel: str | None = None
) -> None:
    """ffmpeg_encode() to a temp name, renamed onto dst only on success.

    A failed or aborted encode never destroys an existing good file at dst.
    The temp name keeps dst's extension so ffmpeg picks the right muxer.
    """
    tmp = dst.with_name(dst.stem + ".part" + dst.suffix)
    tmp.unlink(missing_ok=True)  # stale partial from a previous crash
    try:
        ffmpeg_encode(src, tmp, profile, loglevel=loglevel)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(dst)


def walk_files(root: Path) -> list[tuple[str, int]]:
    """All files below root as sorted (relative path, size) tuples."""
    return sorted(
        (str(path.relative_to(root)), path.stat().st_size)
        for path in root.rglob("*")
        if path.is_file()
    )


def write_checksums(item_dir: Path) -> int:
    """Write archive.sha256 (sha256sum format) for all payload files. Returns file count."""
    entries = []
    for rel, _size in walk_files(item_dir):
        if Path(rel).name in CHECKSUM_EXCLUDE:
            continue
        with open(item_dir / rel, "rb") as f:
            digest = hashlib.file_digest(f, "sha256")
        entries.append(f"{digest.hexdigest()}  {rel}")
    (item_dir / "archive.sha256").write_text("\n".join(entries) + "\n", encoding="utf-8")
    return len(entries)


# =============================================================================
# Tape info — everything extractable without prompting
# =============================================================================


@dataclass
class TapeInfo:
    base: str
    mkv: Path
    runtime: str
    tag_title: str
    tag_source: str
    tag_date: str
    tag_comment: str
    capture_date_iso: str
    capture_date_de: str
    tv_system: str
    tape_format: str
    has_hifi_track: bool
    has_linear_track: bool
    audio_summary: str
    chapters: list[tuple[float, str]]
    rf_video: Path | None
    rf_video_20: Path | None
    rf_hifi: Path | None
    rf_linear: Path | None
    rf_headswitch: Path | None
    info_txt: Path | None
    vhs_decode_version: str
    ia_identifier: str


def gather_info(mkv: Path, base: str, capture_dirs: list[str], decoded_dir: Path) -> TapeInfo:
    has_hifi_track = has_linear_track = False
    audio_summary = ""
    for channels, track_name in mkv_audio_tracks(mkv):
        mode = "mono" if channels == 1 else "stereo"
        audio_summary += f"    {track_name or 'unnamed'}: {mode}\n"
        if "hifi" in track_name.lower():
            has_hifi_track = True
        if "linear" in track_name.lower():
            has_linear_track = True

    capture_date_iso, capture_date_de = parse_capture_date(base)

    return TapeInfo(
        base=base,
        mkv=mkv,
        runtime=seconds_to_hms(video_duration(mkv)),
        tag_title=format_tag(mkv, "title"),
        tag_source=format_tag(mkv, "SOURCE"),
        tag_date=format_tag(mkv, "DATE_RELEASED"),
        tag_comment=format_tag(mkv, "COMMENT"),
        capture_date_iso=capture_date_iso,
        capture_date_de=capture_date_de,
        tv_system=detect_tv_system(base),
        tape_format=detect_tape_format(base),
        has_hifi_track=has_hifi_track,
        has_linear_track=has_linear_track,
        audio_summary=audio_summary,
        chapters=mkv_chapters(mkv),
        rf_video=find_rf_channel(capture_dirs, base, "video"),
        rf_video_20=find_rf(capture_dirs, base, "-video.8bit.20msps.flac"),
        rf_hifi=find_rf_channel(capture_dirs, base, "hifi"),
        rf_linear=find_rf_channel(capture_dirs, base, "linear"),
        # FLAC only — uncompressed/other-format RF is rejected by the early check
        # in cmd_upload (find_uncompressed_rf), so no .u8 fallback here.
        rf_headswitch=find_rf_channel(capture_dirs, base, "headswitch"),
        info_txt=find_rf(capture_dirs, base, "-info.txt"),
        vhs_decode_version=detect_vhs_decode_version(decoded_dir, base),
        ia_identifier=ia_identifier(base),
    )


def print_summary(info: TapeInfo, platform: str) -> None:
    hr()
    print(f"VHS Upload Preparation — {platform.upper()}")
    hr()
    print(f"Tape base:      {info.base}")
    print(f"Source MKV:     {info.mkv}")
    print(f"Runtime:        {info.runtime}")
    print(f"Capture date:   {info.capture_date_iso}")
    print(f"Title tag:      {info.tag_title or '—'}")
    print(f"Source tag:     {info.tag_source or '—'}")
    print(f"Date tag:       {info.tag_date or '—'}")
    print(f"Comment tag:    {info.tag_comment or '—'}")
    print(f"Chapters:       {len(info.chapters)}")
    hifi = "yes" if info.has_hifi_track else "no"
    linear = "yes" if info.has_linear_track else "no"
    print(f"Audio tracks:   HiFi={hifi} Linear={linear}")
    if info.audio_summary:
        print(info.audio_summary, end="")
    if platform == "ia":
        print(f"RF video:       {info.rf_video or 'NOT FOUND'}")
        print(f"RF video 20M:   {info.rf_video_20 or 'not yet resampled'}")
        print(f"RF hifi:        {info.rf_hifi or '—'}")
        print(f"RF linear:      {info.rf_linear or '—'}")
        print(f"RF headswitch:  {info.rf_headswitch or '—'}")
        print(f"Info txt:       {info.info_txt or '—'}")
        print(f"vhs-decode:     {info.vhs_decode_version or 'could not detect'}")
    hr()
    print()


# =============================================================================
# Argument parsing
# =============================================================================


def add_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "upload",
        help="Build an Internet Archive / YouTube upload folder from a final encode",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "input_mkv",
        nargs="+",
        help="Final encode from `vhs-tool encode` (./final/...); a wildcard works "
        "as long as it matches exactly one .mkv (sidecars like .llc are ignored)",
    )
    parser.add_argument(
        "platform",
        nargs="?",
        help="Target platform: ia | youtube (asked interactively if omitted)",
    )
    parser.add_argument(
        "--base",
        help="Tape base name driving RF capture lookup, decode-version detection, "
        "capture date / TV-system / format detection and all output names "
        "(folder + files). Default: the full MKV filename — encode-profile "
        "suffixes (_anime, _youtube, ...) are NOT stripped. Use this when the RF "
        "capture is named differently from the final MKV, e.g. when uploading a "
        "profile-suffixed encode.",
    )
    parser.add_argument(
        "--upload-dir",
        default=_CFG.paths.upload,
        help=f"Upload folder root (default: {_CFG.paths.upload})",
    )
    parser.add_argument(
        "--capture-dir",
        dest="capture_dirs",
        action="append",
        metavar="DIR",
        help="Directory searched (depth 3) for RF capture files (repeatable; "
        f"default: {' '.join(_CFG.paths.captures)})",
    )
    parser.add_argument(
        "--decoded-dir",
        default=_CFG.paths.decoded,
        help=f"Decode artifacts dir, for vhs-decode version detection "
        f"(default: {_CFG.paths.decoded})",
    )
    parser.add_argument(
        "--tools-dir",
        default=_CFG.paths.tools,
        help=f"Tools dir holding the VapourSynth .vpy bundled into Pipeline/ "
        f"(default: {_CFG.paths.tools})",
    )
    parser.set_defaults(func=cmd_upload)


# =============================================================================
# Command
# =============================================================================


def cmd_upload(args: argparse.Namespace) -> int:
    check_deps("ffmpeg", "ffprobe", "mkvmerge", "mkvextract")

    # nargs="+" consumes greedily, so a trailing platform word lands in the
    # input list when a wildcard was used — reclaim it before classifying.
    values = expand_wildcards(args.input_mkv)
    if args.platform is None and len(values) > 1:
        candidate = values[-1].lower()
        if candidate in ("ia", "youtube") and not Path(values[-1]).exists():
            args.platform = values.pop()
    if len(values) > 1:  # wildcard expansion — keep the MKVs, drop sidecars (.llc, ...)
        values = [v for v in values if v.lower().endswith(".mkv")]
        if not values:
            raise ToolError("None of the matched files is an MKV")
        if len(values) > 1:
            raise ToolError(
                "More than one MKV matched — name one: " + ", ".join(Path(v).name for v in values)
            )
    input_mkv = Path(values[0])
    if not input_mkv.is_file():
        raise ToolError(f"Input not found: {input_mkv}")

    platform = normalize_platform(args.platform or ask("Platform", "ia", ["ia", "youtube"]))

    # Tape base name — drives RF capture lookup, decode-version detection,
    # capture date / TV-system / format detection and every output name.
    # Defaults to the full MKV name (encode-profile suffixes like _anime are
    # purely informational and never stripped); --base overrides it when the RF
    # capture is named differently from the final MKV. A path may be passed
    # (e.g. the RF capture path without its -video.flac suffix): the directory
    # part is searched for the RF files, only the file name part becomes the base.
    mkv_base = input_mkv.name.removesuffix(".mkv")
    base = mkv_base
    capture_dirs = args.capture_dirs or list(_CFG.paths.captures)
    if args.base:
        base_path = Path(args.base)
        base = base_path.name
        parent = str(base_path.parent)
        if parent != ".":
            capture_dirs = [parent, *capture_dirs]
            print(
                f"Note: using tape base '{base}' (overrides MKV name '{mkv_base}'); "
                f"searching '{parent}' for RF captures"
            )
        else:
            print(f"Note: using tape base '{base}' (overrides MKV name '{mkv_base}')")

    # IA accepts only FLAC-compressed RF — fail fast (before any heavy probing)
    # if a name-matching capture has a raw/other extension, so it is fixed rather
    # than silently shipped uncompressed or dropped.
    if platform == "ia":
        uncompressed = find_uncompressed_rf(capture_dirs, base)
        if uncompressed:
            listing = "\n".join(f"  {path}" for path in sorted(uncompressed))
            raise ToolError(
                "IA upload accepts only FLAC-compressed RF captures, but found "
                f"non-FLAC file(s):\n{listing}\n"
                "Compress them to .flac (e.g. with flac/sox) and re-run."
            )

    info = gather_info(input_mkv, base, capture_dirs, Path(args.decoded_dir))
    print_summary(info, platform)

    if platform == "youtube":
        return _upload_youtube(info, Path(args.upload_dir))
    return _upload_ia(info, Path(args.upload_dir), Path(args.tools_dir))


# =============================================================================
# YouTube
# =============================================================================


def _upload_youtube(info: TapeInfo, upload_dir: Path) -> int:
    item_dir = upload_dir / f"{info.base}_YT"
    yt_mkv = item_dir / f"{info.base}_youtube.mkv"

    # -- Prompts ---------------------------------------------------------------
    ia_url = ask("Internet Archive link", LINK_PLACEHOLDER)
    teletext = confirm("Teletext included?")
    extra_text = ask("Info text (shown at the top, optional)")
    recording_date = ask("Aufnahmedatum/-jahr (optional)", info.tag_date)

    item_dir.mkdir(parents=True, exist_ok=True)

    # -- description.txt (before the encode: cheap, and survives an aborted run) ---
    (item_dir / "description.txt").write_text(
        build_youtube_description(
            base=info.base,
            recording_date=recording_date,
            capture_date_de=info.capture_date_de,
            ia_url=ia_url,
            teletext=teletext,
            extra_text=extra_text,
            chapters=info.chapters,
        ),
        encoding="utf-8",
    )
    print(f"description.txt written: {item_dir / 'description.txt'}")

    # -- Encode (last: takes long) -------------------------------------------------
    overwrite = False
    if yt_mkv.is_file():
        print(f"YouTube encode exists: {yt_mkv}")
        overwrite = confirm("Overwrite (re-encode)?")
    if yt_mkv.is_file() and not overwrite:
        print("Keeping existing encode.")
    else:
        profile = FFMPEG_PROFILES["youtube-upscale"]
        print()
        print(f"YouTube encode ({profile.describe()}): this takes a while.")
        if confirm("Start encode now?", default=True):
            # The old encode (if any) stays intact until the new one succeeded.
            encode_atomic(info.mkv, yt_mkv, profile)
        else:
            print("Skipped. Re-run the script later to encode.")

    print()
    hr()
    print(f"YouTube upload folder ready: {item_dir}")
    print()
    for entry in sorted(item_dir.iterdir()):
        print(f"  {entry.name:<50} {human_size(entry)}")
    print()
    print(f"Suggested video title: {info.tag_title or info.base}")
    if not info.chapters:
        print("Note: no chapters in MKV — description has no chapter list.")
    elif len(info.chapters) < 3:
        print(f"Note: YouTube needs ≥3 chapters for the chapter bar (found {len(info.chapters)}).")
    print()
    print("Manual upload: video + paste description.txt, set title/visibility.")
    hr()
    return 0


# =============================================================================
# Internet Archive
# =============================================================================


def _upload_ia(info: TapeInfo, upload_dir: Path, tools_dir: Path) -> int:
    item_dir = upload_dir / f"{info.base}_IA"

    # -- Prompts (everything up front, heavy work after one confirm) ---------------
    print("Notes.txt details (Enter accepts the default):")
    tape_notes = ask("Tape notes")
    tape_speed = ask("Tape speed", "SP", ["SP", "LP", "EP"])
    colour = ask("Colour", "Yes", ["Yes", "No"])
    recording_date = ask("Date of Recording", info.tag_date or "unknown")
    vhs_decode_version = ask(
        "vhs-decode version", info.vhs_decode_version or _CFG.defaults.vhs_decode_version
    )
    extra_params = ask("Extra decode parameters", _CFG.defaults.extra_decode_params)
    teletext = confirm(
        "Teletext included (teletext/ folder)?", default=(item_dir / "teletext").is_dir()
    )

    has_hifi_rf = info.rf_hifi is not None
    has_linear_rf = info.rf_linear is not None

    # Resample plan
    rf_video_20 = info.rf_video_20
    resample_target = item_dir / "Capture_Data" / f"{info.base}-video.8bit.20msps.flac"
    need_resample = False
    if resample_target.is_file():
        resample_note = "already in upload folder"
    elif rf_video_20:
        resample_note = f"already resampled: {rf_video_20}"
    elif info.rf_video:
        need_resample = True
        resample_note = f"will resample {info.rf_video}"
    else:
        resample_note = "NO RF VIDEO FOUND — Capture_Data will be incomplete!"

    print()
    print("Planned steps:")
    print(f"  1. Video RF → 20 MSPS 8-bit  ({resample_note})")
    print("  2. Copy RF files into Capture_Data/")
    print("  3. Copy final MKV + encode preview MP4 into Video/")
    print("  4. Copy VapourSynth .vpy into Pipeline/, extract MKV cover attachment (if any)")
    print("  5. Write Notes.txt + _rules.conf")
    print("  6. Generate archive.sha256")
    print()
    if not confirm("Continue?", default=True):
        print("Aborted.")
        return 0

    capture_data = item_dir / "Capture_Data"
    for subdir in ("Capture_Data", "Video", "Pipeline"):
        (item_dir / subdir).mkdir(parents=True, exist_ok=True)

    # -- 1. Resample video RF to 20 MSPS -------------------------------------------
    # The 20 MSPS downsample is only useful for the IA upload, so write it straight
    # into Capture_Data/ (out_dir) instead of next to the source capture — avoids
    # leaving a duplicate copy behind in the captures folder.
    print()
    print("Step 1: Video RF (20 MSPS 8-bit)...")
    if need_resample:
        rf_video_20 = rf_resample.resample_file(
            info.rf_video,
            rf_resample.VIDEO_RATE,
            rf_resample.VIDEO_CUTOFF,
            "video",
            out_dir=capture_data,
        )
        if not rf_video_20 or not rf_video_20.is_file():
            raise ToolError(f"Resample did not produce a 20 MSPS video RF from {info.rf_video}")

    # -- 2. Copy RF files -----------------------------------------------------------
    print()
    print("Step 2: Copying RF files into Capture_Data/...")
    # rf_video_20 may already live in capture_data (freshly resampled there) — the
    # parent check skips a needless self-copy; pre-existing 20 MSPS files and the
    # other channels/info.txt are copied in.
    for rf in (
        rf_video_20,
        info.rf_hifi,
        info.rf_linear,
        info.rf_headswitch,
        info.info_txt,
    ):
        if rf and rf.parent != capture_data:
            copy_into(rf, capture_data)
    if not rf_video_20 and not resample_target.is_file():
        print("  WARNING: no video RF in Capture_Data — add it manually and re-run.")

    # -- 3. Final MKV + preview ------------------------------------------------------
    print()
    print("Step 3: Video/...")
    item_mkv = item_dir / "Video" / f"{info.base}.mkv"
    if item_mkv.is_file():
        print(f"  exists, skipping: {item_mkv}")
    else:
        copy_into(info.mkv, item_dir / "Video")
        if info.mkv.name != item_mkv.name:
            (item_dir / "Video" / info.mkv.name).rename(item_mkv)

    preview_mp4 = item_dir / "Video" / f"{info.base}.preview.mp4"
    if preview_mp4.is_file():
        print(f"  preview exists, skipping: {preview_mp4}")
    else:
        print("  encoding preview MP4 (x264, for the archive.org player)...")
        encode_atomic(item_mkv, preview_mp4, FFMPEG_PROFILES["archive-preview"], loglevel="warning")

    # -- 4. Pipeline (.vpy) + cover --------------------------------------------------
    print()
    print("Step 4: Pipeline/ + cover...")
    for name in _CFG.upload.pipeline_files:
        src = tools_dir / name
        if src.is_file():
            shutil.copy(src, item_dir / "Pipeline" / name)
            print(f"  Pipeline/{name}")
        else:
            print(f"  not found, skipping: {src}")

    # Extract MKV attachments (cover etc.) into item root
    for att_id, att_name in mkv_attachments(item_mkv):
        target = item_dir / att_name
        if target.is_file():
            print(f"  attachment exists, skipping: {att_name}")
        else:
            run(["mkvextract", item_mkv, "attachments", f"{att_id}:{target}"], capture=True)
            print(f"  extracted attachment: {att_name}")

    # -- 5. Notes.txt + _rules.conf ---------------------------------------------------
    print()
    print("Step 5: Notes.txt + _rules.conf...")
    (item_dir / "Notes.txt").write_text(
        build_notes(
            tape_notes=tape_notes,
            tag_title=info.tag_title,
            tape_format=info.tape_format,
            tape_speed=tape_speed,
            tv_system=info.tv_system,
            colour=colour,
            has_hifi_rf=has_hifi_rf,
            has_hifi=has_hifi_rf or info.has_hifi_track,
            has_linear=has_linear_rf or info.has_linear_track,
            teletext=teletext,
            runtime=info.runtime,
            recording_date=recording_date,
            capture_date_iso=info.capture_date_iso,
            vhs_decode_version=vhs_decode_version,
            extra_params=extra_params,
        ),
        encoding="utf-8",
    )
    print("  Notes.txt written")
    (item_dir / "_rules.conf").write_text("CAT.ALL\n", encoding="utf-8")
    print("  _rules.conf written")

    # -- 6. Checksums ------------------------------------------------------------------
    print()
    print("Step 6: archive.sha256...")
    if teletext and not (item_dir / "teletext").is_dir():
        print("  NOTE: Teletext = Yes but no teletext/ folder yet.")
        print("        Add it manually, then re-run this script to refresh checksums.")
    if confirm("Generate checksums now (may take a while)?", default=True):
        count = write_checksums(item_dir)
        print(f"  archive.sha256 written ({count} files)")
    else:
        print("  skipped — re-run the script to generate.")

    # -- Summary -------------------------------------------------------------------------
    print()
    hr()
    print(f"IA upload folder ready: {item_dir}")
    print()
    for rel, size in walk_files(item_dir):
        print(f"  {rel:<70} {size / 1024 / 1024:8.1f} MB")
    print()
    print("Next steps:")
    print("  - Review Notes.txt")
    if teletext and not (item_dir / "teletext").is_dir():
        print("  - Add teletext/ folder, then re-run for fresh checksums")
    print("  - Upload via the separate IA upload script (ia CLI)")
    hr()
    return 0
