import pytest

import vhs_tool.commands.encode as encode
from vhs_tool.commands.encode import (
    Segment,
    adjust_chapter_ts,
    build_cut_segments,
    cut_audio,
    find_exported_audio,
    parse_chapters,
)
from vhs_tool.common import ToolError


def test_single_cut_pair():
    keep, remove = build_cut_segments([("begin", "00:10:00"), ("end", "00:20:00")], duration=3600.0)
    assert remove == [Segment(600.0, 1200.0)]
    assert keep == [Segment(0.0, 600.0), Segment(1200.0, 3600.0)]


def test_leading_end_implies_begin_at_zero():
    keep, remove = build_cut_segments([("end", "00:01:00")], duration=100.0)
    assert remove == [Segment(0.0, 60.0)]
    assert keep == [Segment(60.0, 100.0)]


def test_trailing_begin_cuts_to_end():
    keep, remove = build_cut_segments([("begin", "00:01:00")], duration=100.0)
    assert remove == [Segment(60.0, 100.0)]
    assert keep == [Segment(0.0, 60.0)]


def test_consecutive_same_type_rejected():
    with pytest.raises(ToolError, match="alternate"):
        build_cut_segments([("begin", "00:01:00"), ("begin", "00:02:00")], duration=3600.0)


def test_non_increasing_rejected():
    with pytest.raises(ToolError, match="strictly increasing"):
        build_cut_segments([("begin", "00:02:00"), ("end", "00:01:00")], duration=3600.0)


def test_timestamp_beyond_duration_rejected():
    with pytest.raises(ToolError, match="exceeds video duration"):
        build_cut_segments([("begin", "01:00:00")], duration=60.0)


def test_cut_everything_rejected():
    with pytest.raises(ToolError, match="entire video"):
        build_cut_segments([("end", "00:01:40")], duration=100.0)


def test_chapter_shifting():
    _, remove = build_cut_segments([("begin", "00:10:00"), ("end", "00:20:00")], duration=3600.0)
    # Chapter after the cut shifts left by the removed 10 minutes
    assert adjust_chapter_ts("00:30:00", remove) == "00:20:00.000"
    # Chapter before the cut is unchanged
    assert adjust_chapter_ts("00:05:00", remove) == "00:05:00.000"


def test_chapter_inside_cut_rejected():
    _, remove = build_cut_segments([("begin", "00:10:00"), ("end", "00:20:00")], duration=3600.0)
    with pytest.raises(ToolError, match="falls inside removed segment"):
        adjust_chapter_ts("00:15:00", remove)


def test_parse_chapters_normalizes_bare_timestamp():
    # The original bug: "00:02:14" without .mmm was rejected by mkvmerge.
    parsed = parse_chapters(["00:02:14 Main", "00:24:55.000 Outro"])
    assert parsed == [("00:02:14.000", "Main"), ("00:24:55.000", "Outro")]


def test_parse_chapters_keeps_multiword_title():
    assert parse_chapters(["00:00:02.000 Start of show"]) == [("00:00:02.000", "Start of show")]


def test_parse_chapters_missing_title_rejected():
    with pytest.raises(ToolError):
        parse_chapters(["00:02:14"])


def test_parse_chapters_invalid_timestamp_rejected():
    with pytest.raises(ToolError):
        parse_chapters(["2:14 Main"])


def test_find_exported_audio(tmp_path):
    base = str(tmp_path / "X")
    assert find_exported_audio(base) == (None, None)

    linear, hifi = tmp_path / "X.linear.opus", tmp_path / "X.hifi.flac"
    linear.touch()
    assert find_exported_audio(base) == (None, linear)
    hifi.touch()
    assert find_exported_audio(base) == (hifi, linear)


def test_find_exported_audio_rejects_a_track_in_both_formats(tmp_path):
    for name in ("X.hifi.opus", "X.linear.opus", "X.linear.flac"):
        (tmp_path / name).touch()
    with pytest.raises(ToolError, match="keep only one") as error:
        find_exported_audio(str(tmp_path / "X"))
    assert "X.linear.opus" in str(error.value) and "X.linear.flac" in str(error.value)
    assert "X.hifi.opus" not in str(error.value)


def test_cut_audio_cuts_flac_to_the_sample(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(encode, "run", commands.append)
    keep = [Segment(0.0, 60.0), Segment(90.5, 120.0)]

    out = cut_audio(tmp_path / "X.hifi.flac", "hifi", keep, tmp_path)

    assert out == tmp_path / "hifi.cut.flac"
    cmd = commands[0]
    assert cmd[cmd.index("-filter_complex") + 1] == (
        "[0:a]atrim=0.000000:60.000000,asetpts=PTS-STARTPTS[a0];"
        "[0:a]atrim=90.500000:120.000000,asetpts=PTS-STARTPTS[a1];"
        "[a0][a1]concat=n=2:v=0:a=1"
    )


def test_cut_audio_keeps_cutting_opus_with_mkvmerge(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(encode, "cut_audio_with_mkvmerge", lambda *args: calls.append(args))
    keep = [Segment(0.0, 60.0)]

    out = cut_audio(tmp_path / "X.hifi.opus", "hifi", keep, tmp_path)

    assert out == tmp_path / "hifi.cut.mkv"
    assert calls == [(tmp_path / "X.hifi.opus", out, keep, tmp_path)]
