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

"""Locating the programs NAPT runs, such as git and the Azure CLI.

NAPT runs from the user's project folder, whose files can come from other
people through a pull request. On Windows a program search includes the
current directory, so a ``git.cmd`` committed there would be found before
the installed git.
"""

from __future__ import annotations

from pathlib import Path
import shutil

from napt.exceptions import ConfigError


def find_program(*names: str) -> str | None:
    """Locates a program on ``PATH``, never in the current directory.

    Args:
        names: File names to look for, in order of preference.

    Returns:
        The absolute path of the first one found, or ``None`` when none is
        installed.

    Raises:
        ConfigError: If the match is in the current directory, or was found
            through a relative path. A match there is refused rather than
            skipped, since it is either a mistake or an attack.
    """
    found = next((path for name in names if (path := shutil.which(name))), None)
    if found is None:
        return None
    # The folder is resolved, not the file: a link in the project counts as
    # being in the project, wherever it leads.
    folder = Path(found).parent
    if not folder.is_absolute() or folder.resolve() == Path.cwd().resolve():
        raise ConfigError(
            f"Refusing to run {found}: it is in the current directory, or on "
            "PATH through a relative path. Remove it or run napt from another "
            "directory."
        )
    return found
