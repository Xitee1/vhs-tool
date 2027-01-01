from types import SimpleNamespace

import pytest

from vhs_tool import flac
from vhs_tool.cli import build_parser
from vhs_tool.commands import audio
from vhs_tool.commands.audio import derive_base, parse_peak_gain, process_hifi, validate_hifi
from vhs_tool.common import ToolError


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("VHS_PAL_Tape_010", "VHS_PAL_Tape_010"),
        ("VHS_PAL_Tape_010-hifi.flac", "VHS_PAL_Tape_010"),
        ("VHS_PAL_Tape_010-linear.flac", "VHS_PAL_Tape_010"),
        ("VHS_PAL_Tape_010-hifi.wav", "VHS_PAL_Tape_010"),
        ("VHS_PAL_Tape_010-linear", "VHS_PAL_Tape_010"),
    ],
)
def test_derive_base(name, expected):
    assert derive_base(name) == expected


def test_parse_peak_gain():
    assert parse_peak_gain("... Peak gain is 349.17%. ...") == 349.17
    assert parse_peak_gain("Decoding...\nPeak gain is 1.5%.\nDone") == 1.5
    assert parse_peak_gain("no gain reported") is None
    assert parse_peak_gain("") is None


def test_validate_hifi():
    assert validate_hifi(349.17, 5.0) is True
    assert validate_hifi(5.0, 5.0) is True  # at threshold = valid (bash: fails only if <)
    assert validate_hifi(1.5, 5.0) is False
    assert validate_hifi(None, 5.0) is True  # unparsable → pass through unvalidated


@pytest.mark.parametrize(
    ("header_samples", "piped"),
    [
        (1_000, True),  # MISRC GUI: 1/1000 of the real count
        (1_000_000, False),
        (0, False),  # unknown: hifi-decode reads until the end by itself
    ],
)
def test_hifi_decode_pipes_files_with_short_header(
    tmp_path, monkeypatch, capsys, header_samples, piped
):
    hifi = tmp_path / "Tape_hifi_8-bit_10msps.flac"
    hifi.write_bytes(bytes(600_000))
    info = flac.FlacInfo("a" * 32, 65535, 65535, 10_000, 1, 8)
    monkeypatch.setattr(audio, "read_flac_info", lambda file: info)
    monkeypatch.setattr(
        flac, "run", lambda *args, **kwargs: SimpleNamespace(stdout=f"{header_samples}\n")
    )
    args = build_parser().parse_args(["audio", "Tape", "--dry-run"])
    args.hifi_file = str(hifi)

    audio.run_hifi_decode(args, "hifi-decode", tmp_path / "out.flac")

    assert ("--raw_format s8 - " in capsys.readouterr().err) is piped


def _noise_decode_setup(tmp_path, monkeypatch, extra_args=()):
    """process_hifi() over a tape whose decode reports a noise-only peak gain."""
    (tmp_path / "Tape-hifi.flac").touch()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    decoded = out_dir / "Tape-hifi.flac"

    def fake_decode(args, hifi_decode_bin, out):
        out.touch()  # hifi-decode always writes its output, signal or not
        return 1.5

    monkeypatch.setattr(audio, "run_hifi_decode", fake_decode)
    args = build_parser().parse_args(
        ["audio", str(tmp_path / "Tape"), "--output", str(out_dir), *extra_args]
    )
    args.hifi_file = str(tmp_path / "Tape-hifi.flac")
    paths = {
        "tbc_json": out_dir / "Tape-video.tbc.json",
        "hifi_decoded": decoded,
        "hifi_aligned": out_dir / "Tape-hifi.aligned.flac",
    }
    return process_hifi(args, "hifi-decode", paths), decoded


def test_empty_hifi_is_kept_and_warns(tmp_path, monkeypatch):
    warning, decoded = _noise_decode_setup(tmp_path, monkeypatch)
    assert decoded.is_file()  # noise-only decode kept for inspection
    assert "No HiFi signal detected" in warning
    assert "--delete-empty-tracks" in warning


def test_empty_hifi_deleted_with_flag(tmp_path, monkeypatch):
    warning, decoded = _noise_decode_setup(tmp_path, monkeypatch, ["--delete-empty-tracks"])
    assert not decoded.exists()
    assert "deleted" in warning


def test_hifi_output_overwrite_guard(tmp_path):
    # Regression: with input dir == output dir, hifi-decode would write over its own
    # RF input and the intermediate cleanup would then delete the original capture.
    (tmp_path / "Tape-video.tbc.json").touch()
    (tmp_path / "Tape-hifi.flac").touch()

    args = build_parser().parse_args(["audio", str(tmp_path / "Tape"), "--output", str(tmp_path)])
    with pytest.raises(ToolError, match="overwrite its RF input"):
        args.func(args)
