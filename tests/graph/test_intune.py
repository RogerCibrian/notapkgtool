"""Tests for napt.graph.intune."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
import requests_mock as req_mock

from napt.exceptions import ConfigError, NetworkError
from napt.graph.client import GRAPH_BASE
from napt.graph.intune import (
    assign_app,
    build_assignment,
    commit_content_version,
    commit_content_version_file,
    create_content_version,
    create_content_version_file,
    create_win32_app,
    delete_mobile_app,
    get_app_assignments,
    get_mobile_app,
    list_mobile_apps,
    resolve_group_id,
    upload_to_azure_blob,
)

TOKEN = "fake-token"
APP_ID = "app-id-123"
CV_ID = "cv-id-456"
FILE_ID = "file-id-789"
SAS_URI = "https://blob.example.com/test?sv=sig"

_APPS_URL = f"{GRAPH_BASE}/deviceAppManagement/mobileApps"
_CV_URL = (
    f"{GRAPH_BASE}/deviceAppManagement/mobileApps/{APP_ID}"
    f"/microsoft.graph.win32LobApp/contentVersions"
)
_FILES_URL = f"{_CV_URL}/{CV_ID}/files"
_FILE_POLL_URL = f"{_FILES_URL}/{FILE_ID}"
_COMMIT_FILE_URL = f"{_FILE_POLL_URL}/commit"
_APP_URL = f"{GRAPH_BASE}/deviceAppManagement/mobileApps/{APP_ID}"

# Graph and blob retry waits happen in the transport; polling waits happen
# in this module.
_CLIENT_SLEEP = "napt.graph.client.time.sleep"
_INTUNE_SLEEP = "napt.graph.intune.time.sleep"


# --- create_win32_app ---


def test_create_win32_app_returns_app_id() -> None:
    """Tests that create_win32_app returns the app ID from the API response."""
    with req_mock.Mocker() as m:
        m.post(_APPS_URL, json={"id": APP_ID}, status_code=201)
        result = create_win32_app(TOKEN, {"displayName": "Test App"})

    assert result == APP_ID


def test_create_win32_app_400_raises_config_error() -> None:
    """Tests that a 400 response raises ConfigError."""
    with req_mock.Mocker() as m:
        m.post(_APPS_URL, json={"error": "bad request"}, status_code=400)
        with pytest.raises(ConfigError):
            create_win32_app(TOKEN, {})


# --- create_content_version ---


def test_create_content_version_returns_cv_id() -> None:
    """Tests that create_content_version returns the content version ID."""
    with req_mock.Mocker() as m:
        m.post(_CV_URL, json={"id": CV_ID}, status_code=201)
        result = create_content_version(TOKEN, APP_ID)

    assert result == CV_ID


def test_create_content_version_500_raises_network_error() -> None:
    """Tests that a 500 on a create POST raises NetworkError without retrying."""
    with req_mock.Mocker() as m:
        m.post(_CV_URL, json={}, status_code=500)
        with patch(_CLIENT_SLEEP) as sleep_mock:
            with pytest.raises(NetworkError):
                create_content_version(TOKEN, APP_ID)

    assert len(m.request_history) == 1
    sleep_mock.assert_not_called()


# --- create_content_version_file ---


def test_create_content_version_file_returns_file_id_and_sas_uri(
    fake_metadata,
) -> None:
    """Tests that polling create_content_version_file yields (file_id, sas_uri)."""
    with req_mock.Mocker() as m:
        m.post(_FILES_URL, json={"id": FILE_ID}, status_code=201)
        m.get(
            _FILE_POLL_URL,
            [
                {
                    "json": {"uploadState": "azureStorageUriRequestPending"},
                    "status_code": 200,
                },
                {
                    "json": {
                        "uploadState": "azureStorageUriRequestSuccess",
                        "azureStorageUri": SAS_URI,
                    },
                    "status_code": 200,
                },
            ],
        )
        with patch(_INTUNE_SLEEP):
            file_id, sas_uri = create_content_version_file(
                TOKEN, APP_ID, CV_ID, fake_metadata
            )

    assert file_id == FILE_ID
    assert sas_uri == SAS_URI


def test_create_content_version_file_error_state_raises_network_error(
    fake_metadata,
) -> None:
    """Tests that an error uploadState during polling raises NetworkError."""
    with req_mock.Mocker() as m:
        m.post(_FILES_URL, json={"id": FILE_ID}, status_code=201)
        m.get(
            _FILE_POLL_URL,
            json={"uploadState": "azureStorageUriRequestError"},
            status_code=200,
        )
        with patch(_INTUNE_SLEEP):
            with pytest.raises(NetworkError, match="error state"):
                create_content_version_file(TOKEN, APP_ID, CV_ID, fake_metadata)


# --- upload_to_azure_blob ---


def test_upload_to_azure_blob_uploads_blocks_and_commits(tmp_path: Path) -> None:
    """Tests that upload_to_azure_blob PUTs all blocks then commits the block list."""
    payload = tmp_path / "IntunePackage.intunewin"
    payload.write_bytes(b"fake payload data for block upload test")

    with req_mock.Mocker() as m:
        m.put(req_mock.ANY, status_code=201)
        upload_to_azure_blob(SAS_URI, payload)

    # At least one block PUT + one block list PUT
    assert m.call_count >= 2


def test_upload_to_azure_blob_block_failure_raises_network_error(
    tmp_path: Path,
) -> None:
    """Tests that a persistently failing block PUT raises NetworkError
    after exhausting retries."""
    payload = tmp_path / "payload.intunewin"
    payload.write_bytes(b"data")

    with req_mock.Mocker() as m:
        m.put(req_mock.ANY, status_code=500)
        with patch(_CLIENT_SLEEP):
            with pytest.raises(NetworkError, match="block upload failed"):
                upload_to_azure_blob(SAS_URI, payload)

    assert m.call_count == 5


def test_upload_to_azure_blob_retries_transient_403(tmp_path: Path) -> None:
    """Tests that a transient 403 from a not-yet-propagated SAS URI is
    retried and the upload succeeds."""
    payload = tmp_path / "payload.intunewin"
    payload.write_bytes(b"data")

    with req_mock.Mocker() as m:
        m.put(
            req_mock.ANY,
            [
                {"text": "SAS identifier cannot be found", "status_code": 403},
                {"status_code": 201},
                {"status_code": 201},
            ],
        )
        with patch(_CLIENT_SLEEP):
            upload_to_azure_blob(SAS_URI, payload)

    # One failed block PUT + its retry + the block list commit
    assert m.call_count == 3


_SIGNED_SAS = "https://blob.example.com/c/f?sv=2020&sr=b&sig=SECRETSIGNATURE"


def test_upload_to_azure_blob_connection_error_hides_the_sas_signature(
    tmp_path: Path,
) -> None:
    """Tests that a transport error, whose text carries the request URL,
    is reported without the SAS signature."""
    payload = tmp_path / "payload.intunewin"
    payload.write_bytes(b"data")

    with req_mock.Mocker() as m:
        m.put(
            req_mock.ANY,
            exc=requests.ConnectionError(
                "HTTPSConnectionPool(host='blob.example.com'): Max retries "
                "exceeded with url: /c/f?sv=2020&sr=b&sig=SECRETSIGNATURE"
            ),
        )
        with patch(_CLIENT_SLEEP):
            with pytest.raises(NetworkError) as exc:
                upload_to_azure_blob(_SIGNED_SAS, payload)

    assert "SECRETSIGNATURE" not in str(exc.value)
    assert "sig=" in str(exc.value)


def test_upload_to_azure_blob_response_body_hides_the_sas_signature(
    tmp_path: Path,
) -> None:
    """Tests that a rejected request whose body echoes the URL is reported
    without the SAS signature."""
    payload = tmp_path / "payload.intunewin"
    payload.write_bytes(b"data")

    with req_mock.Mocker() as m:
        m.put(
            req_mock.ANY,
            status_code=400,
            text="bad request for /c/f?sig=SECRETSIGNATURE&sr=b",
        )
        with patch(_CLIENT_SLEEP):
            with pytest.raises(NetworkError) as exc:
                upload_to_azure_blob(_SIGNED_SAS, payload)

    assert "SECRETSIGNATURE" not in str(exc.value)


def test_upload_to_azure_blob_retry_warning_hides_the_sas_signature(
    tmp_path: Path,
) -> None:
    """Tests that the retry warning line is redacted too."""
    payload = tmp_path / "payload.intunewin"
    payload.write_bytes(b"data")
    logger = MagicMock()

    with req_mock.Mocker() as m:
        m.put(
            req_mock.ANY,
            [
                {"exc": requests.ConnectionError("url: /c/f?sig=SECRETSIGNATURE")},
                {"status_code": 201},
                {"status_code": 201},
            ],
        )
        with (
            patch(_CLIENT_SLEEP),
            patch("napt.graph.client.get_global_logger", return_value=logger),
        ):
            upload_to_azure_blob(_SIGNED_SAS, payload)

    logged = " ".join(str(call) for call in logger.warning.call_args_list)
    assert "SECRETSIGNATURE" not in logged
    assert "sig=" in logged


def test_upload_to_azure_blob_non_retryable_status_fails_fast(
    tmp_path: Path,
) -> None:
    """Tests that a non-retryable HTTP status raises immediately without
    retrying."""
    payload = tmp_path / "payload.intunewin"
    payload.write_bytes(b"data")

    with req_mock.Mocker() as m:
        m.put(req_mock.ANY, status_code=400)
        with patch(_CLIENT_SLEEP):
            with pytest.raises(NetworkError, match="block upload failed"):
                upload_to_azure_blob(SAS_URI, payload)

    assert m.call_count == 1


# --- commit_content_version_file ---


def test_commit_content_version_file_polls_until_committed(fake_metadata) -> None:
    """Tests that commit_content_version_file posts commit then polls for success."""
    with req_mock.Mocker() as m:
        m.post(_COMMIT_FILE_URL, json={}, status_code=200)
        m.get(
            _FILE_POLL_URL,
            json={"uploadState": "commitFileSuccess"},
            status_code=200,
        )
        with patch(_INTUNE_SLEEP):
            commit_content_version_file(TOKEN, APP_ID, CV_ID, FILE_ID, fake_metadata)


def test_commit_content_version_file_error_state_raises_network_error(
    fake_metadata,
) -> None:
    """Tests that a failed commit uploadState raises NetworkError."""
    with req_mock.Mocker() as m:
        m.post(_COMMIT_FILE_URL, json={}, status_code=200)
        m.get(
            _FILE_POLL_URL,
            json={"uploadState": "commitFileFailed"},
            status_code=200,
        )
        with patch(_INTUNE_SLEEP):
            with pytest.raises(NetworkError, match="error state"):
                commit_content_version_file(
                    TOKEN, APP_ID, CV_ID, FILE_ID, fake_metadata
                )


# --- commit_content_version ---


def test_commit_content_version_patches_app() -> None:
    """Tests that commit_content_version sends a PATCH to the app endpoint."""
    with req_mock.Mocker() as m:
        m.patch(_APP_URL, json={}, status_code=204)
        commit_content_version(TOKEN, APP_ID, CV_ID)


def test_commit_content_version_500_raises_network_error() -> None:
    """Tests that a persistent 500 raises NetworkError after retries."""
    with req_mock.Mocker() as m:
        m.patch(_APP_URL, json={}, status_code=500)
        with patch(_CLIENT_SLEEP):
            with pytest.raises(NetworkError):
                commit_content_version(TOKEN, APP_ID, CV_ID)

    assert len(m.request_history) == 5


# --- list_mobile_apps / get_mobile_app / delete_mobile_app ---


def test_list_mobile_apps_single_page() -> None:
    """Tests that a single page of apps is returned."""
    apps = [{"id": "1", "displayName": "A", "notes": None}]
    with req_mock.Mocker() as m:
        m.get(_APPS_URL, json={"value": apps})
        result = list_mobile_apps(TOKEN)

    assert result == apps


def test_list_mobile_apps_follows_pagination() -> None:
    """Tests that @odata.nextLink pages are followed and merged."""
    page1 = {
        "value": [{"id": "1"}],
        "@odata.nextLink": f"{_APPS_URL}?$skiptoken=abc",
    }
    page2 = {"value": [{"id": "2"}]}
    with req_mock.Mocker() as m:
        m.get(_APPS_URL, [{"json": page1}, {"json": page2}])
        result = list_mobile_apps(TOKEN)

    assert [a["id"] for a in result] == ["1", "2"]


def test_get_mobile_app_returns_full_object() -> None:
    """Tests that get_mobile_app returns the app body."""
    body = {"id": APP_ID, "committedContentVersion": "1"}
    with req_mock.Mocker() as m:
        m.get(_APP_URL, json=body)
        result = get_mobile_app(TOKEN, APP_ID)

    assert result == body


def test_delete_mobile_app_tolerates_404() -> None:
    """Tests that deleting an already-gone app is a no-op, not a retry."""
    with req_mock.Mocker() as m:
        m.delete(_APP_URL, status_code=404)
        with patch(_CLIENT_SLEEP) as sleep_mock:
            delete_mobile_app(TOKEN, APP_ID)

    assert len(m.request_history) == 1
    sleep_mock.assert_not_called()


# --- resolve_group_id / assignments ---

GROUP_ID = "12345678-abcd-4bed-b834-2a9ef5879619"
_GROUPS_URL = "https://graph.microsoft.com/v1.0/groups"
_ASSIGNMENTS_URL = f"{_APP_URL}/assignments"
_ASSIGN_URL = f"{_APP_URL}/assign"


def test_resolve_group_id_guid_passes_through() -> None:
    """Tests that an object ID is returned without a Graph call."""
    assert resolve_group_id(TOKEN, GROUP_ID) == GROUP_ID


def test_resolve_group_id_looks_up_name() -> None:
    """Tests that a single displayName match resolves to its object ID."""
    with req_mock.Mocker() as m:
        m.get(_GROUPS_URL, json={"value": [{"id": GROUP_ID, "displayName": "Pilot"}]})
        assert resolve_group_id(TOKEN, "Pilot") == GROUP_ID


def test_resolve_group_id_encodes_the_name_in_the_filter() -> None:
    """Tests that & and # in a group name stay inside the filter value."""
    with req_mock.Mocker() as m:
        m.get(req_mock.ANY, json={"value": [{"id": GROUP_ID, "displayName": "x"}]})
        assert resolve_group_id(TOKEN, "R&D #1 O'Brien") == GROUP_ID
        query = m.last_request.url.split("?", 1)[1]

    assert "displayName%20eq%20'R%26D%20%231%20O''Brien'" in query
    assert m.last_request.qs.get("$select") == ["id,displayname"]


def test_resolve_group_id_no_match_raises() -> None:
    """Tests that an unknown group name raises ConfigError."""
    with req_mock.Mocker() as m:
        m.get(_GROUPS_URL, json={"value": []})
        with pytest.raises(ConfigError, match="No Entra ID group found"):
            resolve_group_id(TOKEN, "Nope")


def test_resolve_group_id_ambiguous_raises() -> None:
    """Tests that multiple matches raise ConfigError."""
    with req_mock.Mocker() as m:
        m.get(
            _GROUPS_URL,
            json={"value": [{"id": "a"}, {"id": "b"}]},
        )
        with pytest.raises(ConfigError, match="Multiple Entra ID groups"):
            resolve_group_id(TOKEN, "Pilot")


def test_resolve_group_id_escapes_quotes() -> None:
    """Tests that single quotes in group names are escaped in the filter."""
    with req_mock.Mocker() as m:
        m.get(_GROUPS_URL, json={"value": [{"id": GROUP_ID}]})
        resolve_group_id(TOKEN, "O'Brien's Group")
        # OData escapes each ' as '' in the filter expression
        assert "O''Brien''s" in m.request_history[0].url


def test_get_app_assignments_returns_value() -> None:
    """Tests that assignments are returned from the value array."""
    assignments = [{"id": "a1", "intent": "required"}]
    with req_mock.Mocker() as m:
        m.get(_ASSIGNMENTS_URL, json={"value": assignments})
        assert get_app_assignments(TOKEN, APP_ID) == assignments


def test_assign_app_posts_full_set() -> None:
    """Tests that assign_app posts the complete assignment list."""
    assignments = [
        build_assignment(
            {
                "@odata.type": "#microsoft.graph.groupAssignmentTarget",
                "groupId": GROUP_ID,
            },
            "required",
        )
    ]
    with req_mock.Mocker() as m:
        m.post(_ASSIGN_URL, status_code=200)
        assign_app(TOKEN, APP_ID, assignments)
        body = m.request_history[0].json()
    assert body == {"mobileAppAssignments": assignments}


def test_get_app_assignments_follows_paging() -> None:
    """Tests that a second page of assignments is read, like the app list."""
    next_url = f"{_ASSIGNMENTS_URL}?$skiptoken=page2"
    with req_mock.Mocker() as m:
        m.get(
            _ASSIGNMENTS_URL,
            json={"value": [{"id": "a1"}], "@odata.nextLink": next_url},
        )
        m.get(next_url, json={"value": [{"id": "a2"}]})
        result = get_app_assignments(TOKEN, APP_ID)

    assert [a["id"] for a in result] == ["a1", "a2"]


def test_block_upload_honors_retry_after(tmp_path: Path) -> None:
    """Tests that a throttled block waits the time storage asked for."""
    payload = tmp_path / "payload.intunewin"
    payload.write_bytes(b"data")
    with req_mock.Mocker() as m:
        m.put(
            req_mock.ANY,
            [
                {"status_code": 429, "headers": {"Retry-After": "7"}},
                {"status_code": 201},
                {"status_code": 201},
            ],
        )
        with patch(_CLIENT_SLEEP) as sleep:
            upload_to_azure_blob(SAS_URI, payload)

    assert [c.args[0] for c in sleep.call_args_list] == [7.0]


def test_block_upload_uses_the_shared_session(tmp_path: Path) -> None:
    """Tests that blocks go through the pooled session, not bare requests."""
    payload = tmp_path / "payload.intunewin"
    payload.write_bytes(b"data")
    with req_mock.Mocker() as m:
        m.put(req_mock.ANY, status_code=201)
        with patch("requests.put", side_effect=AssertionError("bare requests.put")):
            upload_to_azure_blob(SAS_URI, payload)

    assert len(m.request_history) == 2


def test_build_assignment_shape() -> None:
    """Tests the mobileAppAssignment payload structure."""
    result = build_assignment(
        {
            "@odata.type": "#microsoft.graph.groupAssignmentTarget",
            "groupId": GROUP_ID,
        },
        "available",
    )

    assert result == {
        "@odata.type": "#microsoft.graph.mobileAppAssignment",
        "intent": "available",
        "target": {
            "@odata.type": "#microsoft.graph.groupAssignmentTarget",
            "groupId": GROUP_ID,
        },
    }
