"""Tests for napt.auth.credentials."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from azure.core.exceptions import ClientAuthenticationError
from azure.identity import CredentialUnavailableError
import pytest
import requests_mock

from napt.auth import credentials
from napt.auth.credentials import (
    AuthConfig,
    AuthStatus,
    AuthStore,
    get_access_token,
    get_status,
    login,
    logout,
    resolve_auth_config,
)
from napt.exceptions import AuthError, ConfigError


def _jwt(claims: dict) -> str:
    """Builds an unsigned JWT-shaped string carrying the given claims."""
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return f"eyJhbGciOiJub25lIn0.{payload.decode()}.sig"


def _active_config() -> AuthConfig | None:
    """Returns the active tenant's saved config, or None."""
    store = credentials.load_auth_store()
    if store.active is None:
        return None
    return store.tenants.get(store.active)


@pytest.fixture
def user_dir(tmp_path, monkeypatch):
    """Points NAPT's user data dir at a temp dir and clears AZURE_* env vars."""
    monkeypatch.setenv("NAPT_USER_DIR", str(tmp_path))
    for var in (
        "AZURE_CLIENT_ID",
        "AZURE_TENANT_ID",
        "AZURE_CLIENT_SECRET",
        "AZURE_CLIENT_CERTIFICATE_PATH",
        "AZURE_FEDERATED_TOKEN_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


@pytest.fixture
def chain_fails():
    """Makes the non-interactive azure-identity chain report no credential."""
    cred = MagicMock()
    cred.get_token.side_effect = CredentialUnavailableError("no cred")
    with (
        patch("napt.auth.credentials.get_credential", return_value=cred),
        # Keep the developer's real `az login` session out of the tests.
        patch("napt.auth.credentials._azure_cli_token", return_value=None),
    ):
        yield cred


def _remember(*configs: AuthConfig, active: str | None = None) -> None:
    """Seeds the auth store with the given tenants; the last one is active."""
    store = AuthStore(
        active=active or configs[-1].tenant_id,
        tenants={c.tenant_id: c for c in configs},
    )
    credentials._save_auth_store(store)


def test_auth_store_is_written_atomically(user_dir):
    """Tests that the store lands in one rename, like every other JSON file
    NAPT persists, so a failed write leaves the previous store in place."""
    store = AuthStore(
        active="t1", tenants={"t1": AuthConfig(client_id="c", tenant_id="t1")}
    )

    with patch("napt.auth.credentials.write_text_atomic") as write:
        path = credentials._save_auth_store(store)

    write.assert_called_once()
    assert write.call_args.args[0] == path
    assert json.loads(write.call_args.args[1])["active"] == "t1"


def _scope(*permissions: str) -> str:
    """Formats permissions the way MSAL reports them, sign-in scopes included."""
    names = [f"https://graph.microsoft.com/{p}" for p in (*permissions, ".default")]
    return " ".join(["profile", "openid", "email", *names])


def _signed_in(
    username: str = "u@x", scope: str | None = None, tenant_id: str = "tid"
) -> dict:
    """What MSAL returns for a fresh sign-in.

    The access token is not a JWT: nothing about an interactive session may
    depend on reading it.
    """
    result = {
        "access_token": "opaque-token",
        "expires_in": 3600,
        "id_token_claims": {"preferred_username": username, "tid": tenant_id},
    }
    if scope is not None:
        result["scope"] = scope
    return result


def _fake_app(
    accounts: list | None = None,
    silent: dict | None = None,
    interactive: dict | None = None,
    cached_scope: str | None = None,
) -> MagicMock:
    """An MSAL application with canned results.

    MSAL reports no scope for a token it takes from its cache, only in the
    cache entry; ``cached_scope`` is that entry's.
    """
    app = MagicMock()
    app.get_accounts.return_value = accounts or []
    app.acquire_token_silent_with_error.return_value = silent
    app.acquire_token_interactive.return_value = interactive
    app.token_cache.search.return_value = [
        {"secret": "another-token", "target": _scope("Mail.Read")}
    ]
    if cached_scope is not None and silent is not None:
        app.token_cache.search.return_value.append(
            {"secret": silent["access_token"], "target": cached_scope}
        )
    return app


# ---------------------------------------------------------------------------
# get_access_token
# ---------------------------------------------------------------------------


def test_get_access_token_returns_token_when_chain_succeeds() -> None:
    """Tests that the non-interactive chain's token is returned as-is."""
    mock_token = MagicMock()
    mock_token.token = "test-bearer-token"
    cred = MagicMock()
    cred.get_token.return_value = mock_token

    with patch("napt.auth.credentials.get_credential", return_value=cred):
        assert get_access_token() == "test-bearer-token"


def test_get_access_token_tells_user_to_login_when_nothing_configured(
    user_dir, chain_fails
) -> None:
    """Tests that an unconfigured interactive user is pointed at 'napt auth login'."""
    with pytest.raises(AuthError, match="napt auth login"):
        get_access_token()


def test_get_access_token_uses_cached_session(user_dir, chain_fails) -> None:
    """Tests that a cached interactive session is used silently."""
    _remember(AuthConfig("cid", "tid", "u@x"))
    app = _fake_app(accounts=[{"username": "u@x"}], silent={"access_token": "cached"})

    with patch("napt.auth.credentials._build_public_client", return_value=app):
        assert get_access_token() == "cached"

    app.get_accounts.assert_called_once_with(username="u@x")
    app.acquire_token_interactive.assert_not_called()


def test_get_access_token_never_opens_browser_without_session(
    user_dir, chain_fails
) -> None:
    """Tests that a configured app with no cached account fails instead of prompting."""
    _remember(AuthConfig("cid", "tid", "u@x"))
    app = _fake_app(accounts=[])

    with patch("napt.auth.credentials._build_public_client", return_value=app):
        with pytest.raises(AuthError, match="napt auth login"):
            get_access_token()

    app.acquire_token_interactive.assert_not_called()


def test_get_access_token_reports_expired_session(user_dir, chain_fails) -> None:
    """Tests that a session that can no longer refresh asks for a new login."""
    _remember(AuthConfig("cid", "tid", "u@x"))
    app = _fake_app(
        accounts=[{"username": "u@x"}],
        silent={"error": "invalid_grant", "error_description": "AADSTS70008 expired"},
    )

    with patch("napt.auth.credentials._build_public_client", return_value=app):
        with pytest.raises(AuthError, match="invalid_grant") as excinfo:
            get_access_token()
    assert "napt auth login" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------


def test_resolve_auth_config_uses_active_tenant_by_default(user_dir) -> None:
    """Tests that the active tenant's client ID and username are used."""
    assert resolve_auth_config() is None

    _remember(AuthConfig("cid-a", "tid-a", "a@x"), AuthConfig("cid-b", "tid-b", "b@x"))
    assert resolve_auth_config() == AuthConfig("cid-b", "tid-b", "b@x")


def test_resolve_auth_config_switches_tenant_by_id(user_dir) -> None:
    """Tests that --tenant-id alone selects a remembered tenant's settings."""
    _remember(AuthConfig("cid-a", "tid-a", "a@x"), AuthConfig("cid-b", "tid-b", "b@x"))
    assert resolve_auth_config(tenant_id="tid-a") == AuthConfig("cid-a", "tid-a", "a@x")


def test_resolve_auth_config_unknown_tenant_needs_client_id(user_dir) -> None:
    """Tests that a never-seen tenant needs an explicit client ID."""
    _remember(AuthConfig("cid-a", "tid-a", "a@x"))
    assert resolve_auth_config(tenant_id="tid-new") is None
    assert resolve_auth_config(tenant_id="tid-new", client_id="cid-new") == AuthConfig(
        "cid-new", "tid-new", None
    )


def test_resolve_auth_config_drops_username_when_client_changes(user_dir) -> None:
    """Tests that a different app registration does not inherit the session."""
    _remember(AuthConfig("cid-a", "tid-a", "a@x"))
    assert resolve_auth_config(client_id="cid-other") == AuthConfig(
        "cid-other", "tid-a", None
    )


def test_resolve_auth_config_ignores_azure_env_vars(user_dir, monkeypatch) -> None:
    """Tests that AZURE_* variables never configure interactive sign-in."""
    monkeypatch.setenv("AZURE_CLIENT_ID", "env-client")
    monkeypatch.setenv("AZURE_TENANT_ID", "env-tenant")
    assert resolve_auth_config() is None

    _remember(AuthConfig("saved-client", "saved-tenant", "s@x"))
    assert resolve_auth_config() == AuthConfig("saved-client", "saved-tenant", "s@x")


def test_resolve_auth_config_returns_none_when_incomplete(user_dir) -> None:
    """Tests that a client ID without a tenant ID is not enough."""
    assert resolve_auth_config(client_id="cid") is None


def test_load_auth_store_rejects_malformed_file(user_dir) -> None:
    """Tests that a corrupt auth.json raises ConfigError with a remedy."""
    (user_dir / "auth.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="napt auth login"):
        credentials.load_auth_store()


# ---------------------------------------------------------------------------
# login / logout / status
# ---------------------------------------------------------------------------


def test_login_saves_config_and_reports_permissions(user_dir) -> None:
    """Tests that a successful login persists IDs and reports what the sign-in
    says about itself, without reading the token."""
    app = _fake_app(
        interactive=_signed_in(
            "admin@contoso.com",
            _scope("User.Read", *credentials.REQUIRED_PERMISSIONS),
            tenant_id="tid-from-sign-in",
        )
    )

    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
    ):
        status = login(client_id="cid", tenant_id="tid")

    assert status.method == "interactive (browser)"
    assert status.account == "admin@contoso.com"
    assert status.tenant_id == "tid-from-sign-in"
    assert status.client_id == "cid"
    assert status.expires_at is not None
    remaining = status.expires_at - datetime.now(UTC)
    assert timedelta(minutes=59) < remaining <= timedelta(minutes=60)
    assert status.permissions == [
        "DeviceManagementApps.ReadWrite.All",
        "Group.Read.All",
        "User.Read",
    ]
    assert status.missing == []
    assert _active_config() == AuthConfig("cid", "tid", "admin@contoso.com")
    kwargs = app.acquire_token_interactive.call_args.kwargs
    assert kwargs["parent_window_handle"] is None


def test_login_reuses_valid_session_without_prompt(user_dir) -> None:
    """Tests that switching to a signed-in tenant is silent."""
    _remember(AuthConfig("cid-a", "tid-a", "a@x"), AuthConfig("cid-b", "tid-b", "b@x"))
    app = _fake_app(
        accounts=[{"username": "a@x"}], silent={"access_token": "opaque-token"}
    )

    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
    ):
        status = login(tenant_id="tid-a")

    assert status.account == "a@x"
    app.acquire_token_interactive.assert_not_called()
    assert credentials.load_auth_store().active == "tid-a"


def test_login_prompts_when_cached_session_expired(user_dir) -> None:
    """Tests that an unrefreshable session falls through to interactive."""
    _remember(AuthConfig("cid", "tid", "u@x"))
    app = _fake_app(
        accounts=[{"username": "u@x"}],
        silent={"error": "invalid_grant", "error_description": "expired"},
        interactive=_signed_in("u@x"),
    )

    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
    ):
        status = login()

    assert status.account == "u@x"
    app.acquire_token_interactive.assert_called_once()


def test_login_keeps_other_tenants(user_dir) -> None:
    """Tests that signing in to a new tenant preserves the others."""
    _remember(AuthConfig("cid-a", "tid-a", "a@x"))
    app = _fake_app(interactive=_signed_in("b@x", tenant_id="tid-b"))

    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
    ):
        login(client_id="cid-b", tenant_id="tid-b")

    store = credentials.load_auth_store()
    assert store.active == "tid-b"
    assert store.tenants["tid-a"] == AuthConfig("cid-a", "tid-a", "a@x")
    assert store.tenants["tid-b"] == AuthConfig("cid-b", "tid-b", "b@x")


def test_login_uses_broker_when_available(user_dir) -> None:
    """Tests that the broker path passes the console window handle."""
    app = _fake_app(interactive=_signed_in(scope=_scope("Group.Read.All")))

    with (
        patch("napt.auth.credentials._build_public_client", return_value=app) as build,
        patch("napt.auth.credentials._broker_available", return_value=True),
    ):
        status = login(client_id="cid", tenant_id="tid")

    assert status.method == "interactive (broker)"
    assert status.missing == ["DeviceManagementApps.ReadWrite.All"]
    assert build.call_args.kwargs["use_broker"] is True
    kwargs = app.acquire_token_interactive.call_args.kwargs
    assert kwargs["parent_window_handle"] is not None


def test_login_no_broker_flag_forces_browser(user_dir) -> None:
    """Tests that use_broker=False bypasses an available broker."""
    app = _fake_app(interactive=_signed_in())

    with (
        patch("napt.auth.credentials._build_public_client", return_value=app) as build,
        patch("napt.auth.credentials._broker_available", return_value=True),
    ):
        login(client_id="cid", tenant_id="tid", use_broker=False)

    assert build.call_args.kwargs["use_broker"] is False


def test_login_without_config_raises(user_dir) -> None:
    """Tests that login with no IDs anywhere explains how to supply them."""
    with pytest.raises(AuthError, match="--client-id"):
        login()


def test_login_surfaces_msal_error(user_dir) -> None:
    """Tests that an MSAL error dict becomes an AuthError with the code."""
    app = _fake_app(
        interactive={
            "error": "invalid_client",
            "error_description": "AADSTS50011: redirect URI mismatch\nTrace: x",
        }
    )
    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
    ):
        with pytest.raises(AuthError, match="invalid_client: AADSTS50011") as exc:
            login(client_id="cid", tenant_id="tid")
    assert "redirect URI" in str(exc.value)
    assert _active_config() is None


def test_logout_signs_out_active_tenant_only(user_dir) -> None:
    """Tests that logout removes the active tenant's account and keeps its IDs."""
    _remember(AuthConfig("cid-a", "tid-a", "a@x"), AuthConfig("cid-b", "tid-b", "b@x"))
    app = _fake_app(accounts=[{"username": "b@x"}])

    with patch("napt.auth.credentials._build_public_client", return_value=app):
        assert logout() == ["tid-b"]

    app.get_accounts.assert_called_once_with(username="b@x")
    app.remove_account.assert_called_once()
    store = credentials.load_auth_store()
    assert store.tenants["tid-b"] == AuthConfig("cid-b", "tid-b", None)
    assert store.tenants["tid-a"] == AuthConfig("cid-a", "tid-a", "a@x")
    assert store.active == "tid-b"


def test_logout_all_signs_out_every_tenant(user_dir) -> None:
    """Tests that --all clears every remembered tenant's session."""
    _remember(AuthConfig("cid-a", "tid-a", "a@x"), AuthConfig("cid-b", "tid-b", "b@x"))
    app = _fake_app(accounts=[{"username": "x"}])

    with patch("napt.auth.credentials._build_public_client", return_value=app):
        assert sorted(logout(all_tenants=True)) == ["tid-a", "tid-b"]

    store = credentials.load_auth_store()
    assert all(c.username is None for c in store.tenants.values())


def test_logout_without_session_returns_empty(user_dir) -> None:
    """Tests that logout is a no-op when nothing was ever cached."""
    assert logout() == []


def test_get_status_reports_service_principal(user_dir, monkeypatch) -> None:
    """Tests that an application token is described as a service principal."""
    monkeypatch.setenv("AZURE_CLIENT_SECRET", "s")
    token = MagicMock()
    token.token = _jwt(
        {"appid": "cid", "tid": "tid", "roles": ["DeviceManagementApps.ReadWrite.All"]}
    )
    cred = MagicMock()
    cred.get_token.return_value = token

    with patch("napt.auth.credentials.get_credential", return_value=cred):
        status = get_status()

    assert status is not None
    assert status.method == "service principal"
    assert status.account == "cid"
    assert status.missing == ["Group.Read.All"]


def _session_status(silent: dict, cached_scope: str | None = None):
    """Runs get_status for a remembered tenant with a saved session."""
    _remember(AuthConfig("cid", "tid", "u@x"))
    app = _fake_app([{"username": "u@x"}], silent, cached_scope=cached_scope)
    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
    ):
        status = get_status()
    assert status is not None
    return status


def test_get_status_reads_a_saved_session_from_the_cache(user_dir, chain_fails) -> None:
    """Tests that a session taken from MSAL's cache is described from its cache
    entry and the saved sign-in settings, without reading the token."""
    status = _session_status(
        {"access_token": "opaque-token", "expires_in": "1800"},
        cached_scope=_scope("Group.Read.All"),
    )

    assert (status.account, status.tenant_id, status.client_id) == ("u@x", "tid", "cid")
    assert status.expires_at is not None
    assert status.expires_at - datetime.now(UTC) <= timedelta(minutes=30)
    assert status.permissions == ["Group.Read.All"]
    assert status.missing == ["DeviceManagementApps.ReadWrite.All"]


def test_get_status_shows_the_tenant_id_of_a_tenant_saved_by_domain(
    user_dir, chain_fails
) -> None:
    """Tests that a tenant first signed in to by its domain is still shown by
    its ID, which MSAL's cache entry holds."""
    _remember(AuthConfig("cid", "contoso.com", "u@x"))
    app = _fake_app([{"username": "u@x"}], {"access_token": "t", "expires_in": 60})
    app.token_cache.search.return_value = [
        {"secret": "t", "target": _scope("Group.Read.All"), "realm": "tenant-guid"}
    ]

    with patch("napt.auth.credentials._build_public_client", return_value=app):
        status = get_status()

    assert status is not None
    assert status.tenant_id == "tenant-guid"


@pytest.mark.parametrize(
    ("claims", "account"),
    [({"upn": "new@x"}, "new@x"), ({}, None)],
    ids=["upn-only", "no-name"],
)
def test_fresh_sign_in_is_never_recorded_under_the_previous_account(
    user_dir, claims, account
) -> None:
    """Tests that a new sign-in that does not name its account the usual way
    does not inherit the remembered one, since the user may have picked another."""
    _remember(AuthConfig("cid", "tid", "old@x"))
    app = _fake_app(interactive={"access_token": "t", "id_token_claims": claims})

    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
    ):
        status = login()

    assert status.account == account
    saved = _active_config()
    assert saved is not None
    assert saved.username == account


def test_a_credential_does_not_show_its_token() -> None:
    """Tests that the token stays out of a credential's debug text."""
    credential = credentials._Credential("secret-token", AuthStatus("azure cli"))

    assert "secret-token" not in repr(credential)


def test_get_status_prefers_the_scope_of_a_refreshed_session(
    user_dir, chain_fails
) -> None:
    """Tests that a refreshed token's own scope wins over the cache."""
    status = _session_status(
        _signed_in(scope=_scope(*credentials.REQUIRED_PERMISSIONS)),
        cached_scope=_scope("Mail.Read"),
    )

    assert status.permissions == sorted(credentials.REQUIRED_PERMISSIONS)


@pytest.mark.parametrize(
    "cached_scope",
    [
        None,
        "",
        "https://graph.microsoft.com/.default",
        # What MSAL records when Entra leaves the scope out of its answer.
        "https://graph.microsoft.com/.default openid profile offline_access",
    ],
)
def test_get_status_does_not_guess_when_msal_reports_no_scope(
    user_dir, chain_fails, cached_scope
) -> None:
    """Tests that permissions are unknown, not missing, when MSAL has only
    the scope NAPT asked for, or none."""
    status = _session_status(
        {"access_token": "opaque-token", "expires_in": 1800}, cached_scope
    )

    assert status.permissions is None
    assert status.missing == []


def test_get_status_reports_a_session_without_graph_permissions(
    user_dir, chain_fails
) -> None:
    """Tests that a sign-in granted only sign-in scopes is missing them all."""
    status = _session_status(
        {"access_token": "opaque-token", "expires_in": 1800}, "openid profile email"
    )

    assert status.permissions == []
    assert status.missing == list(credentials.REQUIRED_PERMISSIONS)


def test_get_status_returns_none_when_unauthenticated(user_dir, chain_fails) -> None:
    """Tests that status is None with no env credential and no session."""
    assert get_status() is None


def test_get_status_reports_malformed_auth_config(user_dir, chain_fails) -> None:
    """Tests that status reports a corrupt auth.json like login and logout do."""
    (user_dir / "auth.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(ConfigError, match="napt auth login"):
        get_status()


def test_get_access_token_reports_malformed_auth_config(user_dir, chain_fails) -> None:
    """Tests that upload's token lookup reports a corrupt auth.json too."""
    (user_dir / "auth.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(ConfigError, match="napt auth login"):
        get_access_token()


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("not-a-jwt", id="opaque"),
        pytest.param("eyJhbGciOiJSU0EifQ.a2V5.aXY.Y2lwaGVy.dGFn", id="encrypted"),
    ],
)
def test_status_does_not_guess_at_an_unreadable_token(token) -> None:
    """Tests that a token NAPT cannot decode has unknown permissions, rather
    than being reported as missing every required one."""
    status = credentials._status_from_token(token, "service principal")
    assert status.account is None
    assert status.permissions is None
    assert status.missing == []


def test_status_reports_a_readable_token_without_permissions() -> None:
    """Tests that a decoded token that carries no permissions is missing them."""
    status = credentials._status_from_token(_jwt({"appid": "cid"}), "azure cli")
    assert status.permissions == []
    assert status.missing == list(credentials.REQUIRED_PERMISSIONS)


def test_login_canceled_in_broker_explains_hidden_error(user_dir) -> None:
    """Tests that a WAM cancel points at the redirect-URI cause shown in the window."""

    class _Status:
        def __str__(self) -> str:
            return "Response_Status.Status_UserCanceled"

    app = _fake_app(
        interactive={
            "error": "broker_error",
            "error_description": "User canceled the flow. Status: ...",
            "_broker_status": _Status(),
            "correlation_id": "abc-123",
        }
    )
    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=True),
    ):
        with pytest.raises(AuthError, match="canceled") as exc:
            login(client_id="cid", tenant_id="tid")
    msg = str(exc.value)
    assert "AADSTS500113" in msg
    assert "correlation_id abc-123" in msg


def _org_response(domains: list[dict] | None, name: str | None = "Contoso") -> dict:
    """Builds the body Graph returns for the organization query."""
    return {"value": [{"displayName": name, "verifiedDomains": domains or []}]}


def test_login_stores_tenant_domain_and_name(user_dir) -> None:
    """Tests that a successful login records the default domain and display name."""
    app = _fake_app(interactive=_signed_in("a@contoso.com"))
    org = _org_response(
        [
            {"name": "contoso.onmicrosoft.com", "isInitial": True, "isDefault": False},
            {"name": "contoso.com", "isInitial": False, "isDefault": True},
        ]
    )
    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
        requests_mock.Mocker() as m,
    ):
        m.get("https://graph.microsoft.com/v1.0/organization", json=org)
        login(client_id="cid", tenant_id="tid")

    saved = _active_config()
    assert saved is not None
    assert saved.domain == "contoso.com"
    assert saved.display_name == "Contoso"
    assert saved.label == "Contoso (contoso.com)"
    assert m.last_request.headers["Authorization"] == "Bearer opaque-token"


def test_tenant_lookup_goes_through_the_graph_client(user_dir) -> None:
    """Tests that the organization call carries the client's request id."""
    app = _fake_app(interactive=_signed_in("a@contoso.com"))
    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
        requests_mock.Mocker() as m,
    ):
        m.get(
            "https://graph.microsoft.com/v1.0/organization",
            json={
                "value": [
                    {
                        "displayName": "Contoso",
                        "verifiedDomains": [{"name": "contoso.com", "isDefault": True}],
                    }
                ]
            },
        )
        login(client_id="cid", tenant_id="tid")

    assert m.last_request.headers["Authorization"] == "Bearer opaque-token"
    assert m.last_request.headers["client-request-id"]
    saved = _active_config()
    assert saved is not None
    assert saved.label == "Contoso (contoso.com)"


def test_login_without_user_read_leaves_label_empty(user_dir) -> None:
    """Tests that a Graph 403 on /organization never blocks or mislabels login."""
    app = _fake_app(interactive=_signed_in("a@msp.com"))
    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch("napt.auth.credentials._broker_available", return_value=False),
        requests_mock.Mocker() as m,
    ):
        m.get("https://graph.microsoft.com/v1.0/organization", status_code=403)
        status = login(client_id="cid", tenant_id="tid")

    assert status.account == "a@msp.com"
    saved = _active_config()
    assert saved is not None
    assert saved.label is None  # no UPN-domain guess


def test_logout_keeps_tenant_label(user_dir) -> None:
    """Tests that signing out clears the account but keeps the tenant label."""
    _remember(AuthConfig("cid", "tid", "u@x", domain="x.com", display_name="X"))
    app = _fake_app(accounts=[{"username": "u@x"}])
    with patch("napt.auth.credentials._build_public_client", return_value=app):
        logout()
    saved = credentials.load_auth_store().tenants["tid"]
    assert saved.username is None
    assert saved.label == "X (x.com)"


def test_resolve_auth_config_accepts_domain_for_tenant(user_dir) -> None:
    """Tests that --tenant-id may be a remembered tenant's default domain."""
    _remember(
        AuthConfig("cid-a", "tid-a", "a@x", domain="a.com", display_name="A"),
        AuthConfig("cid-b", "tid-b", "b@x", domain="b.com", display_name="B"),
    )
    resolved = resolve_auth_config(tenant_id="A.com")
    assert resolved is not None
    assert resolved.tenant_id == "tid-a"
    assert resolved.client_id == "cid-a"
    assert resolved.username == "a@x"
    # Unknown domains are passed through untouched so the error names them.
    assert resolve_auth_config(tenant_id="nope.com") is None


# ---------------------------------------------------------------------------
# Azure CLI session (OIDC login steps in CI)
# ---------------------------------------------------------------------------


def test_get_access_token_falls_back_to_azure_cli(user_dir, chain_fails) -> None:
    """Tests that an az login session is used when nothing else is configured."""
    with patch("napt.auth.credentials._azure_cli_token", return_value="cli-token"):
        assert get_access_token() == "cli-token"


def test_napt_session_wins_over_azure_cli(user_dir, chain_fails) -> None:
    """Tests that a developer's napt auth login beats a stray az login."""
    _remember(AuthConfig("cid", "tid", "u@x"))
    app = _fake_app(accounts=[{"username": "u@x"}], silent={"access_token": "napt"})
    with (
        patch("napt.auth.credentials._build_public_client", return_value=app),
        patch(
            "napt.auth.credentials._azure_cli_token", return_value="cli-token"
        ) as cli,
    ):
        assert get_access_token() == "napt"
    cli.assert_not_called()


def test_get_status_reports_azure_cli(user_dir, chain_fails) -> None:
    """Tests that status names the Azure CLI as the source and decodes its token."""
    token = _jwt(
        {"appid": "cid", "tid": "tid", "roles": list(credentials.REQUIRED_PERMISSIONS)}
    )
    with patch("napt.auth.credentials._azure_cli_token", return_value=token):
        status = get_status()
    assert status is not None
    assert status.method == "azure cli"
    assert status.missing == []


def _az_answers(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["az"], returncode, stdout, "")


@pytest.fixture
def azure_cli(tmp_path, monkeypatch):
    """An installed Azure CLI signed in as a service principal.

    Tests change ``found``, ``run``, or ``credential`` to vary it. Its token is
    not a JWT, since who is signed in may not depend on reading it.
    """
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    folder = tmp_path / "azure-cli"
    cli = SimpleNamespace(
        found={name: str(folder / name) for name in ("az.cmd", "az")},
        run=MagicMock(return_value=_az_answers("servicePrincipal\n")),
        credential=MagicMock(),
    )
    cli.credential.get_token.return_value.token = "opaque-token"
    with (
        patch("shutil.which", side_effect=lambda name: cli.found.get(name)),
        patch("subprocess.run", side_effect=lambda *a, **k: cli.run(*a, **k)),
        patch("napt.auth.credentials.AzureCliCredential", return_value=cli.credential),
    ):
        yield cli


def test_azure_cli_token_is_none_when_not_installed(azure_cli) -> None:
    """Tests that a machine without the Azure CLI yields None, not an error."""
    azure_cli.found = {}

    assert credentials._azure_cli_token() is None
    azure_cli.run.assert_not_called()


def test_azure_cli_token_is_none_when_signed_out(azure_cli) -> None:
    """Tests that a signed-out Azure CLI yields None, not an error."""
    azure_cli.credential.get_token.side_effect = CredentialUnavailableError("az login")

    assert credentials._azure_cli_token() is None


@pytest.mark.parametrize(
    ("platform", "program"), [("win32", "az.cmd"), ("linux", "az")]
)
def test_azure_cli_token_accepts_service_principal_session(
    azure_cli, monkeypatch, platform, program
) -> None:
    """Tests that a service principal session (azure/login in CI) is used, on
    the Azure CLI's word and without reading the token. The file asked is the
    one azure-identity then gets the token from."""
    monkeypatch.setattr("sys.platform", platform)

    assert credentials._azure_cli_token() == "opaque-token"

    (command,), options = azure_cli.run.call_args
    assert command[:3] == [azure_cli.found[program], "account", "show"]
    assert "user.type" in command
    # Never from the project folder, whose files are not NAPT's to run.
    assert options["cwd"] == os.environ.get("SYSTEMROOT", "/")
    assert not options.get("shell")
    assert options["timeout"]


def test_azure_cli_token_refuses_user_session(azure_cli) -> None:
    """Tests that a person's az login is refused with a pointer to napt auth login."""
    azure_cli.run.return_value = _az_answers("user\n")

    with pytest.raises(AuthError, match="signed in as a user") as exc:
        credentials._azure_cli_token()
    assert "napt auth login" in str(exc.value)


def test_azure_cli_user_session_that_expired_is_still_a_user(azure_cli) -> None:
    """Tests that a person's expired az session is refused as a person's, not
    blamed on a service principal's secret."""
    azure_cli.run.return_value = _az_answers("user\n")
    azure_cli.credential.get_token.side_effect = ClientAuthenticationError(
        "AADSTS700082: The refresh token has expired due to inactivity"
    )

    with pytest.raises(AuthError, match="signed in as a user"):
        credentials._azure_cli_token()


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param({"return_value": _az_answers("\n")}, id="no-answer"),
        pytest.param({"return_value": _az_answers("robot\n")}, id="unknown-type"),
        pytest.param({"return_value": _az_answers("user", 1)}, id="az-fails"),
        pytest.param({"side_effect": OSError("gone")}, id="cannot-start"),
        pytest.param({"side_effect": subprocess.TimeoutExpired("az", 1)}, id="hangs"),
    ],
)
def test_azure_cli_token_refuses_a_session_it_cannot_identify(
    azure_cli, outcome
) -> None:
    """Tests that a session the Azure CLI does not identify is refused for that
    reason, rather than used or reported as a person's sign-in."""
    azure_cli.run.configure_mock(**outcome)

    with pytest.raises(AuthError, match="did not say") as exc:
        credentials._azure_cli_token()
    message = str(exc.value)
    assert "signed in as a user" not in message
    assert "AZURE_CLIENT_ID" in message
    assert "napt auth login" in message
    assert "opaque-token" not in message


def test_azure_cli_in_the_current_directory_is_not_run(azure_cli) -> None:
    """Tests that an az in the project folder, which a Windows search finds
    before the installed one, is refused before anything runs it."""
    azure_cli.found = {name: str(Path(name)) for name in ("az.cmd", "az")}

    with pytest.raises(ConfigError, match="Refusing to run"):
        credentials._azure_cli_token()
    azure_cli.run.assert_not_called()
    azure_cli.credential.get_token.assert_not_called()


def test_azure_cli_failure_is_logged(azure_cli) -> None:
    """Tests that why the Azure CLI gave no answer is in the verbose log."""
    azure_cli.run.return_value = subprocess.CompletedProcess(
        ["az"], 1, "", "ERROR: The subscription is disabled\n"
    )
    logger = MagicMock()

    with (
        patch("napt.auth.credentials.get_global_logger", return_value=logger),
        pytest.raises(AuthError, match="did not say"),
    ):
        credentials._azure_cli_token()

    (prefix, message), _ = logger.verbose.call_args
    assert prefix == "AUTH"
    assert "exit 1" in message
    assert "The subscription is disabled" in message


# ---------------------------------------------------------------------------
# Configured but rejected credentials
# ---------------------------------------------------------------------------


def test_rejected_service_principal_is_reported(user_dir, monkeypatch) -> None:
    """Tests that AZURE_* variables that Entra rejects (an expired client
    secret) are reported as such, not as 'Not authenticated'."""
    monkeypatch.setenv("AZURE_CLIENT_SECRET", "s")
    cred = MagicMock()
    cred.get_token.side_effect = ClientAuthenticationError(
        "AADSTS7000222: The provided client secret keys are expired"
    )
    with patch("napt.auth.credentials.get_credential", return_value=cred):
        with pytest.raises(AuthError, match="AADSTS7000222") as exc:
            get_access_token()
    message = str(exc.value)
    assert "rejected" in message
    assert "AZURE_CLIENT_SECRET" in message
    assert "Not authenticated" not in message


def test_rejected_service_principal_fails_status_too(user_dir, monkeypatch) -> None:
    """Tests that napt auth status reports the rejection instead of
    falling through to 'not signed in'."""
    monkeypatch.setenv("AZURE_CLIENT_SECRET", "s")
    cred = MagicMock()
    cred.get_token.side_effect = ClientAuthenticationError("AADSTS7000215 invalid")
    with patch("napt.auth.credentials.get_credential", return_value=cred):
        with pytest.raises(AuthError, match="AADSTS7000215"):
            get_status()


def test_azure_cli_token_reports_a_session_that_cannot_issue_a_token(azure_cli) -> None:
    """Tests that an az session whose token request Entra rejects (an
    expired service principal secret) is an error, not a silent None."""
    azure_cli.credential.get_token.side_effect = ClientAuthenticationError(
        "AADSTS7000222: The provided client secret keys are expired"
    )
    with pytest.raises(AuthError, match="AADSTS7000222") as exc:
        credentials._azure_cli_token()
    assert "az login" in str(exc.value)
