"""Tests for napt.upload.manager."""

from __future__ import annotations

import base64
from contextlib import ExitStack
import copy
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from napt.config.defaults import DEFAULT_CONFIG
from napt.config.loader import _deep_merge_dicts
from napt.exceptions import ConfigError, NetworkError, PackagingError
from napt.state.deployment import (
    create_default_deployment_state,
    deployment_state_path,
    load_deployment_state,
    save_deployment_state,
)
from napt.upload.manager import _resolve_large_icon, upload_package
from tests.upload.conftest import make_package_dir


def _fake_config(
    app_id: str = "test-app",
    app_name: str = "Test App",
    build_types: str = "both",
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = _deep_merge_dicts(
        copy.deepcopy(DEFAULT_CONFIG),
        {
            "id": app_id,
            "name": app_name,
            "intune": {"build_types": build_types},
        },
    )
    if overrides:
        config = _deep_merge_dicts(config, overrides)
    return config


def _patch_graph(
    install_app_id: str = "intune-app-123",
    update_app_id: str = "intune-update-456",
) -> dict:
    """Return patch kwargs for Graph API calls supporting one or two app uploads."""
    return {
        "create_win32_app": [install_app_id, update_app_id],
        "create_content_version": ["cv-1", "cv-2"],
        "create_content_version_file": [
            ("file-1", "https://sas1.example.com"),
            ("file-2", "https://sas2.example.com"),
        ],
    }


def test_upload_package_both_creates_two_apps(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that build_types 'both' creates install and update app entries."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path)

    recipe_path = tmp_path / "recipes" / "Vendor" / "test-app.yaml"
    recipe_path.parent.mkdir(parents=True)
    recipe_path.touch()

    patches = _patch_graph()

    with (
        patch(
            "napt.upload.manager.load_effective_config",
            return_value=_fake_config(build_types="both"),
        ),
        patch("napt.upload.manager.get_access_token", return_value="fake-token"),
        patch("napt.upload.manager.parse_intunewin", return_value=fake_metadata),
        patch("napt.upload.manager.list_mobile_apps", return_value=[]),
        patch(
            "napt.upload.manager.extract_encrypted_payload",
            return_value=tmp_path / "payload",
        ),
        patch(
            "napt.upload.manager.create_win32_app",
            side_effect=patches["create_win32_app"],
        ),
        patch(
            "napt.upload.manager.create_content_version",
            side_effect=patches["create_content_version"],
        ),
        patch(
            "napt.upload.manager.create_content_version_file",
            side_effect=patches["create_content_version_file"],
        ),
        patch("napt.upload.manager.upload_to_azure_blob"),
        patch("napt.upload.manager.commit_content_version_file"),
        patch("napt.upload.manager.commit_content_version"),
    ):
        result = upload_package(recipe_path)

    assert result.intune_app_id == "intune-app-123"
    assert result.intune_update_app_id == "intune-update-456"
    assert result.app_id == "test-app"
    assert result.app_name == "Test App"
    assert result.version == "1.0.0"


def test_upload_package_app_only_creates_one_app(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that build_types 'app_only' creates only the install app entry."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, build_types="app_only")

    recipe_path = tmp_path / "recipes" / "Vendor" / "test-app.yaml"
    recipe_path.parent.mkdir(parents=True)
    recipe_path.touch()

    with (
        patch(
            "napt.upload.manager.load_effective_config",
            return_value=_fake_config(build_types="app_only"),
        ),
        patch("napt.upload.manager.get_access_token", return_value="fake-token"),
        patch("napt.upload.manager.parse_intunewin", return_value=fake_metadata),
        patch("napt.upload.manager.list_mobile_apps", return_value=[]),
        patch(
            "napt.upload.manager.extract_encrypted_payload",
            return_value=tmp_path / "payload",
        ),
        patch("napt.upload.manager.create_win32_app", return_value="intune-app-123"),
        patch("napt.upload.manager.create_content_version", return_value="cv-1"),
        patch(
            "napt.upload.manager.create_content_version_file",
            return_value=("file-1", "https://sas.example.com"),
        ),
        patch("napt.upload.manager.upload_to_azure_blob"),
        patch("napt.upload.manager.commit_content_version_file"),
        patch("napt.upload.manager.commit_content_version"),
    ):
        result = upload_package(recipe_path)

    assert result.intune_app_id == "intune-app-123"
    assert result.intune_update_app_id is None


def test_upload_package_update_only_creates_one_app(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that build_types 'update_only' creates only the update app entry."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, build_types="update_only")

    recipe_path = tmp_path / "recipes" / "Vendor" / "test-app.yaml"
    recipe_path.parent.mkdir(parents=True)
    recipe_path.touch()

    with (
        patch(
            "napt.upload.manager.load_effective_config",
            return_value=_fake_config(build_types="update_only"),
        ),
        patch("napt.upload.manager.get_access_token", return_value="fake-token"),
        patch("napt.upload.manager.parse_intunewin", return_value=fake_metadata),
        patch("napt.upload.manager.list_mobile_apps", return_value=[]),
        patch(
            "napt.upload.manager.extract_encrypted_payload",
            return_value=tmp_path / "payload",
        ),
        patch("napt.upload.manager.create_win32_app", return_value="intune-update-456"),
        patch("napt.upload.manager.create_content_version", return_value="cv-1"),
        patch(
            "napt.upload.manager.create_content_version_file",
            return_value=("file-1", "https://sas.example.com"),
        ),
        patch("napt.upload.manager.upload_to_azure_blob"),
        patch("napt.upload.manager.commit_content_version_file"),
        patch("napt.upload.manager.commit_content_version"),
    ):
        result = upload_package(recipe_path)

    assert result.intune_app_id is None
    assert result.intune_update_app_id == "intune-update-456"


def test_upload_package_propagates_network_error(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a NetworkError from the Graph API propagates out of upload_package."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, build_types="app_only")

    recipe_path = tmp_path / "recipes" / "Vendor" / "test-app.yaml"
    recipe_path.parent.mkdir(parents=True)
    recipe_path.touch()

    with (
        patch(
            "napt.upload.manager.load_effective_config",
            return_value=_fake_config(build_types="app_only"),
        ),
        patch("napt.upload.manager.get_access_token", return_value="fake-token"),
        patch("napt.upload.manager.parse_intunewin", return_value=fake_metadata),
        patch("napt.upload.manager.list_mobile_apps", return_value=[]),
        patch(
            "napt.upload.manager.create_win32_app",
            side_effect=NetworkError("Graph API down"),
        ),
    ):
        with pytest.raises(NetworkError, match="Graph API down"):
            upload_package(recipe_path)


def test_upload_package_honors_directories_package(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that upload reads from directories.package, not a fixed packages/."""
    monkeypatch.chdir(tmp_path)
    # -> artifacts/packages/test-app/1.0.0
    make_package_dir(tmp_path / "artifacts", build_types="app_only")

    recipe_path = tmp_path / "recipes" / "Vendor" / "test-app.yaml"
    recipe_path.parent.mkdir(parents=True)
    recipe_path.touch()

    patches = _patch_graph()
    config = _fake_config(
        build_types="app_only",
        overrides={"directories": {"package": "artifacts/packages"}},
    )

    with (
        patch("napt.upload.manager.load_effective_config", return_value=config),
        patch("napt.upload.manager.get_access_token", return_value="fake-token"),
        patch("napt.upload.manager.parse_intunewin", return_value=fake_metadata),
        patch("napt.upload.manager.list_mobile_apps", return_value=[]),
        patch(
            "napt.upload.manager.extract_encrypted_payload",
            return_value=tmp_path / "payload",
        ),
        patch(
            "napt.upload.manager.create_win32_app",
            side_effect=patches["create_win32_app"],
        ),
        patch(
            "napt.upload.manager.create_content_version",
            side_effect=patches["create_content_version"],
        ),
        patch(
            "napt.upload.manager.create_content_version_file",
            side_effect=patches["create_content_version_file"],
        ),
        patch("napt.upload.manager.upload_to_azure_blob"),
        patch("napt.upload.manager.commit_content_version_file"),
        patch("napt.upload.manager.commit_content_version"),
    ):
        result = upload_package(recipe_path)

    assert (
        Path(result.package_path)
        .resolve()
        .is_relative_to((tmp_path / "artifacts").resolve())
    )


class TestResolveLargeIcon:
    """Tests for _resolve_large_icon resolution order."""

    def test_logo_path_png(self, tmp_path, monkeypatch):
        """Tests that an existing logo_path PNG wins with the right MIME."""
        monkeypatch.chdir(tmp_path)
        logo = tmp_path / "logo.png"
        logo.write_bytes(b"png data")
        config = _fake_config()
        config["intune"]["logo_path"] = str(logo)

        result = _resolve_large_icon(config)

        assert result == {
            "type": "image/png",
            "value": base64.b64encode(b"png data").decode(),
        }

    def test_logo_path_jpg_mime(self, tmp_path, monkeypatch):
        """Tests that a .jpg logo_path gets the image/jpeg MIME type."""
        monkeypatch.chdir(tmp_path)
        logo = tmp_path / "logo.jpg"
        logo.write_bytes(b"jpg data")
        config = _fake_config()
        config["intune"]["logo_path"] = str(logo)

        result = _resolve_large_icon(config)

        assert result is not None
        assert result["type"] == "image/jpeg"

    def test_missing_logo_path_falls_back_to_extracted(
        self, tmp_path, monkeypatch, capsys
    ):
        """Tests that a missing logo_path falls back to the extracted icon."""
        monkeypatch.chdir(tmp_path)
        icon_path = tmp_path / "icons" / "test-app.png"
        icon_path.parent.mkdir(parents=True)
        icon_path.write_bytes(b"extracted png")
        config = _fake_config()
        config["intune"]["logo_path"] = str(tmp_path / "nope.png")

        result = _resolve_large_icon(config)

        assert result == {
            "type": "image/png",
            "value": base64.b64encode(b"extracted png").decode(),
        }
        assert "Logo file not found" in capsys.readouterr().out

    def test_unsupported_logo_type_falls_back(self, tmp_path, monkeypatch, capsys):
        """Tests that an unsupported logo_path file type warns and falls back."""
        monkeypatch.chdir(tmp_path)
        logo = tmp_path / "logo.gif"
        logo.write_bytes(b"gif data")
        icon_path = tmp_path / "icons" / "test-app.png"
        icon_path.parent.mkdir(parents=True)
        icon_path.write_bytes(b"extracted png")
        config = _fake_config()
        config["intune"]["logo_path"] = str(logo)

        result = _resolve_large_icon(config)

        assert result is not None
        assert result["type"] == "image/png"
        assert "Unsupported logo file type" in capsys.readouterr().out

    def test_extracted_icon_used_when_no_logo_path(self, tmp_path, monkeypatch):
        """Tests that the extracted icon is used when logo_path is unset."""
        monkeypatch.chdir(tmp_path)
        icon_path = tmp_path / "icons" / "test-app.png"
        icon_path.parent.mkdir(parents=True)
        icon_path.write_bytes(b"extracted png")

        result = _resolve_large_icon(_fake_config())

        assert result == {
            "type": "image/png",
            "value": base64.b64encode(b"extracted png").decode(),
        }

    def test_no_icon_warns_and_returns_none(self, tmp_path, monkeypatch, capsys):
        """Tests that no available icon warns once with actionable remedies."""
        monkeypatch.chdir(tmp_path)

        result = _resolve_large_icon(_fake_config())

        output = capsys.readouterr().out
        assert result is None
        assert "No app icon found for 'test-app'" in output
        assert "napt build" in output
        assert "intune.logo_path" in output

    def test_broken_logo_path_without_extracted_icon_warns_accurately(
        self, tmp_path, monkeypatch, capsys
    ):
        """Tests that a broken logo_path with no extracted icon says so."""
        monkeypatch.chdir(tmp_path)
        config = _fake_config()
        config["intune"]["logo_path"] = str(tmp_path / "nope.png")

        result = _resolve_large_icon(config)

        output = capsys.readouterr().out
        assert result is None
        assert "Logo file not found" in output
        assert "will have no logo" in output
        assert "fix intune.logo_path" in output
        # No misleading fallback claim and no duplicate generic warning
        assert "Falling back" not in output
        assert "No app icon found" not in output

    def test_oversized_logo_path_warns_and_skips(self, tmp_path, monkeypatch, capsys):
        """Tests that a logo_path file over the size limit is skipped."""
        from napt.graph.intune import MAX_ICON_BYTES

        monkeypatch.chdir(tmp_path)
        logo = tmp_path / "logo.png"
        logo.write_bytes(b"x" * (MAX_ICON_BYTES + 1))
        config = _fake_config()
        config["intune"]["logo_path"] = str(logo)

        result = _resolve_large_icon(config)

        output = capsys.readouterr().out
        assert result is None
        assert "icon size limit" in output

    def test_oversized_extracted_icon_warns_and_returns_none(
        self, tmp_path, monkeypatch, capsys
    ):
        """Tests that an oversized curated icon warns instead of uploading."""
        from napt.graph.intune import MAX_ICON_BYTES

        monkeypatch.chdir(tmp_path)
        icon_path = tmp_path / "icons" / "test-app.png"
        icon_path.parent.mkdir(parents=True)
        icon_path.write_bytes(b"x" * (MAX_ICON_BYTES + 1))

        result = _resolve_large_icon(_fake_config())

        output = capsys.readouterr().out
        assert result is None
        assert "icon size limit" in output

    def test_unreadable_extracted_icon_warns_and_returns_none(
        self, tmp_path, monkeypatch, capsys
    ):
        """Tests that an unreadable icon file warns instead of crashing."""
        monkeypatch.chdir(tmp_path)
        # A directory at the icon path passes exists() but fails read_bytes()
        (tmp_path / "icons" / "test-app.png").mkdir(parents=True)

        result = _resolve_large_icon(_fake_config())

        output = capsys.readouterr().out
        assert result is None
        assert "Could not read icon file" in output


def test_upload_package_both_shares_icon_across_entries(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that both app entries get the same largeIcon payload."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path)
    icon_path = tmp_path / "icons" / "test-app.png"
    icon_path.parent.mkdir(parents=True)
    icon_path.write_bytes(b"extracted png")

    recipe_path = tmp_path / "recipes" / "Vendor" / "test-app.yaml"
    recipe_path.parent.mkdir(parents=True)
    recipe_path.touch()

    patches = _patch_graph()
    create_app_mock = MagicMock(side_effect=patches["create_win32_app"])

    with (
        patch(
            "napt.upload.manager.load_effective_config",
            return_value=_fake_config(build_types="both"),
        ),
        patch("napt.upload.manager.get_access_token", return_value="fake-token"),
        patch("napt.upload.manager.parse_intunewin", return_value=fake_metadata),
        patch("napt.upload.manager.list_mobile_apps", return_value=[]),
        patch(
            "napt.upload.manager.extract_encrypted_payload",
            return_value=tmp_path / "payload",
        ),
        patch("napt.upload.manager.create_win32_app", create_app_mock),
        patch(
            "napt.upload.manager.create_content_version",
            side_effect=patches["create_content_version"],
        ),
        patch(
            "napt.upload.manager.create_content_version_file",
            side_effect=patches["create_content_version_file"],
        ),
        patch("napt.upload.manager.upload_to_azure_blob"),
        patch("napt.upload.manager.commit_content_version_file"),
        patch("napt.upload.manager.commit_content_version"),
    ):
        upload_package(recipe_path)

    expected_icon = {
        "type": "image/png",
        "value": base64.b64encode(b"extracted png").decode(),
    }
    assert create_app_mock.call_count == 2
    for call in create_app_mock.call_args_list:
        payload = call.args[1]
        assert payload["largeIcon"] == expected_icon


# =============================================================================
# Provenance stamp, hash gate, and deployment state recording
# =============================================================================


def _run_upload(
    tmp_path: Path,
    fake_metadata: Any,
    build_types: str = "both",
    existing_apps: list[dict[str, Any]] | None = None,
    full_app: dict[str, Any] | None = None,
    force: bool = False,
    config_overrides: dict[str, Any] | None = None,
    state_dir: Path | None = None,
    packages_dir: Path | None = None,
) -> tuple[Any, dict[str, MagicMock]]:
    """Run upload_package with all Graph calls mocked.

    Args:
        tmp_path: Test directory (cwd for the run).
        fake_metadata: IntunewinMetadata fixture value.
        build_types: build_types config value for the run.
        existing_apps: Return value for list_mobile_apps (default empty).
        full_app: Return value for get_mobile_app (used when a stamped
            app matches).
        force: Passed through to upload_package.
        config_overrides: Extra config merged over the fake defaults.
        state_dir: Passed through to upload_package.
        packages_dir: Passed through to upload_package.

    Returns:
        A tuple of (UploadResult, mocks) where mocks holds the
            "create_app", "create_cv", "update_app", and "delete_app"
            MagicMocks.

    """
    recipe_path = tmp_path / "recipes" / "Vendor" / "test-app.yaml"
    if not recipe_path.exists():
        recipe_path.parent.mkdir(parents=True)
        recipe_path.touch()

    patches = _patch_graph()
    mocks = {
        "create_app": MagicMock(side_effect=patches["create_win32_app"]),
        "create_cv": MagicMock(side_effect=patches["create_content_version"]),
        "update_app": MagicMock(),
        "delete_app": MagicMock(),
        "extract": MagicMock(return_value=tmp_path / "payload"),
    }
    create_app_mock = mocks["create_app"]
    create_cv_mock = mocks["create_cv"]

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "napt.upload.manager.load_effective_config",
                return_value=_fake_config(
                    build_types=build_types, overrides=config_overrides
                ),
            )
        )
        stack.enter_context(
            patch("napt.upload.manager.get_access_token", return_value="fake-token")
        )
        stack.enter_context(
            patch("napt.upload.manager.parse_intunewin", return_value=fake_metadata)
        )
        stack.enter_context(
            patch(
                "napt.upload.manager.list_mobile_apps",
                return_value=existing_apps or [],
            )
        )
        stack.enter_context(
            patch(
                "napt.upload.manager.get_mobile_app",
                return_value=full_app or {},
            )
        )
        stack.enter_context(
            patch("napt.upload.manager.extract_encrypted_payload", mocks["extract"])
        )
        stack.enter_context(
            patch("napt.upload.manager.create_win32_app", create_app_mock)
        )
        stack.enter_context(
            patch("napt.upload.manager.create_content_version", create_cv_mock)
        )
        stack.enter_context(
            patch(
                "napt.upload.manager.create_content_version_file",
                side_effect=patches["create_content_version_file"],
            )
        )
        stack.enter_context(
            patch("napt.upload.manager.update_win32_app", mocks["update_app"])
        )
        stack.enter_context(
            patch("napt.upload.manager.delete_mobile_app", mocks["delete_app"])
        )
        stack.enter_context(patch("napt.upload.manager.upload_to_azure_blob"))
        stack.enter_context(patch("napt.upload.manager.commit_content_version_file"))
        stack.enter_context(patch("napt.upload.manager.commit_content_version"))
        result = upload_package(
            recipe_path,
            force=force,
            state_dir=state_dir,
            packages_dir=packages_dir,
        )

    return result, mocks


def _seed_pending(tmp_path: Path, sha256: str, version: str = "1.0.0") -> Path:
    """Writes a deployment state file with a pending release for test-app."""
    state_path = deployment_state_path(tmp_path / "state" / "deployment", "test-app")
    state = create_default_deployment_state()
    state["pending"] = {
        "version": version,
        "sha256": sha256,
        "url": "https://vendor.com/app.msi",
    }
    save_deployment_state(state, state_path)
    return state_path


def test_upload_stamps_provenance_notes(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that both app entries carry entry-specific napt/v1 stamps."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="c" * 64)

    _, mocks = _run_upload(tmp_path, fake_metadata)

    create_app_mock = mocks["create_app"]
    assert create_app_mock.call_count == 2
    install_notes = create_app_mock.call_args_list[0].args[1]["notes"]
    update_notes = create_app_mock.call_args_list[1].args[1]["notes"]
    assert install_notes == f"napt/v1 id=test-app entry=install sha256={'c' * 64}"
    assert update_notes == f"napt/v1 id=test-app entry=update sha256={'c' * 64}"


def test_upload_both_extracts_the_payload_once(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that one package is decrypted once for both app entries."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path)

    _, mocks = _run_upload(tmp_path, fake_metadata, build_types="both")

    assert mocks["create_app"].call_count == 2
    assert mocks["extract"].call_count == 1


def test_upload_reads_deployment_state_once(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that the recorded release comes from the state already loaded."""
    import napt.state.deployment as deployment
    import napt.upload.manager as manager

    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="c" * 64)
    _seed_pending(tmp_path, sha256="c" * 64, version="1.0.0")
    real_load = deployment.load_deployment_state
    loads = MagicMock(side_effect=real_load)
    monkeypatch.setattr(deployment, "load_deployment_state", loads)
    monkeypatch.setattr(manager, "load_deployment_state", loads)

    _run_upload(tmp_path, fake_metadata)

    assert loads.call_count == 1


def test_upload_directory_overrides_replace_config(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that state_dir and packages_dir are read instead of the
    configured directories, so upload can follow a package run that used
    the same overrides."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path / "elsewhere", installer_sha256="c" * 64)
    _seed_pending(tmp_path / "other", sha256="c" * 64, version="1.0.0")

    result, _ = _run_upload(
        tmp_path,
        fake_metadata,
        state_dir=tmp_path / "other" / "state",
        packages_dir=tmp_path / "elsewhere" / "packages",
    )

    assert result.version == "1.0.0"
    assert result.package_path.is_relative_to(tmp_path / "elsewhere")
    assert not (tmp_path / "packages").exists()
    assert not (tmp_path / "state").exists()


def test_upload_hash_mismatch_aborts_before_graph(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a pending/package hash mismatch aborts before any Graph call."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)
    # Same version, different binary: the package folder exists but was
    # built from something other than the recorded release.
    _seed_pending(tmp_path, sha256="b" * 64, version="1.0.0")

    with pytest.raises(PackagingError, match="hash mismatch"):
        _run_upload(tmp_path, fake_metadata)


def test_upload_matching_pending_records_published(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a matching pending release transitions to published."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)
    state_path = _seed_pending(tmp_path, sha256="a" * 64)

    _run_upload(tmp_path, fake_metadata)

    state = load_deployment_state(state_path)
    assert state["pending"] is None
    assert state["published"] == {
        "version": "1.0.0",
        "sha256": "a" * 64,
        "intune_app_id": "intune-app-123",
        "intune_update_app_id": "intune-update-456",
    }


def test_upload_without_pending_warns_and_records(
    tmp_path: Path, monkeypatch, fake_metadata, capsys
) -> None:
    """Tests that upload without a pending release warns but still records."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)

    _run_upload(tmp_path, fake_metadata)

    assert "No pending release recorded" in capsys.readouterr().out
    state_path = deployment_state_path(tmp_path / "state" / "deployment", "test-app")
    state = load_deployment_state(state_path)
    assert state["published"]["intune_app_id"] == "intune-app-123"
    assert state["pending"] is None


def test_upload_app_only_records_null_update_id(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that app_only records a null update entry ID in published state."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64, build_types="app_only")

    _run_upload(tmp_path, fake_metadata, build_types="app_only")

    state_path = deployment_state_path(tmp_path / "state" / "deployment", "test-app")
    state = load_deployment_state(state_path)
    assert state["published"]["intune_app_id"] == "intune-app-123"
    assert state["published"]["intune_update_app_id"] is None


# =============================================================================
# Reconcile-before-act (idempotent upload)
# =============================================================================


def _stamped_apps(sha256: str) -> list[dict[str, Any]]:
    """Returns fake list_mobile_apps output with both entries stamped."""
    return [
        {
            "id": "existing-install",
            "displayName": "Test App",
            "notes": f"napt/v1 id=test-app entry=install sha256={sha256}",
        },
        {
            "id": "existing-update",
            "displayName": "[Update] Test App",
            "notes": f"napt/v1 id=test-app entry=update sha256={sha256}",
        },
        {
            "id": "unrelated",
            "displayName": "Hand-made app",
            "notes": "made by an admin",
        },
    ]


def test_upload_adopts_committed_stamped_apps(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that committed stamped apps are adopted without any creation."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)

    result, mocks = _run_upload(
        tmp_path,
        fake_metadata,
        existing_apps=_stamped_apps("a" * 64),
        full_app={"committedContentVersion": "1"},
    )

    mocks["create_app"].assert_not_called()
    mocks["create_cv"].assert_not_called()
    assert result.intune_app_id == "existing-install"
    assert result.intune_update_app_id == "existing-update"

    # Adoption still records the published release in state
    state_path = deployment_state_path(tmp_path / "state" / "deployment", "test-app")
    state = load_deployment_state(state_path)
    assert state["published"]["intune_app_id"] == "existing-install"


def test_upload_recreates_uncommitted_stamped_app(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that an uncommitted stamped app is deleted and recreated.

    Intune refuses new content versions for an app whose first content
    version was never committed, so a resume-in-place is impossible.
    """
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)

    result, mocks = _run_upload(
        tmp_path,
        fake_metadata,
        existing_apps=_stamped_apps("a" * 64),
        full_app={"committedContentVersion": None},
    )

    assert mocks["delete_app"].call_count == 2
    assert mocks["delete_app"].call_args_list[0].args[1] == "existing-install"
    assert mocks["delete_app"].call_args_list[1].args[1] == "existing-update"
    assert mocks["create_app"].call_count == 2
    assert mocks["create_cv"].call_count == 2  # content uploaded to both entries
    assert result.intune_app_id == "intune-app-123"
    assert result.intune_update_app_id == "intune-update-456"


def test_upload_different_hash_creates_new_apps(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that stamped apps for a different binary are not adopted."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)

    result, mocks = _run_upload(
        tmp_path,
        fake_metadata,
        existing_apps=_stamped_apps("f" * 64),  # older release's apps
    )

    assert mocks["create_app"].call_count == 2
    assert result.intune_app_id == "intune-app-123"
    assert result.intune_update_app_id == "intune-update-456"


def test_upload_partial_match_creates_only_missing_entry(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that only the missing entry is created when one already exists."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)
    install_only = [_stamped_apps("a" * 64)[0]]

    result, mocks = _run_upload(
        tmp_path,
        fake_metadata,
        existing_apps=install_only,
        full_app={"committedContentVersion": "1"},
    )

    assert mocks["create_app"].call_count == 1
    assert result.intune_app_id == "existing-install"
    assert result.intune_update_app_id == "intune-app-123"


def test_upload_force_reuploads_matched_apps(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that --force updates metadata and content instead of adopting."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)

    result, mocks = _run_upload(
        tmp_path,
        fake_metadata,
        existing_apps=_stamped_apps("a" * 64),
        full_app={"committedContentVersion": "1"},
        force=True,
    )

    mocks["create_app"].assert_not_called()
    assert mocks["update_app"].call_count == 2
    assert mocks["create_cv"].call_count == 2  # fresh content for both entries
    assert result.intune_app_id == "existing-install"
    assert result.intune_update_app_id == "existing-update"


def test_upload_force_recreates_uncommitted_stamped_app(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that --force also deletes and recreates an uncommitted app
    instead of re-uploading in place."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)

    result, mocks = _run_upload(
        tmp_path,
        fake_metadata,
        existing_apps=_stamped_apps("a" * 64),
        full_app={"committedContentVersion": None},
        force=True,
    )

    assert mocks["delete_app"].call_count == 2
    assert mocks["create_app"].call_count == 2
    mocks["update_app"].assert_not_called()  # fresh apps need no metadata patch
    assert result.intune_app_id == "intune-app-123"
    assert result.intune_update_app_id == "intune-update-456"


def test_upload_force_without_match_creates_normally(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that --force with no matched apps behaves like a normal upload."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)

    result, mocks = _run_upload(tmp_path, fake_metadata, force=True)

    assert mocks["create_app"].call_count == 2
    mocks["update_app"].assert_not_called()
    assert result.intune_app_id == "intune-app-123"


def test_upload_require_pending_blocks_without_pending(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that require_pending fails the upload when nothing is pending."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)

    with pytest.raises(PackagingError, match="require_pending"):
        _run_upload(
            tmp_path,
            fake_metadata,
            config_overrides={"deployment": {"require_pending": True}},
        )


def test_upload_require_pending_passes_with_matching_pending(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that require_pending allows upload of the recorded release."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)
    _seed_pending(tmp_path, sha256="a" * 64)

    result, _ = _run_upload(
        tmp_path,
        fake_metadata,
        config_overrides={"deployment": {"require_pending": True}},
    )


def _seed_published(tmp_path: Path, sha256: str, version: str = "1.0.0") -> Path:
    """Writes a deployment state file with a published release and no pending."""
    state_path = deployment_state_path(tmp_path / "state" / "deployment", "test-app")
    state = create_default_deployment_state()
    state["published"] = {
        "version": version,
        "sha256": sha256,
        "intune_app_id": "old-install",
        "intune_update_app_id": "old-update",
    }
    save_deployment_state(state, state_path)
    return state_path


def test_upload_require_pending_accepts_the_published_release(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a re-run after writeback, or --force, uploads the package
    that matches the published release even with require_pending on."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64)
    _seed_published(tmp_path, sha256="a" * 64)

    result, _ = _run_upload(
        tmp_path,
        fake_metadata,
        force=True,
        config_overrides={"deployment": {"require_pending": True}},
    )


def test_upload_require_pending_blocks_a_package_matching_nothing(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a package matching neither pending nor published is
    refused under require_pending, before any Graph call."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="c" * 64)
    _seed_published(tmp_path, sha256="a" * 64)

    with pytest.raises(PackagingError, match="require_pending"):
        _run_upload(
            tmp_path,
            fake_metadata,
            config_overrides={"deployment": {"require_pending": True}},
        )


# =============================================================================
# Deterministic package resolution
# =============================================================================


def test_upload_takes_the_recorded_release_not_the_newest_folder(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that the package folder comes from deployment state, never from
    which folder was modified last."""
    monkeypatch.chdir(tmp_path)
    old_dir = make_package_dir(tmp_path, version="1.0.0", installer_sha256="a" * 64)
    new_dir = make_package_dir(tmp_path, version="2.0.0", installer_sha256="b" * 64)
    os.utime(old_dir, (time.time() - 100, time.time() - 100))
    os.utime(new_dir, (time.time(), time.time()))
    _seed_pending(tmp_path, sha256="a" * 64, version="1.0.0")

    result, _ = _run_upload(tmp_path, fake_metadata)

    assert result.version == "1.0.0"
    assert result.package_path.resolve().parent == old_dir.resolve()


def test_upload_recorded_release_without_package_says_so(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a recorded release that was never packaged names the
    version and the command to run."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, version="1.0.0", installer_sha256="a" * 64)
    _seed_pending(tmp_path, sha256="b" * 64, version="2.0.0")

    with pytest.raises(ConfigError, match="2.0.0") as info:
        _run_upload(tmp_path, fake_metadata)
    assert "napt package" in str(info.value)


def test_upload_several_packages_without_state_is_an_error(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that with no recorded release and several packages, upload
    refuses instead of guessing."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, version="1.0.0", installer_sha256="a" * 64)
    make_package_dir(tmp_path, version="2.0.0", installer_sha256="b" * 64)

    with pytest.raises(ConfigError, match="1.0.0") as info:
        _run_upload(tmp_path, fake_metadata)
    assert "2.0.0" in str(info.value)


def test_upload_single_package_without_state_is_used(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that with no recorded release the only package is unambiguous."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, version="3.0.0", installer_sha256="a" * 64)

    result, _ = _run_upload(tmp_path, fake_metadata)

    assert result.version == "3.0.0"


def test_upload_ignores_a_staging_package_folder(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a hidden folder a killed 'napt package' left behind, manifest
    and all, is never counted as a package."""
    monkeypatch.chdir(tmp_path)
    good = make_package_dir(tmp_path, version="3.0.0", installer_sha256="a" * 64)
    leftover = good.parent / ".3.0.0-deadbeef"
    shutil.copytree(good, leftover)

    result, _ = _run_upload(tmp_path, fake_metadata)

    assert result.version == "3.0.0"


def test_upload_intunewin_hash_mismatch_aborts_before_graph(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a .intunewin that no longer matches what package recorded
    is refused before any Graph call."""
    monkeypatch.chdir(tmp_path)
    pkg_dir = make_package_dir(tmp_path, installer_sha256="a" * 64)
    (pkg_dir / "Invoke-AppDeployToolkit.intunewin").write_bytes(b"tampered")

    with pytest.raises(PackagingError, match="intunewin") as info:
        _run_upload(tmp_path, fake_metadata)
    assert "napt package" in str(info.value)


def test_upload_build_types_mismatch_aborts_before_graph(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a recipe changed since the build is refused up front,
    instead of committing the install entry and failing on the update."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64, build_types="app_only")

    with pytest.raises(ConfigError, match="build_types") as info:
        _run_upload(tmp_path, fake_metadata, build_types="both")
    assert "napt build" in str(info.value)


def test_upload_corrupt_manifest_is_a_packaging_error(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a manifest that is not JSON is reported, not a traceback."""
    monkeypatch.chdir(tmp_path)
    pkg_dir = make_package_dir(tmp_path, installer_sha256="a" * 64)
    (pkg_dir / "build-manifest.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(PackagingError, match="build-manifest.json") as info:
        _run_upload(tmp_path, fake_metadata)
    assert "napt package" in str(info.value)


def test_upload_manifest_that_is_not_an_object_is_a_packaging_error(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a manifest holding a JSON array is reported."""
    monkeypatch.chdir(tmp_path)
    pkg_dir = make_package_dir(tmp_path, installer_sha256="a" * 64)
    (pkg_dir / "build-manifest.json").write_text("[]", encoding="utf-8")

    with pytest.raises(PackagingError, match="not a JSON object"):
        _run_upload(tmp_path, fake_metadata)


@pytest.mark.parametrize(
    "key", ["win32_build_types", "detection_script_path", "intunewin_sha256"]
)
def test_upload_manifest_missing_a_required_key_is_a_packaging_error(
    tmp_path: Path, monkeypatch, fake_metadata, key
) -> None:
    """Tests that a manifest without a field upload relies on is reported."""
    monkeypatch.chdir(tmp_path)
    pkg_dir = make_package_dir(tmp_path, installer_sha256="a" * 64)
    manifest_path = pkg_dir / "build-manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    del data[key]
    manifest_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(PackagingError, match=f"has no {key}"):
        _run_upload(tmp_path, fake_metadata)


def test_upload_missing_intunewin_named_by_the_manifest_is_an_error(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a package whose .intunewin is gone is reported by name."""
    monkeypatch.chdir(tmp_path)
    pkg_dir = make_package_dir(tmp_path, installer_sha256="a" * 64)
    (pkg_dir / "Invoke-AppDeployToolkit.intunewin").unlink()

    with pytest.raises(PackagingError, match="Invoke-AppDeployToolkit.intunewin"):
        _run_upload(tmp_path, fake_metadata)


@pytest.mark.parametrize(
    ("build_types", "script"),
    [("app_only", "test-app-Detection.ps1"), ("both", "test-app-Requirements.ps1")],
)
def test_upload_missing_script_named_by_the_manifest_is_a_config_error(
    tmp_path: Path, monkeypatch, fake_metadata, build_types, script
) -> None:
    """Tests that a script the manifest names but the folder lacks stops the
    upload before any Graph call."""
    monkeypatch.chdir(tmp_path)
    pkg_dir = make_package_dir(
        tmp_path, installer_sha256="a" * 64, build_types=build_types
    )
    (pkg_dir / script).unlink()

    with pytest.raises(ConfigError, match="script") as info:
        _run_upload(tmp_path, fake_metadata, build_types=build_types)
    assert "napt package" in str(info.value)


def test_upload_reads_scripts_named_by_the_manifest(
    tmp_path: Path, monkeypatch, fake_metadata
) -> None:
    """Tests that a stale script left in the folder is never picked over
    the one the manifest names, whatever their names sort as."""
    monkeypatch.chdir(tmp_path)
    pkg_dir = make_package_dir(
        tmp_path, installer_sha256="a" * 64, build_types="app_only"
    )
    (pkg_dir / "AAA-Stale-Detection.ps1").write_text("# stale", encoding="utf-8")

    _, mocks = _run_upload(tmp_path, fake_metadata, build_types="app_only")

    payload = mocks["create_app"].call_args.args[1]
    detection = next(r for r in payload["rules"] if r["ruleType"] == "detection")
    assert base64.b64decode(detection["scriptContent"]) == b"# detection"


@pytest.mark.parametrize(
    ("release", "sent"),
    [
        ("Windows10_1607", "1607"),
        ("Windows10_1809", "1809"),
        ("Windows10_2004", "2004"),
        ("Windows10_20H2", "2H20"),
        ("Windows10_21H1", "21H1"),
        ("Windows10_21H2", "Windows10_21H2"),
        ("Windows11_24H2", "Windows11_24H2"),
        pytest.param("Windows11_30H1", "Windows11_30H1", id="unknown"),
    ],
)
def test_minimum_windows_release_is_sent_as_intune_spells_it(
    tmp_path: Path, monkeypatch, fake_metadata, release, sent
) -> None:
    """Tests that the recipe's release reaches Intune under Intune's name for
    it, and one NAPT does not know reaches it unchanged."""
    monkeypatch.chdir(tmp_path)
    make_package_dir(tmp_path, installer_sha256="a" * 64, build_types="app_only")

    _, mocks = _run_upload(
        tmp_path,
        fake_metadata,
        build_types="app_only",
        config_overrides={"intune": {"minimum_supported_windows_release": release}},
    )

    payload = mocks["create_app"].call_args.args[1]
    assert payload["minimumSupportedWindowsRelease"] == sent
