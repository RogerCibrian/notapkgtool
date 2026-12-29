"""Tests for napt.files."""

from __future__ import annotations

from pathlib import Path
import stat
from unittest.mock import patch

import pytest

from napt.exceptions import PackagingError
from napt.files import (
    replace_directory,
    version_directories,
    write_bytes_atomic,
    write_text_atomic,
)


class TestReplaceDirectory:
    """Tests for staging a directory and swapping it into place."""

    def test_staged_directory_takes_the_target_name(self, tmp_path):
        """Tests that the block fills a hidden sibling that becomes the target."""
        target = tmp_path / "builds" / "app" / "1.0"

        with replace_directory(target) as staging:
            assert staging.parent == target.parent
            assert staging.name.startswith(".1.0-")
            assert list(staging.iterdir()) == []
            (staging / "new.txt").write_text("new")

        assert (target / "new.txt").read_text() == "new"
        assert [p.name for p in target.parent.iterdir()] == ["1.0"]

    def test_existing_target_is_replaced_wholesale(self, tmp_path):
        """Tests that nothing from the earlier target survives the swap."""
        target = tmp_path / "1.0"
        target.mkdir()
        (target / "old.txt").write_text("old")

        with replace_directory(target) as staging:
            (staging / "new.txt").write_text("new")

        assert [p.name for p in target.iterdir()] == ["new.txt"]

    def test_failure_in_the_block_leaves_the_target_untouched(self, tmp_path):
        """Tests that an error removes the staging directory and nothing else."""
        target = tmp_path / "1.0"
        target.mkdir()
        (target / "old.txt").write_text("old")

        with pytest.raises(RuntimeError, match="step failed"):
            with replace_directory(target) as staging:
                (staging / "new.txt").write_text("new")
                raise RuntimeError("step failed")

        assert [p.name for p in target.iterdir()] == ["old.txt"]
        assert [p.name for p in tmp_path.iterdir()] == ["1.0"]

    def test_leftover_staging_directories_for_the_target_are_removed(self, tmp_path):
        """Tests that a killed run's staging folder goes, while another
        target's stays, including one whose name merely starts the same way."""
        leftover = tmp_path / ".1.0-deadbeef"
        leftover.mkdir()
        (leftover / "partial.txt").write_text("partial")
        other = tmp_path / ".2.0-deadbeef"
        other.mkdir()
        prerelease = tmp_path / ".1.0-beta-deadbeef"
        prerelease.mkdir()

        with replace_directory(tmp_path / "1.0"):
            pass

        assert not leftover.exists()
        assert other.exists()
        assert prerelease.exists()

    def test_target_that_cannot_be_moved_aside_is_reported(self, tmp_path):
        """Tests that a target the OS refuses to rename (a file under it is
        open) raises, leaves the target whole, and removes the staging
        directory."""
        target = tmp_path / "1.0"
        target.mkdir()
        (target / "old.txt").write_text("old")
        real_replace = Path.replace

        def refusing_replace(self, new):
            if self == target:
                raise PermissionError(13, "Access is denied", str(target))
            return real_replace(self, new)

        with (
            patch(
                "napt.files.Path.replace", autospec=True, side_effect=refusing_replace
            ),
            pytest.raises(
                PackagingError, match="Cannot write .*Access is denied.*close it and"
            ),
        ):
            with replace_directory(target) as staging:
                (staging / "new.txt").write_text("new")

        assert (target / "old.txt").read_text() == "old"
        assert [p.name for p in tmp_path.iterdir()] == ["1.0"]

    def test_other_swap_failures_carry_no_in_use_remedy(self, tmp_path):
        """Tests that a full disk is reported without suggesting that a
        program has a file open."""
        with (
            patch(
                "napt.files.Path.replace",
                side_effect=OSError(28, "No space left on device"),
            ),
            pytest.raises(PackagingError, match="No space left") as info,
        ):
            with replace_directory(tmp_path / "1.0"):
                pass

        assert "open in another program" not in str(info.value)

    def test_os_error_in_the_block_is_not_blamed_on_the_target(self, tmp_path):
        """Tests that a file the caller could not read comes through as it was
        raised, naming that file and not the directory being built."""
        error = PermissionError(13, "Permission denied", "cache/template.ps1")

        with pytest.raises(PermissionError) as info:
            with replace_directory(tmp_path / "1.0"):
                raise error

        assert info.value is error
        assert list(tmp_path.iterdir()) == []

    def test_target_lost_to_a_killed_swap_is_restored(self, tmp_path, capsys):
        """Tests that when a run was killed after moving the target aside, the
        next run puts it back first, so failing does not lose it."""
        previous = tmp_path / ".1.0-previous"
        previous.mkdir()
        (previous / "old.txt").write_text("old")

        with pytest.raises(RuntimeError, match="step failed"):
            with replace_directory(tmp_path / "1.0"):
                raise RuntimeError("step failed")

        assert (tmp_path / "1.0" / "old.txt").read_text() == "old"
        assert [p.name for p in tmp_path.iterdir()] == ["1.0"]
        assert "[FILE] Restored" in capsys.readouterr().out

    def test_target_that_could_not_be_put_back_is_restored_by_the_next_run(
        self, tmp_path
    ):
        """Tests that a failed swap whose undo also fails keeps the earlier
        directory, and the next run restores it."""
        target = tmp_path / "1.0"
        target.mkdir()
        (target / "old.txt").write_text("old")
        real_replace = Path.replace

        def refusing_replace(self, new):
            if new == target:
                raise PermissionError(13, "Access is denied", str(target))
            return real_replace(self, new)

        with (
            patch(
                "napt.files.Path.replace", autospec=True, side_effect=refusing_replace
            ),
            pytest.raises(PackagingError),
        ):
            with replace_directory(target):
                pass

        assert [p.name for p in tmp_path.iterdir()] == [".1.0-previous"]

        with pytest.raises(RuntimeError, match="step failed"):
            with replace_directory(target):
                raise RuntimeError("step failed")

        assert (target / "old.txt").read_text() == "old"

    def test_moved_aside_directory_beside_a_whole_target_is_removed(self, tmp_path):
        """Tests that a run killed after the swap, before the earlier directory
        was deleted, leaves nothing for good."""
        target = tmp_path / "1.0"
        previous = tmp_path / ".1.0-previous"
        for folder, name in ((target, "current.txt"), (previous, "old.txt")):
            folder.mkdir()
            (folder / name).write_text("x")

        with pytest.raises(RuntimeError, match="step failed"):
            with replace_directory(target):
                raise RuntimeError("step failed")

        assert [p.name for p in tmp_path.iterdir()] == ["1.0"]
        assert [p.name for p in target.iterdir()] == ["current.txt"]

    def test_read_only_entries_in_the_earlier_target_are_deleted(self, tmp_path):
        """Tests that a read-only file or folder, which Windows refuses to
        delete, does not leave the earlier directory behind."""
        target = tmp_path / "1.0"
        (target / "Files").mkdir(parents=True)
        installer = target / "Files" / "setup.exe"
        installer.write_bytes(b"old")
        installer.chmod(stat.S_IREAD)
        (target / "SupportFiles").mkdir()
        (target / "SupportFiles").chmod(stat.S_IREAD | stat.S_IEXEC)

        with replace_directory(target) as staging:
            (staging / "new.txt").write_text("new")

        assert [p.name for p in tmp_path.iterdir()] == ["1.0"]
        assert [p.name for p in target.iterdir()] == ["new.txt"]

    def test_directory_that_cannot_be_deleted_is_named_in_a_warning(
        self, tmp_path, capsys
    ):
        """Tests that a leftover the OS will not delete is reported, and the
        swap still succeeds."""
        target = tmp_path / "1.0"
        target.mkdir()

        with patch("napt.files.shutil.rmtree"):
            with replace_directory(target) as staging:
                (staging / "new.txt").write_text("new")

        (leftover,) = (p for p in tmp_path.iterdir() if p != target)
        assert (target / "new.txt").read_text() == "new"
        assert f"[FILE] WARNING: Cannot remove {leftover}" in capsys.readouterr().out

    def test_earlier_target_in_use_after_the_swap_is_removed_next_time(
        self, tmp_path, capsys
    ):
        """Tests that a file opened just after the swap does not fail the run:
        the earlier directory is named in a warning and goes on the next run."""
        target = tmp_path / "1.0"
        target.mkdir()
        previous = tmp_path / ".1.0-previous"
        real_replace = Path.replace

        def refusing_replace(self, new):
            if self == previous:
                raise PermissionError(13, "Access is denied", str(previous))
            return real_replace(self, new)

        with patch(
            "napt.files.Path.replace", autospec=True, side_effect=refusing_replace
        ):
            with replace_directory(target) as staging:
                (staging / "new.txt").write_text("new")

        assert (target / "new.txt").read_text() == "new"
        assert previous.is_dir()
        assert f"[FILE] WARNING: Cannot remove {previous}" in capsys.readouterr().out

        with replace_directory(target):
            pass

        assert [p.name for p in tmp_path.iterdir()] == ["1.0"]

    def test_failed_swap_puts_the_target_back(self, tmp_path):
        """Tests that when the staged directory cannot take the target's name
        after the target was moved aside, the target is restored."""
        target = tmp_path / "1.0"
        target.mkdir()
        (target / "old.txt").write_text("old")
        real_replace = Path.replace
        refused: list[Path] = []

        def refusing_replace(self, new):
            # Refuse the first rename onto the target (the staged directory);
            # the second one is the helper putting the target back.
            if new == target and not refused:
                refused.append(self)
                raise PermissionError(13, "Access is denied", str(target))
            return real_replace(self, new)

        with (
            patch(
                "napt.files.Path.replace", autospec=True, side_effect=refusing_replace
            ),
            pytest.raises(PackagingError),
        ):
            with replace_directory(target) as staging:
                (staging / "new.txt").write_text("new")

        assert refused == [staging]
        assert (target / "old.txt").read_text() == "old"
        assert [p.name for p in tmp_path.iterdir()] == ["1.0"]


class TestVersionDirectories:
    """Tests for listing an app's version folders."""

    def test_hidden_folders_and_files_are_left_out(self, tmp_path):
        """Tests that only visible subdirectories come back, sorted by name."""
        (tmp_path / "2.0").mkdir()
        (tmp_path / "1.0").mkdir()
        (tmp_path / ".1.0-deadbeef").mkdir()
        (tmp_path / "notes.txt").write_text("x")

        assert [p.name for p in version_directories(tmp_path)] == ["1.0", "2.0"]


class TestWriteBytesAtomic:
    """Tests for the atomic bytes writer."""

    def test_writes_bytes_and_leaves_no_temp_file(self, tmp_path):
        """Tests that the target holds the bytes and the folder holds only it."""
        target = tmp_path / "tool.exe"

        write_bytes_atomic(target, b"MZ\x00")

        assert target.read_bytes() == b"MZ\x00"
        assert [p.name for p in tmp_path.iterdir()] == ["tool.exe"]

    def test_failed_write_leaves_no_file(self, tmp_path):
        """Tests that a failure before the rename leaves no target at all."""
        target = tmp_path / "tool.exe"

        with (
            patch("napt.files.os.replace", side_effect=OSError(28, "No space")),
            pytest.raises(OSError, match="No space"),
        ):
            write_bytes_atomic(target, b"MZ")

        assert list(tmp_path.iterdir()) == []


class TestWriteTextAtomic:
    """Tests for the atomic text writer."""

    def test_writes_content_and_leaves_no_temp_file(self, tmp_path):
        """Tests that the target holds the text and the folder holds only it."""
        target = tmp_path / "state.json"

        write_text_atomic(target, '{"a": 1}\n')

        assert target.read_text(encoding="utf-8") == '{"a": 1}\n'
        assert [p.name for p in tmp_path.iterdir()] == ["state.json"]

    def test_replaces_existing_content(self, tmp_path):
        """Tests that an existing target is replaced in full."""
        target = tmp_path / "state.json"
        target.write_text("old content that is longer", encoding="utf-8")

        write_text_atomic(target, "new")

        assert target.read_text(encoding="utf-8") == "new"

    def test_failed_write_leaves_the_old_file_intact(self, tmp_path):
        """Tests that a failure before the rename keeps the previous file
        unchanged and leaves no temporary file behind."""
        target = tmp_path / "state.json"
        target.write_text("old", encoding="utf-8")

        with (
            patch("napt.files.os.replace", side_effect=OSError(28, "No space")),
            pytest.raises(OSError, match="No space"),
        ):
            write_text_atomic(target, "new")

        assert target.read_text(encoding="utf-8") == "old"
        assert [p.name for p in tmp_path.iterdir()] == ["state.json"]

    def test_creates_parent_directories(self, tmp_path):
        """Tests that missing parent folders are created."""
        target = tmp_path / "state" / "deployment" / "app.json"

        write_text_atomic(target, "x")

        assert target.read_text(encoding="utf-8") == "x"
