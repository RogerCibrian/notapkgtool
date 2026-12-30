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

"""Names of the Windows releases Intune accepts as an app's minimum.

A recipe names every release the same way, such as ``Windows10_1809`` or
``Windows11_24H2``. Intune does so only from Windows 10 21H2 on; it knows the
older ones by the bare release, and 20H2 as ``2H20``. Validation and upload
share the table here, which loads no Graph or Azure library.
"""

from __future__ import annotations

# Recipe name to Intune name. Graph's schema types the property as plain text
# and Microsoft's documentation gives one example, so this list comes from
# creating an app with each value in a test tenant. Intune answers any other
# name, Windows10_1809 included, with "Unknown MinimumSupportedWindowsRelease".
# Add a release only once Intune accepts it, and list it in
# docs/recipe-reference.md too. 25H2 was still refused.
INTUNE_RELEASE_NAMES: dict[str, str] = {
    "Windows10_1607": "1607",
    "Windows10_1703": "1703",
    "Windows10_1709": "1709",
    "Windows10_1803": "1803",
    "Windows10_1809": "1809",
    "Windows10_1903": "1903",
    "Windows10_1909": "1909",
    "Windows10_2004": "2004",
    "Windows10_20H2": "2H20",
    "Windows10_21H1": "21H1",
    "Windows10_21H2": "Windows10_21H2",
    "Windows10_22H2": "Windows10_22H2",
    "Windows11_21H2": "Windows11_21H2",
    "Windows11_22H2": "Windows11_22H2",
    "Windows11_23H2": "Windows11_23H2",
    "Windows11_24H2": "Windows11_24H2",
}


def to_intune_name(release: str) -> str:
    """Translates a recipe's Windows release to Intune's name for it.

    Args:
        release: Release as a recipe names it, such as ``Windows10_1809``.

    Returns:
        Intune's name, or the release unchanged when it is not in the table:
        Intune may have added it since.
    """
    return INTUNE_RELEASE_NAMES.get(release, release)


def recipe_names_for(text: str) -> list[str]:
    """Finds the releases a bare or Intune-style name could mean.

    Args:
        text: A name without its Windows version (``22H2``) or in Intune's
            spelling (``2H20``).

    Returns:
        The matching recipe names, empty when there are none.
    """
    return [
        recipe_name
        for recipe_name, intune_name in INTUNE_RELEASE_NAMES.items()
        if text in (intune_name, recipe_name.partition("_")[2])
    ]
