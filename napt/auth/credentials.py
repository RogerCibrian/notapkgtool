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

"""Microsoft Graph authentication for NAPT.

Every command that talks to Intune (`napt upload`, `napt promote apply`,
`napt promote plan --reconcile/--check-drift`) calls
[get_access_token][napt.auth.credentials.get_access_token] once. The token comes
from the first source that works:

Non-interactive (CI/CD):
    1. EnvironmentCredential: service principal via AZURE_CLIENT_ID,
        AZURE_TENANT_ID and either AZURE_CLIENT_SECRET or
        AZURE_CLIENT_CERTIFICATE_PATH.

Interactive (a person at a terminal):
    2. The active tenant's session established earlier with
        `napt auth login`. Tokens are cached by MSAL in an OS-encrypted store
        (DPAPI on Windows, Keychain on macOS, libsecret on Linux) and
        refreshed silently; the browser or Windows broker is only
        opened by `napt auth login` itself, never by `napt upload`. Several
        tenants can be signed in at once; `napt auth login --tenant-id`
        switches the active one.

CI/CD through a login step:
    3. AzureCliCredential: an existing `az login` session signed in as a
        service principal, which is what OIDC login steps such as GitHub
        Actions `azure/login` leave behind. Recommended over client secrets
        when the CI platform supports it: no secret to store or rotate.
        Last in the chain so a developer's `napt auth login` always wins,
        and a session signed in as a person is refused rather than used,
        since its token belongs to the Azure CLI's own application.

`napt auth login` uses the authorization code flow with PKCE against a
loopback redirect or, on Windows when the MSAL broker runtime is
installed, the Web Account Manager (WAM) broker, which gives single
sign-on with accounts known to Windows, honors device-based Conditional
Access, and keeps refresh tokens device-bound. The broker needs an
interactive Windows session; scheduled tasks, services, and SSH sessions
should use a service principal or OIDC instead.

Requires a NAPT app registration in Microsoft Entra ID with the
`DeviceManagementApps.ReadWrite.All` and `Group.Read.All` Microsoft Graph
permissions (application permissions for CI/CD, delegated for interactive
use). See the authentication documentation for setup instructions.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from azure.core.exceptions import ClientAuthenticationError
from azure.identity import (
    AzureCliCredential,
    CredentialUnavailableError,
    EnvironmentCredential,
)
import msal
import msal_extensions

from napt.auth.spec import REQUIRED_PERMISSIONS
from napt.exceptions import AuthError, ConfigError, NAPTError
from napt.files import write_text_atomic
from napt.graph.client import DIRECTORY_BASE, auth_headers, graph_request
from napt.logging import get_global_logger
from napt.programs import find_program

_GRAPH_RESOURCE = "https://graph.microsoft.com/"
_DEFAULT_SCOPE = ".default"
GRAPH_SCOPES = [f"{_GRAPH_RESOURCE}{_DEFAULT_SCOPE}"]

# OIDC scopes MSAL requests on every sign-in; not Graph permissions.
_OIDC_SCOPES = {"openid", "profile", "email", "offline_access"}

# azure-identity logs a WARNING every time the non-interactive chain comes up
# empty, which is the normal path for a signed-in developer. NAPT reports the
# outcome itself, so keep the library quiet below ERROR.
logging.getLogger("azure.identity").setLevel(logging.ERROR)

AUTHORITY_BASE = "https://login.microsoftonline.com"
_AUTH_CONFIG_FILENAME = "auth.json"
# Seconds the best-effort tenant name lookup may spend, retries included.
_TENANT_LOOKUP_BUDGET = 15.0
_TOKEN_CACHE_FILENAME = "token_cache.bin"
# Seconds before NAPT gives up on the Azure CLI saying who is signed in. On
# Windows the wait can be longer: az.cmd starts Python, which outlives it.
_AZURE_CLI_TIMEOUT = 30

# Seconds `napt auth login` waits for the browser round-trip before giving up.
LOGIN_TIMEOUT = 300

_HINT_NOT_LOGGED_IN = (
    "Not authenticated.\n\n"
    "  Interactive:  run 'napt auth login'\n"
    "  CI/CD:        set AZURE_CLIENT_ID, AZURE_TENANT_ID and either\n"
    "                AZURE_CLIENT_SECRET / AZURE_CLIENT_CERTIFICATE_PATH,\n"
    "                or sign in with 'az login' (e.g. azure/login in CI)\n"
)

_HINT_SERVICE_PRINCIPAL_REJECTED = (
    "Entra ID rejected the service principal credential from AZURE_CLIENT_ID,\n"
    "AZURE_TENANT_ID and AZURE_CLIENT_SECRET (or AZURE_CLIENT_CERTIFICATE_PATH).\n"
    "A client secret expires: create a new one on the app registration and\n"
    "update the value where the pipeline stores it.\n\n"
    "Entra ID said: {error}\n"
)

_HINT_AZURE_CLI_REJECTED = (
    "The Azure CLI session could not get a Microsoft Graph token. The service\n"
    "principal it signed in with may have an expired secret; sign in again\n"
    "with 'az login' using a current one.\n\n"
    "Azure CLI said: {error}\n"
)

_HINT_AZURE_CLI_USER = (
    "Found an Azure CLI session signed in as a user. NAPT uses Azure CLI\n"
    "sessions only for service principals (CI/CD, e.g. azure/login with the\n"
    "NAPT app registration's client ID). For interactive use, run\n"
    "'napt auth login'.\n"
)

_HINT_AZURE_CLI_UNIDENTIFIED = (
    "Found an Azure CLI session, but 'az account show' did not say whether it\n"
    "is signed in as a service principal or as a user. NAPT uses Azure CLI\n"
    "sessions only for service principals, so it did not use this one.\n\n"
    "  CI/CD:        sign in again with 'az login', or set AZURE_CLIENT_ID,\n"
    "                AZURE_TENANT_ID and either AZURE_CLIENT_SECRET or\n"
    "                AZURE_CLIENT_CERTIFICATE_PATH\n"
    "  Interactive:  run 'napt auth login'\n"
)

_HINT_SESSION_EXPIRED = (
    "Your sign-in session has expired or was revoked. "
    "Run 'napt auth login' to sign in again.\n"
)

_HINT_NO_CLIENT_CONFIG = (
    "No app registration configured for interactive sign-in.\n\n"
    "Run: napt auth login --tenant-id <id> --client-id <id>\n"
    "(The IDs are remembered for later logins.)\n"
)

_HINT_LOGIN_FAILED = (
    "Interactive sign-in failed.\n\n"
    "Common causes:\n"
    "  - Missing redirect URI: the app registration needs a 'Mobile and\n"
    "    desktop applications' platform with redirect URI http://localhost\n"
    "    (and ms-appx-web://Microsoft.AAD.BrokerPlugin/<client-id> for the\n"
    "    Windows broker).\n"
    "  - Delegated permissions not consented: add the delegated\n"
    f"    {' and '.join(REQUIRED_PERMISSIONS)} permissions\n"
    "    and grant admin consent.\n"
    "  - Wrong client ID or tenant ID: check 'napt auth status'.\n"
    "  - Browser showed 'localhost refused to connect': the sign-in took\n"
    "    longer than the listener waited, or a proxy is not bypassing\n"
    "    localhost. Retry, or retry with --no-broker / without a proxy.\n"
)

_HINT_LOGIN_CANCELED = (
    "Sign-in was canceled before it completed.\n\n"
    "If the sign-in window showed an error such as AADSTS500113 or\n"
    "AADSTS50011, the app registration is missing a redirect URI: add\n"
    "http://localhost and ms-appx-web://Microsoft.AAD.BrokerPlugin/<client-id>\n"
    "under Authentication -> Mobile and desktop applications, then retry.\n"
    "Otherwise just run 'napt auth login' again.\n"
)


@dataclass(frozen=True)
class AuthConfig:
    """One tenant's interactive sign-in settings.

    Attributes:
        client_id: Application (client) ID of the NAPT app registration in
            this tenant.
        tenant_id: Directory (tenant) ID the sign-in is scoped to.
        username: Account that signed in last (UPN), or ``None`` before the
            first login. Selects the right cached account when several
            tenants are signed in.
        domain: The tenant's default verified domain (e.g. ``contoso.com``),
            looked up from Graph at login; ``None`` when the lookup was not
            possible.
        display_name: The tenant's organization display name, looked up
            alongside ``domain``.
    """

    client_id: str
    tenant_id: str
    username: str | None = None
    domain: str | None = None
    display_name: str | None = None

    @property
    def label(self) -> str | None:
        """Human-readable tenant label: ``"Contoso (contoso.com)"``, or ``None``."""
        if self.domain and self.display_name:
            return f"{self.display_name} ({self.domain})"
        return self.display_name or self.domain


@dataclass
class AuthStore:
    """Everything `napt auth login` remembers, keyed by tenant.

    Attributes:
        active: Tenant ID that commands use, or ``None`` before the first
            login.
        tenants: Known tenants by tenant ID.
    """

    active: str | None = None
    tenants: dict[str, AuthConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class AuthStatus:
    """What `napt auth status` reports about the current credential.

    Attributes:
        method: Human-readable credential source, e.g. ``"service principal"``
            or ``"interactive (broker)"``.
        account: Signed-in user (UPN) for an interactive session, or the
            client ID for a service principal.
        tenant_id: Tenant the token was issued for.
        client_id: App registration the token was issued to.
        expires_at: Access token expiry.
        permissions: Graph permissions the token carries: delegated scopes
            or application roles. ``None`` when they are unknown.

    An interactive session is described by what MSAL reports about it. A
    service principal's sign-in reports nothing of the kind, so its fields
    come from decoding the token, and are ``None`` when that fails.
    """

    method: str
    account: str | None = None
    tenant_id: str | None = None
    client_id: str | None = None
    expires_at: datetime | None = None
    permissions: list[str] | None = field(default_factory=list)

    @property
    def missing(self) -> list[str]:
        """Required Graph permissions known to be absent; empty if unknown."""
        if self.permissions is None:
            return []
        return [p for p in REQUIRED_PERMISSIONS if p not in self.permissions]


@dataclass(frozen=True)
class _Credential:
    """A Graph access token, with the status that describes it."""

    token: str = field(repr=False)
    status: AuthStatus


# ---------------------------------------------------------------------------
# Config and cache locations
# ---------------------------------------------------------------------------


def _user_data_dir() -> Path:
    """Returns NAPT's per-user data directory.

    Windows: ``%LOCALAPPDATA%/napt``. macOS: ``~/Library/Application
    Support/napt``. Elsewhere: ``$XDG_CONFIG_HOME/napt`` or ``~/.config/napt``.
    ``NAPT_USER_DIR`` overrides all of these.
    """
    override = os.environ.get("NAPT_USER_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "napt"
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "napt"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            return Path(xdg) / "napt"
    return Path.home() / ".config" / "napt"


def _auth_config_path() -> Path:
    return _user_data_dir() / _AUTH_CONFIG_FILENAME


def _token_cache_path() -> Path:
    return _user_data_dir() / _TOKEN_CACHE_FILENAME


def load_auth_store() -> AuthStore:
    """Reads what previous `napt auth login` runs remembered.

    Returns:
        The saved store, empty when no login has been run yet.

    Raises:
        ConfigError: If the file exists but is unreadable or malformed.
    """
    path = _auth_config_path()
    if not path.exists():
        return AuthStore()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        tenants = {
            tenant_id: AuthConfig(
                client_id=entry["client_id"],
                tenant_id=tenant_id,
                username=entry.get("username"),
                domain=entry.get("domain"),
                display_name=entry.get("display_name"),
            )
            for tenant_id, entry in data.get("tenants", {}).items()
        }
        return AuthStore(active=data.get("active"), tenants=tenants)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        raise ConfigError(
            f"Cannot read saved auth config {path}: {err}. "
            "Delete the file and run 'napt auth login' again."
        ) from err


def _save_auth_store(store: AuthStore) -> Path:
    path = _auth_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "active": store.active,
        "tenants": {
            tenant_id: {
                "client_id": cfg.client_id,
                "username": cfg.username,
                "domain": cfg.domain,
                "display_name": cfg.display_name,
            }
            for tenant_id, cfg in store.tenants.items()
        },
    }
    write_text_atomic(path, json.dumps(payload, indent=2) + "\n")
    return path


def resolve_auth_config(
    tenant_id: str | None = None, client_id: str | None = None
) -> AuthConfig | None:
    """Determines the tenant and app registration for interactive sign-in.

    The tenant is ``tenant_id`` or the active one from the last login;
    ``tenant_id`` may also be the default domain of a remembered tenant
    (``contoso.com``), which is mapped back to its ID. The client ID is
    ``client_id`` or the one remembered for that tenant. The remembered
    username carries over only when the client ID is unchanged, since a
    different app registration means a different cached session.
    ``AZURE_*`` environment variables are deliberately not consulted: they
    describe a non-interactive credential, not which app a person signs in
    to.

    Args:
        tenant_id: Explicit tenant ID or remembered domain (from
            ``--tenant-id``).
        client_id: Explicit client ID (from ``--client-id``).

    Returns:
        The resolved config, or ``None`` if the tenant or client ID is still
        unknown.

    Raises:
        ConfigError: If a saved config file exists but is malformed.
    """
    store = load_auth_store()
    tenant = tenant_id or store.active
    if not tenant:
        return None
    if tenant not in store.tenants:
        by_domain = {
            cfg.domain.lower(): tid for tid, cfg in store.tenants.items() if cfg.domain
        }
        tenant = by_domain.get(tenant.lower(), tenant)
    known = store.tenants.get(tenant)
    client = client_id or (known.client_id if known else None)
    if not client:
        return None
    username = known.username if known and known.client_id == client else None
    return AuthConfig(
        client_id=client,
        tenant_id=tenant,
        username=username,
        domain=known.domain if known else None,
        display_name=known.display_name if known else None,
    )


# ---------------------------------------------------------------------------
# Token inspection
# ---------------------------------------------------------------------------


def _decode_claims(token: str) -> dict[str, Any]:
    """Extracts the payload claims of a JWT without validating it.

    For display only: Graph access tokens are not guaranteed to stay
    decodable, so nothing NAPT does may depend on these values. Returns an
    empty dict when the token is not a readable JWT.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, UnicodeDecodeError):
        return {}


def _status_from_token(token: str, method: str) -> AuthStatus:
    """Describes a service principal's token by decoding it."""
    claims = _decode_claims(token)
    if not claims:
        return AuthStatus(method=method, permissions=None)
    client_id = claims.get("appid") or claims.get("azp")
    exp = claims.get("exp")
    return AuthStatus(
        method=method,
        account=client_id,
        tenant_id=claims.get("tid"),
        client_id=client_id,
        expires_at=(
            datetime.fromtimestamp(exp, tz=UTC)
            if isinstance(exp, (int, float))
            else None
        ),
        permissions=sorted(claims.get("roles") or []),
    )


# ---------------------------------------------------------------------------
# Non-interactive chain (azure-identity)
# ---------------------------------------------------------------------------


def get_credential() -> EnvironmentCredential:
    """Builds the service principal credential from environment variables.

    Reads ``AZURE_CLIENT_ID``, ``AZURE_TENANT_ID`` and either
    ``AZURE_CLIENT_SECRET`` or ``AZURE_CLIENT_CERTIFICATE_PATH``, and uses
    the `.default` scope, suitable for application permissions.

    Returns:
        The environment-backed credential; acquiring a token from it fails
        with CredentialUnavailableError when the variables are not all set
        and with ClientAuthenticationError when Entra ID rejects them.
    """
    return EnvironmentCredential()


def _describe_noninteractive_method() -> str:
    if os.environ.get("AZURE_CLIENT_CERTIFICATE_PATH"):
        return "service principal (certificate)"
    return "service principal"


def _service_principal_token() -> str | None:
    """Returns a Graph token from the ``AZURE_*`` variables, or ``None``.

    ``None`` means the variables are not (all) set, so the chain moves on.
    Variables that are set but that Entra ID rejects, such as an expired
    client secret, are an error: moving on would report "Not
    authenticated" for a credential that is configured and wrong.

    Raises:
        AuthError: If Entra ID rejects the configured credential.
    """
    try:
        return get_credential().get_token(*GRAPH_SCOPES).token
    except CredentialUnavailableError:
        return None
    except ClientAuthenticationError as err:
        raise AuthError(_HINT_SERVICE_PRINCIPAL_REJECTED.format(error=err)) from err


def _azure_cli_session_type(az: str) -> str:
    """Asks the Azure CLI what kind of account its session belongs to.

    Args:
        az: Path to the Azure CLI.

    Returns:
        ``"servicePrincipal"`` or ``"user"``, or an empty string when the
        Azure CLI gives no answer.
    """
    logger = get_global_logger()
    command = [az, "account", "show", "--query", "user.type", "--output", "tsv"]
    try:
        completed = subprocess.run(
            command,
            # A folder of the operating system's, as azure-identity uses, so
            # nothing in the user's project can take part.
            cwd=os.environ.get("SYSTEMROOT", "/"),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_AZURE_CLI_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        logger.verbose("AUTH", f"Cannot ask the Azure CLI: {err}")
        return ""
    if completed.returncode != 0:
        logger.verbose(
            "AUTH",
            f"az account show failed (exit {completed.returncode}): "
            f"{completed.stderr.strip() or 'no error output'}",
        )
        return ""
    return completed.stdout.strip()


def _azure_cli_token() -> str | None:
    """Returns a Graph token from an ``az login`` service principal session.

    ``None`` covers the Azure CLI being unavailable: not installed or not
    signed in. A session that exists but cannot get a Graph token (Entra
    ID rejects the service principal, say for an expired secret) is an
    error, so it is not reported as "Not authenticated". A session signed
    in as a person is refused: its token is issued to the Azure CLI's own
    application, so Entra and Intune would attribute NAPT's actions to that
    app rather than the NAPT registration. So is a session the Azure CLI
    does not identify, since it may be a person's.

    Raises:
        AuthError: If the Azure CLI session cannot get a token, is signed
            in as a user, or is not identified.
        ConfigError: If the ``az`` found is in the current directory.
    """
    # The names azure-identity looks for, so both use the same file.
    names = ("az.cmd", "az") if sys.platform == "win32" else ("az",)
    az = find_program(*names)
    if az is None:
        return None
    # Asked before the token, so a person's expired session is not reported
    # as a service principal's rejected secret.
    session_type = _azure_cli_session_type(az)
    if session_type == "user":
        raise AuthError(_HINT_AZURE_CLI_USER)
    try:
        token = AzureCliCredential().get_token(*GRAPH_SCOPES).token
    except CredentialUnavailableError:
        return None
    except ClientAuthenticationError as err:
        raise AuthError(_HINT_AZURE_CLI_REJECTED.format(error=err)) from err
    if session_type != "servicePrincipal":
        raise AuthError(_HINT_AZURE_CLI_UNIDENTIFIED)
    return token


# ---------------------------------------------------------------------------
# Interactive session (MSAL)
# ---------------------------------------------------------------------------


def _broker_available() -> bool:
    """Whether the Windows broker (WAM) runtime is importable."""
    if sys.platform != "win32":
        return False
    try:
        import pymsalruntime  # noqa: F401  # pyright: ignore[reportMissingImports]
    except ImportError:
        return False
    return True


def _build_token_cache() -> msal_extensions.PersistedTokenCache:
    """Opens NAPT's OS-encrypted token cache, creating the directory if needed."""
    path = _token_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        persistence = msal_extensions.build_encrypted_persistence(str(path))
    except Exception as err:  # msal_extensions raises platform-specific types
        raise AuthError(
            f"Cannot open an encrypted token cache at {path}: {err}\n"
            "Interactive sign-in needs the OS credential store (DPAPI, "
            "Keychain, or libsecret). Use a service principal instead."
        ) from err
    return msal_extensions.PersistedTokenCache(persistence)


def _build_public_client(
    config: AuthConfig, *, use_broker: bool
) -> msal.PublicClientApplication:
    return msal.PublicClientApplication(
        config.client_id,
        authority=f"{AUTHORITY_BASE}/{config.tenant_id}",
        token_cache=_build_token_cache(),
        enable_broker_on_windows=use_broker,
    )


def msal_error(result: dict[str, Any]) -> str:
    """Summarizes a failed MSAL token result as ``code: first line``.

    Args:
        result: The dict MSAL returns when no access token was issued.

    Returns:
        The error code followed by the first line of its description.

    """
    code = result.get("error", "unknown_error")
    description = str(result.get("error_description", "")).splitlines()
    return f"{code}: {description[0]}" if description else str(code)


def _cache_entry(app: msal.PublicClientApplication, token: str) -> dict[str, Any]:
    """Returns MSAL's cache entry for an access token, empty if it has none."""
    kind = msal.TokenCache.CredentialType.ACCESS_TOKEN
    return next(
        (entry for entry in app.token_cache.search(kind) if entry["secret"] == token),
        {},
    )


def _permissions_from_scope(scope: str) -> list[str] | None:
    """Returns the Graph permissions named in a scope string.

    Args:
        scope: Space-separated scopes, as MSAL reports or caches them.

    Returns:
        The permission names, or ``None`` when they are unknown: there is no
        scope, or it only repeats what NAPT asked for. MSAL records that when
        Entra ID leaves the scope out of its answer, and ``.default`` names no
        permission.
    """
    names = {name.removeprefix(_GRAPH_RESOURCE) for name in scope.split()}
    if not names or names - _OIDC_SCOPES == {_DEFAULT_SCOPE}:
        return None
    return sorted(names - _OIDC_SCOPES - {_DEFAULT_SCOPE})


def _session_credential(
    app: msal.PublicClientApplication,
    result: dict[str, Any],
    config: AuthConfig,
    *,
    broker: bool,
) -> _Credential:
    """Describes an interactive session by what MSAL reports about it.

    The access token itself stays unread: Entra ID's guidance is that a
    client treats it as opaque. A new or refreshed token comes with its
    scopes and usually the ID token claims. One taken from MSAL's cache
    comes with neither, but its cache entry has the scopes and the tenant.

    Args:
        app: The client that produced ``result``.
        result: MSAL's successful token result.
        config: Settings the session was signed in with; they fill in what
            MSAL does not report.
        broker: Whether the Windows broker was used.

    Returns:
        The access token and the status that describes the session.
    """
    token = result["access_token"]
    claims = result.get("id_token_claims") or {}
    entry = _cache_entry(app, token)
    lifetime = result.get("expires_in")
    return _Credential(
        token=token,
        status=AuthStatus(
            method=_interactive_method(broker),
            account=(
                claims.get("preferred_username") or claims.get("upn") or config.username
            ),
            tenant_id=claims.get("tid") or entry.get("realm") or config.tenant_id,
            client_id=config.client_id,
            expires_at=(
                datetime.now(UTC) + timedelta(seconds=int(lifetime))
                if lifetime is not None
                else None
            ),
            permissions=_permissions_from_scope(
                result.get("scope") or entry.get("target") or ""
            ),
        ),
    )


def _acquire_silent(config: AuthConfig, *, use_broker: bool) -> _Credential | None:
    """Returns the tenant's cached or refreshed session, or ``None``.

    ``None`` means no session for this tenant is cached (no login yet, or a
    different app registration than the one signed in with). A session that
    can no longer be refreshed raises AuthError instead, since that needs a
    new login rather than a different credential.
    """
    if config.username is None:
        return None
    app = _build_public_client(config, use_broker=use_broker)
    accounts = app.get_accounts(username=config.username)
    if not accounts:
        return None
    result = app.acquire_token_silent_with_error(GRAPH_SCOPES, account=accounts[0])
    if not result or "access_token" not in result:
        detail = msal_error(result) if result else "no token"
        raise AuthError(f"{_HINT_SESSION_EXPIRED}Details: {detail}")
    return _session_credential(app, result, config, broker=use_broker)


def _interactive_method(broker: bool) -> str:
    return "interactive (broker)" if broker else "interactive (browser)"


def remember_tenant(config: AuthConfig) -> Path:
    """Records ``config`` in the auth store as the active tenant.

    Args:
        config: Tenant and client settings to store; replaces any entry
            for the same tenant.

    Returns:
        Path of the auth store file that was written.

    """
    store = load_auth_store()
    store.tenants[config.tenant_id] = config
    store.active = config.tenant_id
    return _save_auth_store(store)


def _lookup_tenant(token: str) -> tuple[str | None, str | None]:
    """Fetches the tenant's default domain and display name from Graph.

    Best effort: needs the delegated ``User.Read`` permission (present on
    new app registrations by default). Any failure yields ``(None, None)``
    rather than blocking sign-in -- the label is a convenience for
    `napt auth status`, never a source of truth.

    Returns:
        ``(domain, display_name)`` with either element ``None`` when unknown.
    """
    logger = get_global_logger()
    try:
        body = graph_request(
            "GET",
            f"{DIRECTORY_BASE}/organization?$select=displayName,verifiedDomains",
            "tenant lookup",
            auth_headers(token),
            deadline=time.monotonic() + _TENANT_LOOKUP_BUDGET,
        )
    except (NAPTError, ValueError) as err:
        # ValueError: a 200 whose body is not JSON.
        logger.verbose("AUTH", f"Tenant name lookup skipped: {err}")
        return None, None
    orgs = body.get("value") or []
    if not orgs:
        return None, None
    org = orgs[0]
    domains = org.get("verifiedDomains") or []
    default = next((d.get("name") for d in domains if d.get("isDefault")), None)
    return default, org.get("displayName") or None


def _with_tenant_label(config: AuthConfig, token: str) -> AuthConfig:
    """Fills in the tenant label from Graph when ``config`` lacks one."""
    if config.domain or config.display_name:
        return config
    domain, display_name = _lookup_tenant(token)
    return replace(config, domain=domain, display_name=display_name)


def login(
    *,
    tenant_id: str | None = None,
    client_id: str | None = None,
    use_broker: bool = True,
) -> AuthStatus:
    """Signs in to a tenant and makes it the active one.

    If the tenant already has a usable cached session, it is reused silently
    -- so ``napt auth login --tenant-id <id>`` switches between signed-in
    tenants without a prompt. Otherwise the Windows broker (when the MSAL
    broker runtime is installed and ``use_broker`` is true) or the system
    browser opens, and the resulting account is stored in NAPT's
    encrypted token cache. The tenant, client ID, and signed-in username are
    remembered so later logins need no arguments.

    Args:
        tenant_id: Tenant ID; defaults to the active tenant.
        client_id: App registration client ID; overrides the one remembered
            for the tenant.
        use_broker: Prefer the OS broker over a browser when available.

    Returns:
        Status of the token now in use, including any missing permissions.

    Raises:
        AuthError: If no app registration is configured or the sign-in fails.
        ConfigError: If the saved auth config is malformed.
    """
    logger = get_global_logger()

    config = resolve_auth_config(tenant_id, client_id)
    if config is None:
        raise AuthError(_HINT_NO_CLIENT_CONFIG)

    broker = use_broker and _broker_available()

    try:
        cached = _acquire_silent(config, use_broker=broker)
    except AuthError as err:
        logger.verbose("AUTH", f"Cached session unusable, signing in again: {err}")
        cached = None
    if cached is not None:
        remember_tenant(_with_tenant_label(config, cached.token))
        logger.info(
            "AUTH",
            f"Reusing signed-in session for {config.username} "
            f"in tenant {config.tenant_id}",
        )
        return cached.status

    app = _build_public_client(config, use_broker=broker)
    logger.verbose(
        "AUTH",
        f"Signing in to tenant {config.tenant_id} as app {config.client_id} "
        f"({'broker' if broker else 'browser'})",
    )

    def _announce(ui: str = "browser", **_: Any) -> None:
        if ui == "broker":
            print("A sign-in window will open. Choose your work account.")
        else:
            print("Opening your browser to sign in...")

    try:
        result = app.acquire_token_interactive(
            GRAPH_SCOPES,
            prompt="select_account",
            timeout=LOGIN_TIMEOUT,
            parent_window_handle=(
                msal.PublicClientApplication.CONSOLE_WINDOW_HANDLE if broker else None
            ),
            on_before_launching_ui=_announce,
        )
    except Exception as err:  # MSAL surfaces transport/broker failures as raw errors
        raise AuthError(f"{_HINT_LOGIN_FAILED}Details: {err}") from err

    if "access_token" not in result:
        logger.debug("AUTH", f"MSAL interactive response: {result}")
        detail = msal_error(result)
        if result.get("correlation_id"):
            detail += f" (correlation_id {result['correlation_id']})"
        # _broker_status is a pymsalruntime enum; compare by name.
        canceled = str(result.get("_broker_status", "")).endswith("Status_UserCanceled")
        hint = _HINT_LOGIN_CANCELED if canceled else _HINT_LOGIN_FAILED
        raise AuthError(f"{hint}Details: {detail}")

    # Without the remembered username: the user may have picked another account.
    credential = _session_credential(
        app, result, replace(config, username=None), broker=broker
    )
    signed_in = AuthConfig(
        client_id=config.client_id,
        tenant_id=config.tenant_id,
        username=credential.status.account,
    )
    saved_to = remember_tenant(_with_tenant_label(signed_in, credential.token))
    logger.verbose("AUTH", f"Saved sign-in settings to {saved_to}")
    return credential.status


def logout(*, all_tenants: bool = False) -> list[str]:
    """Removes cached interactive sessions.

    Signs the active tenant's account out of NAPT's token cache (and the OS
    broker, when it was used). With ``all_tenants``, every remembered tenant
    is signed out. Client and tenant IDs are kept so the next
    `napt auth login` needs no arguments.

    Args:
        all_tenants: Sign out of every remembered tenant, not just the
            active one.

    Returns:
        Tenant IDs that had a session removed (empty if none was cached).

    Raises:
        AuthError: If the OS-encrypted token cache cannot be opened.
        ConfigError: If the saved auth config is malformed.
    """
    store = load_auth_store()
    if all_tenants:
        targets = list(store.tenants.values())
    else:
        active = store.tenants.get(store.active or "")
        targets = [active] if active else []

    signed_out: list[str] = []
    broker = _broker_available()
    for config in targets:
        if config.username is None:
            continue
        app = _build_public_client(config, use_broker=broker)
        accounts = app.get_accounts(username=config.username)
        for account in accounts:
            app.remove_account(account)
        store.tenants[config.tenant_id] = replace(config, username=None)
        if accounts:
            signed_out.append(config.tenant_id)
    if targets:
        _save_auth_store(store)
    return signed_out


def _resolve_credential() -> _Credential | None:
    """Walks the credential chain once and returns the first that works.

    The order is the service principal from ``AZURE_*`` variables, then the
    session saved by `napt auth login`, then an Azure CLI session. Both
    [get_status][napt.auth.credentials.get_status] and
    [get_access_token][napt.auth.credentials.get_access_token] use this
    walk, so what status reports is what upload does.

    Returns:
        The access token and its status, or ``None`` when nothing is
            configured or signed in.

    Raises:
        AuthError: If a credential is configured but fails (a saved session
            that can no longer be refreshed, ``AZURE_*`` variables that
            Entra ID rejects, an Azure CLI session that cannot issue a token).
        ConfigError: If the saved auth config file is malformed.
    """
    token = _service_principal_token()
    if token is not None:
        method = _describe_noninteractive_method()
        return _Credential(token, _status_from_token(token, method))

    config = resolve_auth_config()
    if config is not None:
        session = _acquire_silent(config, use_broker=_broker_available())
        if session is not None:
            return session

    token = _azure_cli_token()
    if token is not None:
        return _Credential(token, _status_from_token(token, "azure cli"))
    return None


def get_status() -> AuthStatus | None:
    """Reports which credential NAPT would use right now, or ``None``.

    Resolves a token exactly as
    [get_access_token][napt.auth.credentials.get_access_token] does, so
    the answer reflects what `napt upload` will do.

    Returns:
        The current credential's status, or ``None`` when nothing is
        configured or signed in.

    Raises:
        AuthError: If a credential is configured but fails (for example, a
            saved session that can no longer be refreshed, or ``AZURE_*``
            variables that Entra ID rejects).
        ConfigError: If the saved auth config file is malformed.
    """
    credential = _resolve_credential()
    return credential.status if credential is not None else None


def get_access_token() -> str:
    """Acquires a Microsoft Graph access token.

    Tries the non-interactive chain from
    [get_credential][napt.auth.credentials.get_credential] first, then the session
    saved by `napt auth login`, then an existing Azure CLI (`az login`)
    session. Never opens a browser: an interactive user who has not logged
    in is told to run `napt auth login`.

    Returns:
        Bearer token string for use in Authorization headers.

    Raises:
        AuthError: If no credential is available, a configured one is
            rejected (``AZURE_*`` variables with an expired secret, an
            Azure CLI session that cannot get a token), or the saved
            session can no longer be refreshed, with guidance on what to
            do.
        ConfigError: If the saved auth config file is malformed.

    Example:
        Get a token and use it in a request:
            ```python
            from napt.auth.credentials import get_access_token

            token = get_access_token()
            headers = {"Authorization": f"Bearer {token}"}
            ```

    """
    credential = _resolve_credential()
    if credential is None:
        raise AuthError(_HINT_NOT_LOGGED_IN)
    return credential.token
