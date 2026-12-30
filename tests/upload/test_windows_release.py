"""Tests for napt.upload.windows_release."""

from __future__ import annotations

from pathlib import Path
import re

from napt.upload.windows_release import INTUNE_RELEASE_NAMES

REFERENCE = Path(__file__).parents[2] / "docs" / "recipe-reference.md"


def test_docs_list_the_releases_in_the_table() -> None:
    """Tests that the recipe reference names exactly the releases NAPT knows
    Intune to accept, so adding one to the table cannot leave the docs behind."""
    text = REFERENCE.read_text(encoding="utf-8")
    section = text.split("### minimum_supported_windows_release\n")[1].split("\n### ")[
        0
    ]

    documented = {
        f"Windows{version}_{release}"
        for version, releases in re.findall(
            r"^- \*\*Windows (\d+):\*\*(.*?)(?=\n- |\n\n)", section, re.M | re.S
        )
        for release in re.findall(r"`([^`]+)`", releases)
    }

    assert documented == set(INTUNE_RELEASE_NAMES)
