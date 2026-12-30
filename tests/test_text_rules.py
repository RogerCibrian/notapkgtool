"""Tests for the writing rules that apply to every file in the repository."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

EM_DASH = "\u2014"  # em dash
EN_DASH = "\u2013"  # en dash

# Generated from package metadata on PyPI, so its text is not ours to fix.
GENERATED = {"poetry.lock"}


def _repository_files() -> list[Path]:
    """Lists the files git tracks, plus new ones it does not ignore."""
    try:
        listing = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as err:
        pytest.skip(f"Needs a git checkout: {err}")
    names = set(listing.stdout.decode("utf-8").split("\0")) - GENERATED - {""}
    # A file deleted but not yet committed is still listed.
    return [path for name in sorted(names) if (path := REPO_ROOT / name).is_file()]


def _lines_with_a_dash(path: Path) -> list[int]:
    """Lists the line numbers in a text file that hold an em or en dash."""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return []  # Not a text file.
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if EM_DASH in line or EN_DASH in line
    ]


def test_dash_search_finds_both_dashes(tmp_path):
    """Tests that a line with either dash is reported and a hyphen is not."""
    sample = tmp_path / "sample.md"
    sample.write_text(
        f"plain - hyphen\nan em{EM_DASH}dash\nclean\n1{EN_DASH}2\n", encoding="utf-8"
    )

    assert _lines_with_a_dash(sample) == [2, 4]


def test_no_file_contains_an_em_or_en_dash():
    """Tests that no file in the repository contains an em or en dash."""
    files = _repository_files()
    assert Path(__file__).resolve() in files

    offenders = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{number}"
        for path in files
        for number in _lines_with_a_dash(path)
    ]

    assert not offenders, "Rewrite these lines without the dash: " + ", ".join(
        offenders
    )
