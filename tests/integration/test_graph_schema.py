"""Checks the Graph calls NAPT makes against Microsoft's published schema.

Unit tests answer Graph calls with responses written by hand, so a property
name that is wrong in the code is wrong in the test too. These tests run the
real functions, record each request and each property read from the answer,
and look them all up in the schema Graph publishes for the API version the
request goes to. The answers made up here are held to the same schema. It is
public, so no tenant or credential is needed.

A new Graph call has to be driven by one of the helpers below; the last test
fails until it is. If other code reads the answer, drive that code too, as
_use_apps does, and give Recorder an answer with the properties it reads.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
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
from napt.promote.drift import detect_drift
from napt.state.deployment import create_default_deployment_state
from napt.state.stamp import ENTRY_UPDATE, build_stamp
from napt.upload.manager import (
    _ARCH_MAP,
    _build_app_metadata,
    _read_build_manifest,
    _upload_single_app,
)
from napt.validation import _DEPLOYMENT_INSTALL_FIELDS, _INTUNE_FIELDS
from tests.upload.conftest import make_package_dir

pytestmark = pytest.mark.integration

GRAPH_URL = "https://graph.microsoft.com"
_EDM = "{http://docs.oasis-open.org/odata/ns/edm}"

# The federated credential setup is asked for, and the release the app in the
# recorder's answers was built from.
ISSUER = "https://token.actions.githubusercontent.com"
RELEASE = "a" * 64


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


class Answer(dict):
    """An object in a Graph answer that reports each property read from it."""

    def __init__(self, value: dict, on_read: Callable[[str], None]) -> None:
        super().__init__(value)
        self.on_read = on_read

    def __getitem__(self, key):
        self.on_read(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self.on_read(key)
        return super().get(key, default)


class Recorder:
    """Stands in for the Graph transport: records requests, answers plausibly."""

    def __init__(self, schemas: dict[str, Schema]) -> None:
        self.schemas = schemas
        self.requests: list[tuple[str, str, dict | None]] = []
        # Every line on the call stack of a request, as (file, line number).
        self.lines: set[tuple[Path, int]] = set()
        # Every property the code read, as (version, type, property).
        self.reads: set[tuple[str, str, str]] = set()
        # What is wrong with the answers made up below.
        self.answer_problems: list[str] = []

    def __call__(self, method, url, *, json=None, **_) -> requests.Response:
        self.requests.append((method, url, json))
        frame = sys._getframe(1)
        while frame is not None:
            self.lines.add((Path(frame.f_code.co_filename), frame.f_lineno))
            frame = frame.f_back
        version, path, _ = _split(url)
        schema = self.schemas[version]
        name, members = schema.resolve(path)
        answer = self._answer(method, url)
        for item in _items(answer):
            self.answer_problems += schema._body_problems(name, members, item)
        response = requests.Response()
        response.status_code = 200
        response._content = jsonlib.dumps(answer).encode()
        response.json = lambda: self._track(answer, schema, name)
        return response

    def _track(self, value, schema: Schema, name: str):
        """Wraps an answer so that what the code reads from it is recorded."""
        if isinstance(value, list):
            return [self._track(item, schema, name) for item in value]
        if not isinstance(value, dict):
            return value
        if isinstance(value.get("value"), list):
            return {**value, "value": self._track(value["value"], schema, name)}
        name = _short(value.get("@odata.type", name))
        members = schema.members(name) if name in schema.types else {}
        wrapped = {
            key: self._track(item, schema, _short(members.get(key, "")))
            for key, item in value.items()
        }

        def note(key: str) -> None:
            if not key.startswith("@odata."):
                self.reads.add((schema.version, name, key))

        return Answer(wrapped, note)

    def _answer(self, method: str, url: str) -> dict:
        path = urlsplit(url).path
        if method in ("PATCH", "DELETE") or path.endswith(("/assign", "/commit")):
            return {}
        if method == "POST":
            is_app = path.endswith("/applications")
            return {"id": "new", "appId": "cid"} if is_app else {"id": "new"}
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
        if "/files/" in path:
            committed = any(u.endswith("/commit") for _, u, _ in self.requests)
            state = (
                "commitFileSuccess" if committed else "azureStorageUriRequestSuccess"
            )
            return {"uploadState": state, "azureStorageUri": "https://blob.example/x"}
        app = {"id": "a", "notes": build_stamp("test-app", ENTRY_UPDATE, RELEASE)}
        if path.endswith("/mobileApps/a"):
            app["@odata.type"] = "#microsoft.graph.win32LobApp"
            return {**app, "committedContentVersion": "1"}
        entries = {
            "organization": {
                "displayName": "Contoso",
                "verifiedDomains": [{"name": "contoso.com", "isDefault": True}],
            },
            "groups": {"id": "group"},
            "appRoleAssignments": {"appRoleId": "other", "resourceId": "graph-sp"},
            "federatedIdentityCredentials": {"issuer": ISSUER, "subject": "other"},
            "mobileApps": app,
            "assignments": {
                "intent": "available",
                "target": {
                    "@odata.type": "#microsoft.graph.groupAssignmentTarget",
                    "groupId": "group",
                },
            },
        }
        entry = entries.get(path.rsplit("/", 1)[-1])
        return {"value": [entry] if entry else []}


def _definitions(names) -> list[dict]:
    return [{"value": name, "id": name} for name in names]


def _items(answer: dict) -> list[dict]:
    """Returns the entries of a page, or a single object as the only entry."""
    page = answer.get("value")
    return page if isinstance(page, list) else [answer]


def _split(url: str) -> tuple[str, str, str]:
    """Splits a Graph URL into API version, path, and query."""
    version, _, rest = url.removeprefix(f"{GRAPH_URL}/").partition("/")
    path, _, query = rest.partition("?")
    return version, path, query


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
def graph(schemas, tmp_path, monkeypatch):
    """Records what the code sends to Graph, without sending it."""
    monkeypatch.setenv("NAPT_USER_DIR", str(tmp_path))
    recorder = Recorder(schemas)
    with patch("napt.graph.client.send", recorder):
        yield recorder


def _problems(schemas: dict[str, Schema], recorder: Recorder) -> list[str]:
    assert recorder.requests, "no Graph request was recorded"
    found: list[str] = []
    for method, url, body in recorder.requests:
        version, path, query = _split(url)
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
        federated_issuer=ISSUER,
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


def _use_apps(make_config, fake_metadata) -> None:
    """Runs the upload and promote code that reads Intune's answers."""
    apps = intune.list_mobile_apps("t")
    adopted = _upload_single_app(
        "t",
        {"displayName": "Test App"},
        lambda: pytest.fail("an adopted app uploads nothing"),
        fake_metadata,
        apps,
        "test-app",
        ENTRY_UPDATE,
        RELEASE,
        1,
        2,
        3,
        3,
    )
    assert adopted == "a"

    ring = {"name": "pilot", "groups": ["Pilot Devices"], "promote_after_days": 0}
    config = make_config({"id": "test-app", "deployment": {"rings": [ring]}})
    state = {
        **create_default_deployment_state(),
        "rings": {"pilot": {"sha256": RELEASE}},
    }
    findings = detect_drift("t", {"test-app": config}, {"test-app": state}, apps)
    assert [f["kind"] for f in findings] == ["intent_mismatch"]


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


def test_answers_are_read_by_names_in_the_schema(
    schemas, graph, make_config, fake_metadata, tmp_path
) -> None:
    """Tests that every property the code reads from an answer is one Graph
    defines, and that the answers it was given here are ones Graph could send."""
    _create_registration()
    _update_registration(graph)
    _look_up_names()
    _manage_app(make_config, fake_metadata, tmp_path)
    _use_apps(make_config, fake_metadata)

    assert graph.answer_problems == []
    unknown = [
        f"{version} {name} has no {prop}"
        for version, name, prop in sorted(graph.reads)
        if name not in schemas[version].types
        or prop not in schemas[version].members(name)
    ]
    assert unknown == []
    # One from each part of NAPT, so a driver that stops reading is noticed.
    assert graph.reads >= {
        ("v1.0", "permissionScope", "value"),
        ("v1.0", "federatedIdentityCredential", "subject"),
        ("v1.0", "verifiedDomain", "isDefault"),
        ("beta", "mobileAppContentFile", "azureStorageUri"),
        ("beta", "win32LobApp", "committedContentVersion"),
        ("beta", "groupAssignmentTarget", "groupId"),
    }


@pytest.mark.parametrize(
    ("field", "type_name", "prop"),
    [
        (
            _INTUNE_FIELDS["run_as_account"],
            "win32LobAppInstallExperience",
            "runAsAccount",
        ),
        (
            _INTUNE_FIELDS["device_restart_behavior"],
            "win32LobAppInstallExperience",
            "deviceRestartBehavior",
        ),
        (_DEPLOYMENT_INSTALL_FIELDS["intent"], "mobileAppAssignment", "intent"),
    ],
    ids=["run_as_account", "device_restart_behavior", "intent"],
)
def test_recipe_values_are_in_the_schema(schemas, field, type_name, prop) -> None:
    """Tests that every value a recipe may give a setting is one Graph accepts."""
    beta = schemas["beta"]
    accepted = beta.enums[_short(beta.members(type_name)[prop])]

    assert field.allowed
    assert set(field.allowed) <= accepted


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
