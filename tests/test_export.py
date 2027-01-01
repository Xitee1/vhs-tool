import argparse
from pathlib import Path

import pytest

import vhs_tool.commands.export as export
from vhs_tool.commands.export import export_flac, parse_only, video_export_cmd


def test_single_part():
    assert parse_only("video") == ["video"]


def test_comma_separated_list():
    assert parse_only("linear,video") == ["linear", "video"]
    assert parse_only("linear,hifi,video") == ["linear", "hifi", "video"]


def test_whitespace_and_empty_items_ignored():
    assert parse_only(" linear , video ") == ["linear", "video"]
    assert parse_only("linear,,video,") == ["linear", "video"]


def test_invalid_part_rejected():
    with pytest.raises(argparse.ArgumentTypeError, match="invalid part"):
        parse_only("linear,audio")


def test_empty_value_rejected():
    with pytest.raises(argparse.ArgumentTypeError, match="at least one"):
        parse_only(",")


# -- Lossless audio ------------------------------------------------------------


def test_export_flac_copies_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(export, "run", lambda cmd: pytest.fail("must not transcode"))
    src, dst = tmp_path / "X-hifi.aligned.flac", tmp_path / "X.hifi.flac"
    src.write_bytes(b"flac")

    export_flac(src, str(dst), False, "HiFi")

    assert dst.read_bytes() == b"flac"
    assert src.is_file()


def test_export_flac_force_mono_downmixes(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(export, "run", commands.append)
    monkeypatch.setattr(export, "audio_channels", lambda file: 2)

    export_flac(tmp_path / "X-hifi.aligned.flac", "X.hifi.flac", True, "HiFi")

    assert "pan=1c|c0=0.5*c0+0.5*c1" in commands[0]
    assert commands[0][-1] == "X.hifi.flac"


# -- tbc-video-export command ---------------------------------------------------


def _cmd(process_vbi: bool) -> list[str]:
    cmd = video_export_cmd(
        Path("tbc-tools.AppImage"), Path("cfg.json"), Path("tape-video.tbc"), "out", process_vbi
    )
    return [str(c) for c in cmd]


def test_video_export_cmd():
    assert _cmd(process_vbi=False) == [
        "tbc-tools.AppImage",
        "tbc-video-export",
        "--config-file",
        "cfg.json",
        "--no-overcorrect",
        "--export-metadata",
        "--profile",
        "ffv1",
        "tape-video.tbc",
        "out",
    ]


def test_video_export_cmd_process_vbi():
    cmd = _cmd(process_vbi=True)
    assert "--process-vbi" in cmd
    assert [c for c in cmd if c != "--process-vbi"] == _cmd(process_vbi=False)
