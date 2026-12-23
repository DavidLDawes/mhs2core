"""Unit tests for operations.py's _read_program_file() - run_gcode_program(file=)'s
confinement to MHS_PROGRAM_DIR. Real files in pytest's tmp_path; no hardware.

The tool is agent-driven, so these are the tests that keep it from becoming a way to
read arbitrary files on the host.
"""

import os

import pytest

from mhs2core.operations import _read_program_file

MAX = 10_000


@pytest.fixture
def programs(tmp_path):
    root = tmp_path / "programs"
    root.mkdir()
    (root / "square.nc").write_text("G91\nG1 X1 F200\nG1 Y1\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "part.nc").write_text("G0 X0\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("not a program", encoding="utf-8")
    return root


def test_reads_a_file_in_the_root(programs):
    assert _read_program_file("square.nc", str(programs), MAX) == "G91\nG1 X1 F200\nG1 Y1\n"


def test_reads_a_file_in_a_subdirectory(programs):
    assert _read_program_file("sub/part.nc", str(programs), MAX) == "G0 X0\n"


def test_disabled_when_no_root_is_configured(programs):
    with pytest.raises(ValueError, match="MHS_PROGRAM_DIR"):
        _read_program_file("square.nc", None, MAX)


def test_rejects_dot_dot_escape(programs):
    with pytest.raises(ValueError, match="outside MHS_PROGRAM_DIR"):
        _read_program_file("../secret.txt", str(programs), MAX)


def test_rejects_an_absolute_path_elsewhere(programs, tmp_path):
    with pytest.raises(ValueError, match="outside MHS_PROGRAM_DIR"):
        _read_program_file(str(tmp_path / "secret.txt"), str(programs), MAX)


def test_rejects_a_symlink_pointing_out(programs, tmp_path):
    link = programs / "escape.nc"
    try:
        os.symlink(tmp_path / "secret.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks needs extra privileges on this platform")
    with pytest.raises(ValueError, match="outside MHS_PROGRAM_DIR"):
        _read_program_file("escape.nc", str(programs), MAX)


def test_missing_file(programs):
    with pytest.raises(ValueError, match="no such program file"):
        _read_program_file("nope.nc", str(programs), MAX)


def test_rejects_a_directory(programs):
    with pytest.raises(ValueError, match="not a regular file"):
        _read_program_file("sub", str(programs), MAX)


def test_rejects_an_oversized_file(programs):
    (programs / "big.nc").write_text("G1 X0\n" * 1000, encoding="utf-8")
    with pytest.raises(ValueError, match="over MHS_PROGRAM_MAX_BYTES"):
        _read_program_file("big.nc", str(programs), 100)


def test_rejects_non_text(programs):
    (programs / "blob.nc").write_bytes(b"\xff\xfe\x00binary")
    with pytest.raises(ValueError, match="not UTF-8"):
        _read_program_file("blob.nc", str(programs), MAX)
