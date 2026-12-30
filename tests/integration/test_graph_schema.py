"""Checks the Graph calls NAPT makes against Microsoft's published schema.

Unit tests answer Graph calls with responses written by hand, so a property
name that is wrong in the code is wrong in the test too. These tests run the
real functions, record each request, and look every path, query, and body
property up in the schema Graph publishes for the API version the request
goes to. The schema is public, so no tenant or credential is needed.

A new Graph call has to be driven by one of the helpers below; the last test
fails until it is. A response property it reads goes in RESPONSE_PROPERTIES.
"""

from __future__ import annotations

import ast
import json as jsonlib
from pathlib import Path
import re
import sys
from unittest.mock import patch
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

import pytest
import requests

import napt
from napt.auth import credentials, registration
from napt.auth.registration import SetupSpec, setup_app_registration
from napt.graph import intune
from napt.state.stamp import ENTRY_UPDATE
from napt.upload.manager import (
    _ARCH_MAP,
    _build_app_metadata,
    _read_build_manifest,
)
from tests.upload.conftest import make_package_dir

pytestmark = pytest.mark.integration

GRAPH_URL = "https://graph.microsoft.com"
_EDM = "{http://docs.oasis-open.org/odata/ns/edm}"

# Response properties NAPT reads that no $select names, by API version and
# type. Requests are checked from what the code sends; these cannot be.
RESPONSE_PROPERTIES = {
    "v1.0": {
        "appRole": ["id", "value"],
        "permissionScope": ["id", "value"],
        "oAuth2PermissionGrant": ["id", "scope"],
        "federatedIdentityCredential": ["issuer", "subject"],
        "verifiedDomain": ["name", "isDefault"],
    },
    "beta": {
        "win32LobApp": ["id", "notes", "committedContentVersion"],
        "mobileAppContent": ["id"],
        "mobileAppContentFile": ["id", "uploadState", "azureStorageUri"],
        "mobileAppAssignment": ["intent", "target"],
        "groupAssignmentTarget": ["groupId"],
    },
}


class Schema:
    """One API version's types, as published in its ``$metadata``."""

    def __init__(self, version: str, xml: bytes) -> None:
        self.version = version
        self.types: dict[str, ET.Element] = {}
        self.enums: dict[str, set[str]] = {}
        self.actions: dict[tuple[str, str], dict[str, str]] = {}
        self.roots: dict[str, str] = {}
        for schema in ET.fromstring(xml).iter(f"{_EDM}Schema"):
            if schema.get("Namespace") != "microsoft.graph":
                continue
            for node in schema:
                name = node.get("Name", "")
                if node.tag in (f"{_EDM}EntityType", f"{_EDM}ComplexType"):
                    self.types[name] = node
                elif node.tag == f"{_EDM}EnumType":
                    self.enums[name] = {
                        m.get("Name", "") for m in node.iter(f"{_EDM}Member")
                    }
                elif node.tag == f"{_EDM}Action":
                    params = {
                        p.get("Name", ""): p.get("Type", "")
                        for p in node.iter(f"{_EDM}Parameter")
                    }
                    bound_to = next(iter(params.values()), "")
                    self.actions[_short(bound_to), name] = params
                elif node.tag == f"{_EDM}EntityContainer":
                    for root in node:
                        kind = root.get("EntityType")
                        self.roots[root.get("Name", "")] = (
                            f"Collection({kind})" if kind else root.get("Type", "")
                        )

    def members(self, type_name: str) -> dict[str, str]:
        """Returns a type's property types by name, inherited ones included."""
        found: dict[str, str] = {}
        while type_name:
            node = self.types[type_name]
            for child in node:
                if child.tag in (f"{_EDM}Property", f"{_EDM}NavigationProperty"):
                    found[child.get("Name", "")] = child.get("Type", "")
            type_name = _short(node.get("BaseType") or "")
        return found

    def resolve(self, path: str) -> tuple[str, dict[str, str]]:
        """Follows a request path.

        Returns:
            What the path addresses, and the properties its body may carry:
            a type's members, or an action's parameters.
        """
        first, *rest = path.strip("/").split("/")
        assert first in self.roots, f"{self.version} has no /{first}"
        edm = self.roots[first]
        for segment in rest:
            current = _short(edm)
            if segment.startswith("microsoft.graph."):
                cast = _short(segment)
                assert cast in self.types, f"{self.version} has no type {cast}"
                edm = f"Collection({cast})" if _is_collection(edm) else cast
            elif _is_collection(edm):
                edm = current  # a key picks one entry
            elif (action := self._action(current, segment)) is not None:
                return segment, action
            else:
                members = self.members(current)
                assert segment in members, f"{self.version} {current} has no {segment}"
                edm = members[segment]
        return _short(edm), self.members(_short(edm))

    def _action(self, type_name: str, name: str) -> dict[str, str] | None:
        while type_name:
            if (type_name, name) in self.actions:
                return self.actions[type_name, name]
            type_name = _short(self.types[type_name].get("BaseType") or "")
        return None

    def problems(self, path: str, query: str, body: dict | None) -> list[str]:
        """Lists everything in a request the schema does not define."""
        try:
            name, members = self.resolve(path)
        except AssertionError as err:
            return [str(err)]
        used: list[str] = []
        if select := re.search(r"\$select=([^&]+)", query):
            used += select.group(1).split(",")
        if where := re.search(r"\$filter=([^&]+)", query):
            used += re.findall(r"(\w+) eq '", unquote(where.group(1)))
        found = [f"{self.version} {name} has no {p}" for p in used if p not in members]
        return found + self._body_problems(name, members, body or {})

    def _body_problems(
        self, name: str, members: dict[str, str], body: dict
    ) -> list[str]:
        if odata_type := body.get("@odata.type"):
            name = _short(odata_type)
            if name not in self.types:
                return [f"{self.version} has no type {name}"]
            members = self.members(name)
        found: list[str] = []
        for key, value in body.items():
            if key.startswith("@odata."):
                continue
            if key not in members:
                found.append(f"{self.version} {name} has no {key}")
                continue
            kind = _short(members[key])
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, dict):
                    found += self._body_problems(kind, self.members(kind), item)
                elif kind in self.enums and isinstance(item, str):
                    found += [
                        f"{self.version} {name}.{key} does not accept '{flag}'"
                        for flag in item.split(",")
                        if flag not in self.enums[kind]
                    ]
        return found


def _is_collection(edm: str) -> bool:
    return edm.startswith("Collection(")


def _short(edm: str) -> str:
    """Strips the collection wrapper and namespace from an EDM type name."""
    return edm.removeprefix("Collection(").rstrip(")").rsplit(".", 1)[-1]


class Recorder:
    """Stands in for the Graph transport: records requests, answers plausibly."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []
        # Every line on the call stack of a request, as (file, line number).
        self.lines: set[tuple[Path, int]] = set()

    def __call__(self, method, url, *, json=None, **_) -> requests.Response:
        self.requests.append((method, url, json))
        frame = sys._getframe(1)
        while frame is not None:
            self.lines.add((Path(frame.f_code.co_filename), frame.f_lineno))
            frame = frame.f_back
        response = requests.Response()
        response.status_code = 200
        response._content = jsonlib.dumps(self._answer(method, url)).encode()
        return response

    def _answer(self, method: str, url: str) -> dict:
        path = urlsplit(url).path
        if registration._MS_GRAPH_APP_ID in url:
            return {
                "value": [
                    {
                        "id": "graph-sp",
                        "appRoles": _definitions(registration.APPLICATION_PERMISSIONS),
                        "oauth2PermissionScopes": _definitions(
                            registration.DELEGATED_PERMISSIONS
                        ),
                    }
                ]
            }
        if path.endswith("/groups"):
            return {"value": [{"id": "group"}]}
        if method == "GET" and "/files/" in path:
            committed = any(u.endswith("/commit") for _, u, _ in self.requests)
            state = (
                "commitFileSuccess" if committed else "azureStorageUriRequestSuccess"
            )
            return {"uploadState": state, "azureStorageUri": "https://blob.example/x"}
        if method == "GET":
            return {"value": []}
        return {"id": "new", "appId": "cid"}


def _definitions(names) -> list[dict]:
    return [{"value": name, "id": name} for name in names]


@pytest.fixture(scope="module")
def schemas() -> dict[str, Schema]:
    """The published schema of both API versions."""
    found = {}
    for version in ("v1.0", "beta"):
        response = requests.get(f"{GRAPH_URL}/{version}/$metadata", timeout=60)
        response.raise_for_status()
        found[version] = Schema(version, response.content)
    return found


@pytest.fixture
def graph(tmp_path, monkeypatch):
    """Records what the code sends to Graph, without sending it."""
    monkeypatch.setenv("NAPT_USER_DIR", str(tmp_path))
    recorder = Recorder()
    with patch("napt.graph.client.send", recorder):
        yield recorder


def _problems(schemas: dict[str, Schema], recorder: Recorder) -> list[str]:
    assert recorder.requests, "no Graph request was recorded"
    found: list[str] = []
    for method, url, body in recorder.requests:
        version, _, rest = url.removeprefix(f"{GRAPH_URL}/").partition("/")
        path, _, query = rest.partition("?")
        found += [
            f"{method} /{path}: {problem}"
            for problem in schemas[version].problems(path, query, body)
        ]
    return found


# Functions that hand a request on to the transport. A call to one of them,
# made anywhere else, is a place where NAPT talks to Graph.
_SENDERS = {
    "graph_request",
    "_get",
    "_post",
    "_patch",
    "_post_after_replication",
    "_collect",
    "_poll",
}


def _graph_call_sites() -> list[tuple[Path, int, int]]:
    """Finds where napt/ calls Graph, as (file, first line, last line)."""
    sites = []
    for path in Path(napt.__file__).parent.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "graph_request" not in source:
            continue
        for function in ast.walk(ast.parse(source)):
            if not isinstance(function, ast.FunctionDef) or function.name in _SENDERS:
                continue
            sites += [
                (path, node.lineno, node.end_lineno or node.lineno)
                for node in ast.walk(function)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in _SENDERS
            ]
    return sites


def _create_registration() -> None:
    """Makes every call 'napt auth setup' makes in a fresh tenant."""
    spec = SetupSpec(
        tenant_id="tid",
        federated_issuer="https://token.actions.githubusercontent.com",
        federated_subject="repo:contoso/apps:ref:refs/heads/main",
    )
    with patch("napt.auth.registration._bootstrap_token", return_value="tok"):
        setup_app_registration(spec)


def _update_registration(graph: Recorder) -> None:
    """Makes the calls setup makes only against an incomplete registration."""
    names = registration.DELEGATED_PERMISSIONS
    ids = {name: name for name in names}
    progress = registration._Progress()
    bare_app = {"value": [{"id": "obj", "appId": "c", "displayName": "NAPT"}]}
    with patch.object(graph, "_answer", return_value=bare_app):
        registration._ensure_application(
            "t", SetupSpec(tenant_id="t", client_id="c"), ids, ids, progress
        )
    partial_grant = {"value": [{"id": "grant", "scope": "User.Read"}]}
    with patch.object(graph, "_answer", return_value=partial_grant):
        registration._ensure_delegated_consent("t", "sp", "graph-sp", progress)


def _look_up_names() -> None:
    """Makes the tenant name and group name lookups."""
    credentials._lookup_tenant("t")
    intune.resolve_group_id("t", "Pilot Devices")


def _manage_app(make_config, fake_metadata, tmp_path: Path) -> None:
    """Makes every Intune app call, with the payload a real upload sends."""
    package_dir = make_package_dir(tmp_path)
    config = make_config(
        {
            "id": "test-app",
            "name": "Test App",
            "intune": {"developer": "d", "owner": "o"},
        }
    )
    manifest = _read_build_manifest(package_dir)
    icon = {"@odata.type": "#microsoft.graph.mimeContent", "type": "x", "value": "eA=="}

    intune.list_mobile_apps("t")
    for architecture in _ARCH_MAP:
        app = _build_app_metadata(
            config,
            tmp_path / "recipes" / "Vendor" / "app.yaml",
            "1.0.0",
            package_dir / "Invoke-AppDeployToolkit.intunewin",
            ENTRY_UPDATE,
            {**manifest, "architecture": architecture},
            icon,
        )
        intune.create_win32_app("t", app)
    intune.create_content_version("t", "a")
    intune.create_content_version_file("t", "a", "1", fake_metadata)
    intune.commit_content_version_file("t", "a", "1", "f", fake_metadata)
    intune.commit_content_version("t", "a", "1")
    intune.get_mobile_app("t", "a")
    intune.update_win32_app("t", "a", app)
    targets = ["All Users", "All Devices", "Pilot Devices"]
    intune.assign_app(
        "t",
        "a",
        [
            intune.build_assignment(intune.resolve_assignment_target("t", name), intent)
            for name in targets
            for intent in ("available", "required")
        ],
    )
    intune.get_app_assignments("t", "a")
    intune.delete_mobile_app("t", "a")


def test_setup_requests_match_the_schema(schemas, graph) -> None:
    """Tests that the calls that create a registration use names Graph defines."""
    _create_registration()

    assert _problems(schemas, graph) == []


def test_setup_update_requests_match_the_schema(schemas, graph) -> None:
    """Tests that the calls that complete a registration use names Graph defines."""
    _update_registration(graph)

    patched = {url: body for method, url, body in graph.requests if method == "PATCH"}
    assert set(patched) == {
        f"{GRAPH_URL}/v1.0/applications/obj",
        f"{GRAPH_URL}/v1.0/oauth2PermissionGrants/grant",
    }
    assert set(patched[f"{GRAPH_URL}/v1.0/applications/obj"]) == {
        "notes",
        "publicClient",
        "requiredResourceAccess",
    }
    assert _problems(schemas, graph) == []


def test_lookup_requests_match_the_schema(schemas, graph) -> None:
    """Tests that the tenant and group lookups use names Graph defines."""
    _look_up_names()

    assert _problems(schemas, graph) == []


def test_app_requests_match_the_schema(
    schemas, graph, make_config, fake_metadata, tmp_path
) -> None:
    """Tests that the Intune app calls use names and values Graph defines."""
    _manage_app(make_config, fake_metadata, tmp_path)

    assert _problems(schemas, graph) == []


@pytest.mark.parametrize("version", RESPONSE_PROPERTIES)
def test_response_properties_are_in_the_schema(schemas, version) -> None:
    """Tests that the response properties NAPT reads exist."""
    missing = [
        f"{version} {name} has no {prop}"
        for name, props in RESPONSE_PROPERTIES[version].items()
        for prop in props
        if prop not in schemas[version].members(name)
    ]
    assert missing == []


def test_upload_states_are_in_the_schema(schemas) -> None:
    """Tests that the upload states NAPT waits for are ones Intune reports."""
    states = schemas["beta"].enums["mobileAppContentFileUploadState"]
    assert {"azureStorageUriRequestSuccess", "commitFileSuccess"} <= states


def test_a_property_of_the_other_version_is_caught(schemas) -> None:
    """Tests that the check rejects names Graph defines only in the other
    version, a wrong path, and a value outside an enum."""
    beta, v1 = schemas["beta"], schemas["v1.0"]

    assert beta.problems("servicePrincipals", "$select=oauth2PermissionScopes", None)
    assert v1.problems("servicePrincipals", "$select=publishedPermissionScopes", None)
    assert beta.problems("servicePrincipals", "$filter=nope eq 'x'", None)
    assert beta.problems("deviceAppManagement/mobileApps/a/nope", "", None)
    win32 = {"@odata.type": "#microsoft.graph.win32LobApp"}
    apps = "deviceAppManagement/mobileApps"
    assert v1.problems(apps, "", {**win32, "displayVersion": "1"})
    assert beta.problems(apps, "", {**win32, "allowedArchitectures": "x64,mips"})
    assert beta.problems(apps, "", {**win32, "allowedArchitectures": "x64,arm64"}) == []


def test_every_graph_call_is_checked(
    graph, make_config, fake_metadata, tmp_path
) -> None:
    """Tests that no place in napt/ calls Graph without being checked here."""
    _create_registration()
    _update_registration(graph)
    _look_up_names()
    _manage_app(make_config, fake_metadata, tmp_path)

    sites = _graph_call_sites()
    assert sites
    missed = [
        f"{path.name}:{first}"
        for path, first, last in sites
        if not any((path, line) in graph.lines for line in range(first, last + 1))
    ]
    assert missed == [], "drive these calls from a helper in this file"
