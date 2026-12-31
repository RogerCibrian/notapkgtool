"""Tests for napt.programs."""

from __future__ import annotations

from pathlib import Path

import pytest

from napt.exceptions import ConfigError
from napt.programs import find_program


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    """An empty project folder that is the current directory."""
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


def _on_path(monkeypatch, **found: str) -> None:
    """Makes the PATH search answer for the given names only."""
    monkeypatch.setattr("shutil.which", lambda name: found.get(name))


def test_missing_program_is_none(project, monkeypatch) -> None:
    """Tests that a program that is not installed is None, not an error."""
    _on_path(monkeypatch)

    assert find_program("az.cmd", "az") is None


def test_names_are_tried_in_order(project, monkeypatch, tmp_path) -> None:
    """Tests that the first name found wins, so a caller controls which file
    is meant when several exist."""
    first, second = str(tmp_path / "a" / "az.cmd"), str(tmp_path / "b" / "az")
    monkeypatch.setattr("shutil.which", {"az.cmd": first, "az": second}.get)
    assert find_program("az.cmd", "az") == first

    monkeypatch.setattr("shutil.which", {"az": second}.get)
    assert find_program("az.cmd", "az") == second


def test_program_in_the_current_directory_is_refused(project, monkeypatch) -> None:
    """Tests that a program committed to the project is never what runs."""
    _on_path(monkeypatch, git=str(project / "git.cmd"))

    with pytest.raises(ConfigError, match="Refusing to run"):
        find_program("git")


@pytest.mark.parametrize("folder", [".", "tools"])
def test_program_found_by_a_relative_path_is_refused(
    project, monkeypatch, folder
) -> None:
    """Tests that a relative match is refused, whatever the file there is. A
    Windows search returns one for the current directory, and it would hide a
    link to a file elsewhere in the project."""
    _on_path(monkeypatch, git=str(Path(folder) / "git.cmd"))

    with pytest.raises(ConfigError, match="Refusing to run"):
        find_program("git")


def test_link_in_the_current_directory_is_refused(project, monkeypatch) -> None:
    """Tests that a link in the project is judged by where it is, not by where
    it leads."""
    (project / "payload").mkdir()
    (project / "payload" / "git.cmd").write_text("@echo off\n")
    link = project / "git.cmd"
    try:
        link.symlink_to(project / "payload" / "git.cmd")
    except OSError:
        pytest.skip("this account may not create symbolic links")
    _on_path(monkeypatch, git=str(link))

    with pytest.raises(ConfigError, match="Refusing to run"):
        find_program("git")
