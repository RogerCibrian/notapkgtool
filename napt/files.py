# Copyright 2025 Roger Cibrian
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Filesystem helpers for writing files and directories in one step.

Deployment state, promotion plan files, and the download sidecar are read
back by later runs and, in a GitOps setup, committed to git. They are
written through one helper that lands the file in a single rename, so a
write that fails part-way (a full disk, a killed process) leaves the
previous file in place rather than a truncated one.

Build and package version directories get the same treatment at directory
level: a run fills a staging directory beside the final name and swaps it
in once complete, so the final name never holds a half-written result.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
from typing import Any

from napt.exceptions import PackagingError
from napt.logging import get_global_logger


@contextmanager
def replace_directory(target: Path) -> Iterator[Path]:
    """Fills a directory beside ``target`` and swaps it in when the block ends.

    Yields an empty staging directory in ``target``'s parent (created if
    missing), named ``.<name>-<random>``. When the block finishes, an
    existing ``target`` is moved aside as ``.<name>-previous``, the staging
    directory is renamed to ``target``, and the old one is deleted. Moving
    aside is one rename, which Windows refuses while a file inside is open
    elsewhere, so an earlier result is never left partially deleted: it
    stays whole, or the new one takes its place. An exception in the block
    removes the staging directory and propagates unchanged, leaving
    ``target`` as it was.

    What a killed run left behind for the same target is dealt with before
    the block starts: a directory moved aside with nothing in its place is
    put back, and every other leftover is deleted.

    Args:
        target: The directory to build and swap into place.

    Yields:
        The empty staging directory to fill.

    Raises:
        PackagingError: If the staging directory cannot be created, an
            existing ``target`` cannot be moved aside (a file inside it is
            open in another program, for example), or the rename fails. The
            staging directory is removed and ``target`` is left as it was.

    """
    previous = target.parent / f".{target.name}-previous"
    staging = _disposable_path(target)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _clear_leftovers(target, previous)
        staging.mkdir()
    except OSError as err:
        raise _swap_error(target, err) from err
    try:
        yield staging
        try:
            if target.exists():
                target.replace(previous)
            staging.replace(target)
        except OSError as err:
            raise _swap_error(target, err) from err
    except BaseException:
        if previous.exists() and not target.exists():
            # If this is refused too, the next run puts it back.
            with suppress(OSError):
                previous.replace(target)
        _remove_tree(staging)
        raise
    if previous.exists():
        try:
            _discard(target, previous)
        except OSError as err:
            _warn_not_removed(previous, str(err))


def _disposable_path(target: Path) -> Path:
    """Names a new hidden sibling of ``target`` that any later run may delete."""
    return target.parent / f".{target.name}-{secrets.token_hex(4)}"


def _clear_leftovers(target: Path, previous: Path) -> None:
    """Restores or deletes what a killed run left beside ``target``.

    Args:
        target: The directory about to be built.
        previous: Where a swap moves an existing ``target`` aside.

    Raises:
        OSError: If ``previous`` cannot be renamed, because a file inside it
            is open in another program, for example.
    """
    if previous.exists():
        if target.exists():
            _discard(target, previous)
        else:
            previous.replace(target)
            get_global_logger().info(
                "FILE", f"Restored {target}, left moved aside by an interrupted run"
            )
    # Exact shape only: with "-" allowed in names, ".1.0-" is also the start
    # of another target's ".1.0-beta-<hex>".
    disposable = re.compile(re.escape(f".{target.name}-") + r"[0-9a-f]{8}")
    for entry in target.parent.iterdir():
        if disposable.fullmatch(entry.name) and entry.is_dir():
            _remove_tree(entry)


def _discard(target: Path, previous: Path) -> None:
    """Deletes the directory a swap moved aside.

    It takes a disposable name first, so ``previous`` only ever names a
    whole directory and a delete that stops part-way is never restored.

    Args:
        target: The directory that replaced it.
        previous: The directory to delete.

    Raises:
        OSError: If ``previous`` cannot be renamed.
    """
    disposable = _disposable_path(target)
    previous.replace(disposable)
    _remove_tree(disposable)


def _remove_tree(folder: Path) -> None:
    """Deletes a directory, warning by name when something in it remains.

    Windows refuses to delete a read-only file or directory, and copying
    keeps that attribute, so it is cleared from whatever was refused and
    the delete is tried once more.

    Args:
        folder: The directory to delete.
    """

    def retry_writable(function: Callable[..., Any], path: str, _: Any) -> None:
        if function in (os.unlink, os.rmdir):
            with suppress(OSError):
                os.chmod(path, os.stat(path).st_mode | stat.S_IWRITE)
                function(path)

    # onerror rather than its replacement onexc, which needs Python 3.12.
    shutil.rmtree(folder, onerror=retry_writable)
    if folder.exists():
        _warn_not_removed(folder, "a file in it may be open in another program")


def _warn_not_removed(folder: Path, reason: str) -> None:
    """Warns that a hidden directory is still there."""
    get_global_logger().warning(
        "FILE",
        f"Cannot remove {folder} ({reason}). The next run for this version "
        "tries again; it is also safe to delete by hand.",
    )


def _swap_error(target: Path, err: OSError) -> PackagingError:
    """Describes a refused directory swap, with the usual remedy.

    Windows refuses to rename a directory while a file under it is open in
    another program, and reports that as a permission error; nothing else
    about the swap commonly fails that way.

    Args:
        target: The directory being built.
        err: The error the swap raised.

    Returns:
        The error to raise.
    """
    message = f"Cannot write {target}: {err}."
    if isinstance(err, PermissionError):
        message += (
            " If a file under it is open in another program, close it and run "
            "the command again."
        )
    return PackagingError(message)


def version_directories(parent: Path) -> list[Path]:
    """Lists the visible subdirectories of ``parent``, sorted by name.

    A hidden subdirectory (leading dot) is one
    [replace_directory][napt.files.replace_directory] is filling or has
    moved aside, so it is never a version and is left out.

    Args:
        parent: An app's builds or packages directory.

    Returns:
        The visible subdirectories, sorted by name.
    """
    return sorted(
        d for d in parent.iterdir() if d.is_dir() and not d.name.startswith(".")
    )


def write_text_atomic(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Writes text to a file so the file is never seen part-written.

    The text goes to a temporary file in the same directory, which is
    then renamed over the target. Parent directories are created.

    Args:
        path: Destination file.
        text: Content to write.
        encoding: Text encoding.

    Raises:
        OSError: If the directory cannot be created, the temporary file
            cannot be written, or the rename fails. The target is left as
            it was, and the temporary file is removed.

    """
    write_bytes_atomic(path, text.encode(encoding))


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Writes bytes to a file so the file is never seen part-written.

    The bytes go to a temporary file in the same directory, which is then
    renamed over the target. Parent directories are created.

    Args:
        path: Destination file.
        data: Content to write.

    Raises:
        OSError: If the directory cannot be created, the temporary file
            cannot be written, or the rename fails. The target is left as
            it was, and the temporary file is removed.

    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
