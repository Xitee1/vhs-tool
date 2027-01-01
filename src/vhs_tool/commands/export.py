"""vhs-tool export — decoded TBC + aligned FLAC → lossless FFV1 video + Opus audio.

Port of tools/6_export.sh (Step 1 of the publish pipeline).

Output files:
  {output}.ffv1.mkv     Lossless FFV1 10-bit 4:2:2 video
  {output}.hifi.opus    HiFi Opus audio (skipped with a warning if no HiFi source exists)
  {output}.linear.opus  Linear Opus audio

With --lossless-audio the audio becomes {output}.hifi.flac and
{output}.linear.flac, unchanged copies of the aligned FLAC files.

Run this first, then `vhs-tool encode` for postprocessing and final encoding.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path

from ..common import (
    DECODED_SUFFIXES,
    ToolError,
    audio_channels,
    check_deps,
    collapse_base_args,
    human_size,
    run,
    suffix_stripper,
)
from ..config import get_config

_CFG = get_config()

# -- Defaults ------------------------------------------------------------------
MONO_THRESHOLD_DB = -50.0
HIFI_BITRATE_STEREO = "160k"
HIFI_BITRATE_MONO = "80k"
LINEAR_BITRATE_STEREO = "96k"
LINEAR_BITRATE_MONO = "64k"

PARTS = ("linear", "hifi", "video")


def parse_only(value: str) -> list[str]:
    """Parse a comma-separated --only value into a validated list of parts."""
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError(f"expected at least one of: {', '.join(PARTS)}")
    invalid = [p for p in parts if p not in PARTS]
    if invalid:
        raise argparse.ArgumentTypeError(
            f"invalid part(s): {', '.join(invalid)} (choose from {', '.join(PARTS)})"
        )
    return parts


def add_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "export",
        help="Export decoded TBC files to lossless FFV1 video + Opus audio",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "base_path",
        nargs="+",
        help="Decoded files base path (without suffix), e.g. "
        "./decoded/VHS_PAL_Tape__Name-2026-05-03_18_14_58_02_00; "
        "a full artifact file name (-video.tbc, ...) or a wildcard over the "
        "decoded files works too",
    )
    parser.add_argument(
        "-o",
        "--output",
        help=f"Output base path without extension (default: {_CFG.paths.export}/<input-basename>)",
    )
    parser.add_argument(
        "--only",
        type=parse_only,
        metavar="{linear,hifi,video}[,...]",
        help="Export only specific parts, comma-separated (e.g. --only linear,video)",
    )
    parser.add_argument(
        "--force-mono",
        action="store_true",
        help="Force mono downmix (pan L+R) regardless of detection",
    )
    parser.add_argument(
        "--lossless-audio",
        action="store_true",
        help="Export the audio as FLAC instead of Opus, with unchanged channels "
        "(unless --force-mono is given)",
    )
    parser.add_argument(
        "--process-vbi",
        action="store_true",
        help="Process VBI data during FFV1 export (off by default)",
    )
    parser.add_argument(
        "--lang",
        default=_CFG.defaults.lang,
        help=f"Audio language code (default: {_CFG.defaults.lang})",
    )
    parser.add_argument(
        "--tbc-tools",
        default=_CFG.binaries.tbc_tools,
        help=f"Path to tbc-tools AppImage (default: {_CFG.binaries.tbc_tools})",
    )
    parser.add_argument(
        "--config-file",
        default=_CFG.binaries.tbc_export_config,
        help=f"Path to tbc-video-export.json (default: {_CFG.binaries.tbc_export_config})",
    )
    parser.set_defaults(func=cmd_export)


# -- Mono/Stereo detection -----------------------------------------------------


def detect_channels(file: Path, label: str) -> str:
    """Return 'mono' or 'stereo' for an audio file.

    Single-channel sources are mono by definition; for 2-channel sources the
    L-R difference RMS level decides (below MONO_THRESHOLD_DB → dual-mono).
    """
    if audio_channels(file) == 1:
        print(f"  {label}: mono (source is single channel)")
        return "mono"

    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-i",
            str(file),
            "-af",
            "pan=1c|c0=c0-c1,astats=metadata=1:reset=0",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    rms_lines = [
        line for line in (proc.stderr + proc.stdout).splitlines() if "RMS level dB" in line
    ]
    if proc.returncode != 0 or not rms_lines:
        tail = "\n".join(proc.stderr.strip().splitlines()[-5:])
        raise ToolError(
            f"Channel detection failed for {file} (ffmpeg exit {proc.returncode}): {tail}"
        )
    raw = rms_lines[-1].split("RMS level dB:")[-1].strip()
    try:
        diff_rms = float(raw)  # "-inf" (perfect dual-mono) parses fine
    except ValueError as exc:
        raise ToolError(
            f"Channel detection failed for {file}: unexpected RMS value {raw!r}"
        ) from exc

    if diff_rms < MONO_THRESHOLD_DB:
        print(f"  {label}: mono (L-R diff: {raw} dB)")
        return "mono"
    print(f"  {label}: stereo (L-R diff: {raw} dB)")
    return "stereo"


def transcode_opus(
    src: Path, dst: str, mode: str, bitrate_stereo: str, bitrate_mono: str, label: str
) -> None:
    bitrate = bitrate_mono if mode == "mono" else bitrate_stereo
    print(f"  {label}: Opus {bitrate} {mode} → {dst}")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-y", "-i", src]
    # Downmix only multi-channel sources: on a 1-channel input the pan filter
    # would treat the missing c1 as silence and attenuate the output by 6 dB.
    if mode == "mono" and audio_channels(src) > 1:
        cmd += ["-af", "pan=1c|c0=0.5*c0+0.5*c1"]
    cmd += ["-c:a", "libopus", "-b:a", bitrate, "-vbr", "on", "-application", "audio", dst]
    run(cmd)


def export_flac(src: Path, dst: str, force_mono: bool, label: str) -> None:
    """Export the aligned FLAC as it is, or downmixed to mono."""
    downmix = force_mono and audio_channels(src) > 1
    print(f"  {label}: FLAC {'mono' if downmix else 'unchanged'} → {dst}")
    if downmix:
        run(
            ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-y", "-i", src,
             "-af", "pan=1c|c0=0.5*c0+0.5*c1", "-c:a", "flac", "-sample_fmt", "s32", dst]
        )  # fmt: skip
    else:
        shutil.copy(src, dst)


# -- Video export --------------------------------------------------------------


def video_export_cmd(
    tbc_tools: Path, config_file: Path, tbc_file: Path, output: str, process_vbi: bool
) -> list:
    """Build the call to the tbc-video-export bundled in the tbc-tools AppImage."""
    cmd = [tbc_tools, "tbc-video-export", "--config-file", config_file]
    if process_vbi:
        cmd.append("--process-vbi")
    # Without --no-overcorrect, tape sources default to heavy dropout correction.
    cmd += [
        "--no-overcorrect",
        "--export-metadata",
        "--profile",
        "ffv1",
        tbc_file,
        output,
    ]
    return cmd


# -- Command -------------------------------------------------------------------


def cmd_export(args: argparse.Namespace) -> int:
    check_deps("ffmpeg", "ffprobe")

    only: list[str] = args.only or []

    def should_run(part: str) -> bool:
        return not only or part in only

    strip = suffix_stripper(*DECODED_SUFFIXES)
    base = Path(collapse_base_args(args.base_path, strip))
    base_path = str(base.with_name(strip(base.name)))  # a full artifact file name works too
    output = args.output or str(Path(_CFG.paths.export) / Path(base_path).name)

    tbc_tools = Path(args.tbc_tools)
    config_file = Path(args.config_file)

    # Dependency checks (only validate what's actually needed)
    if should_run("video"):
        if not tbc_tools.is_file():
            raise ToolError(f"tbc-tools not found: {tbc_tools}")
        if not config_file.is_file():
            raise ToolError(f"Config file not found: {config_file}")

    # Discover files
    tbc_file = Path(f"{base_path}-video.tbc")
    hifi_flac = Path(f"{base_path}-hifi.aligned.flac")
    linear_flac = Path(f"{base_path}-linear.aligned.flac")

    if should_run("video") and not tbc_file.is_file():
        raise ToolError(f"TBC file not found: {tbc_file}")
    if should_run("linear") and not linear_flac.is_file():
        raise ToolError(f"Linear audio not found: {linear_flac}")

    # A missing HiFi track is normal (tapes without HiFi, or `vhs-tool audio`
    # dropped a noise-only decode) — skip it with a warning, like `vhs-tool
    # audio` does. Only an explicit `--only hifi` turns it into an error.
    has_hifi = hifi_flac.is_file()
    if "hifi" in only and not has_hifi:
        raise ToolError(f"HiFi audio not found: {hifi_flac}")

    Path(output).parent.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print("VHS Decode Export")
    print("=" * 60)
    print(f"Base path:  {base_path}")
    print(f"Output:     {output}")
    print(f"TBC file:   {tbc_file}")
    print(f"Linear:     {linear_flac}")
    print(f"HiFi:       {hifi_flac if has_hifi else 'not found'}")
    print(f"Only:       {' '.join(only) if only else 'all'}")
    print(f"Force mono: {args.force_mono}")
    print(f"Language:   {args.lang}")
    print("=" * 60)

    # Mono/Stereo detection (lossless audio keeps its channels)
    linear_mode = hifi_mode = "mono"
    if not args.lossless_audio:
        print("\nDetecting channel layout...")
        if args.force_mono:
            print("  Forced mono downmix (--force-mono)")
        else:
            if should_run("linear"):
                linear_mode = detect_channels(linear_flac, "Linear")
            if should_run("hifi") and has_hifi:
                hifi_mode = detect_channels(hifi_flac, "HiFi")

    # Export audio as FLAC or transcode it to Opus
    audio_ext = "flac" if args.lossless_audio else "opus"
    linear_out = f"{output}.linear.{audio_ext}"
    hifi_out = f"{output}.hifi.{audio_ext}"

    if should_run("linear") and args.lossless_audio:
        print("\nExporting Linear audio...")
        export_flac(linear_flac, linear_out, args.force_mono, "Linear")
    elif should_run("linear"):
        print("\nTranscoding Linear audio...")
        transcode_opus(
            linear_flac,
            linear_out,
            linear_mode,
            LINEAR_BITRATE_STEREO,
            LINEAR_BITRATE_MONO,
            "Linear",
        )
    else:
        print("\nSkipping Linear audio")

    if not should_run("hifi"):
        print("\nSkipping HiFi audio")
    elif has_hifi and args.lossless_audio:
        print("\nExporting HiFi audio...")
        export_flac(hifi_flac, hifi_out, args.force_mono, "HiFi")
    elif has_hifi:
        print("\nTranscoding HiFi audio...")
        transcode_opus(
            hifi_flac, hifi_out, hifi_mode, HIFI_BITRATE_STEREO, HIFI_BITRATE_MONO, "HiFi"
        )
    else:
        print(f"\nWARN: HiFi audio not found, skipping HiFi: {hifi_flac}")

    # Export FFV1 from TBC
    ffv1_file = Path(f"{output}.ffv1.mkv")
    if should_run("video"):
        print("\nExporting FFV1...")
        run(video_export_cmd(tbc_tools, config_file, tbc_file, output, args.process_vbi))

        # tbc-video-export creates {base}.mkv — rename to {base}.ffv1.mkv
        tbc_output = Path(f"{output}.mkv")
        if tbc_output.is_file() and tbc_output != ffv1_file:
            tbc_output.rename(ffv1_file)

        if not ffv1_file.is_file():
            raise ToolError("FFV1 export failed")
    else:
        print("\nSkipping video export")

    print()
    print("=" * 60)
    print("Export complete!")
    print()
    for label, file in (
        ("Video", ffv1_file),
        ("Linear", Path(linear_out)),
        ("HiFi", Path(hifi_out)),
    ):
        if file.is_file():
            print(f"  {label}: {file} ({human_size(file)})")
    print()
    if should_run("hifi") and not has_hifi:
        print(f"WARNING: No HiFi audio found ({hifi_flac}) — exported without HiFi.")
        print()
    print("Next: Run `vhs-tool encode` to postprocess and encode.")
    print("=" * 60)
    return 0
