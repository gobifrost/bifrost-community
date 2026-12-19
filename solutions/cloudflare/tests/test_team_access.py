"""CloudFlare team access Solution contracts: roster, planning, sync and guards."""

from __future__ import annotations

import copy
import importlib
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

import modules

ROOT = Path(__file__).resolve().parents[1]
SOLUTION_MODULES = ROOT / "modules"
PROVIDER_ORG = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
CUSTOMER_ORG = "22222222-2222-4222-8222-222222222222"
OTHER_ORG = "33333333-3333-4333-8333-333333333333"
MISMATCHED_ORG = "44444444-4444-4444-8444-444444444444"
PROVIDER_ROLES = [{"id": "r-read", "name": "Domain Administrator Read Only"}]
SUPER_ROLE = [{"id": "r-super", "name": "Super Administrator - All Privileges"}]
READ_ONLY_ROLES = (
    "Minimal Account Access",
    "DNS Record Read",
    "Zone Settings Read",
    "Analytics",
)
FIELD_ENGINEER_ROLES = (
    *READ_ONLY_ROLES,
    "DNS Record Admin",
    "Cache Purge",
    "Cloudflare Tunnel: Read",
)
PROJECT_ENGINEER_ROLES = (
    *FIELD_ENGINEER_ROLES,
    "Zone Settings Admin",
    "SSL/TLS Admin",
    "Cache Admin",
    "Firewall",
    "DNSSEC Admin",
    "Cloudflare Tunnel: Admin",
    "Audit Logs Viewer",
)
INFRASTRUCTURE_ROLES = (
    *PROJECT_ENGINEER_ROLES,
    "Account Rulesets Admin",
    "Cloudflare Zero Trust",
    "Cloudflare Access",
    "Cloudflare Gateway",
    "Observability Read",
)
TEAM_ROLE_PRESETS: dict[str, list[str]] = {
    "First Contact Resolution": list(READ_ONLY_ROLES),
    "Sales": [],
    "Dispatch": [],
    "Project Managers": list(READ_ONLY_ROLES),
    "Project Engineers": list(PROJECT_ENGINEER_ROLES),
    "Field Engineers": list(FIELD_ENGINEER_ROLES),
    "Account Managers": list(READ_ONLY_ROLES),
    "Administration": [],
    "Infrastructure": list(INFRASTRUCTURE_ROLES),
    "Scoping Engineers": list(READ_ONLY_ROLES),
}
TEAM_PAGE = [
    {"id": 1, "name": "First Contact Resolution", "inactive": False},
    {"id": 2, "name": "Sales", "inactive": False},
    {"id": 3, "name": "Dispatch", "inactive": False},
    {"id": 7, "name": "Project Managers", "inactive": False},
    {"id": 9, "name": "Project Engineers", "inactive": False},
    {"id": 11, "name": "Field Engineers", "inactive": False},
    {"id": 12, "name": "Account Managers", "inactive": False},
    {"id": 13, "name": "Administration", "inactive": False},
    {"id": 14, "name": "Infrastructure", "inactive": False},
    {"id": 15, "name": "Scoping Engineers", "inactive": False},
]


def role_page_with(*role_names: str) -> list[dict[str, str]]:
    page = copy.deepcopy(ROLE_PAGE)
    existing = {role["name"].casefold() for role in page}
    for name in role_names:
        if name.casefold() not in existing:
            page.append({"id": f"r-extra-{len(page)}", "name": name})
            existing.add(name.casefold())
    return page


TABLE_SCOPE = PROVIDER_ORG


class FakeTables:
    def __init__(self, rows: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.rows = copy.deepcopy(rows or {})
        self.get_rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.upserts: list[tuple[str, str, dict[str, Any]]] = []
        self.bulk: list[tuple[str, list[dict[str, Any]]]] = []
        self.fail_bulk = False
        self.scopes: list[str] = []

    async def query(self, table: str, **kwargs: Any) -> SimpleNamespace:
        assert kwargs["where"] == {
            "organization_id": {"eq": kwargs["where"]["organization_id"]["eq"]}
        }
        assert kwargs.get("scope") == TABLE_SCOPE
        self.scopes.append("query")
        docs = [
            SimpleNamespace(id=f"row-{index}", data=copy.deepcopy(row))
            for index, row in enumerate(self.rows.get(table, []))
        ]
        return SimpleNamespace(documents=docs)

    async def get(
        self, table: str, doc_id: str, scope: str | None = None
    ) -> SimpleNamespace | None:
        assert scope == TABLE_SCOPE
        self.scopes.append("get")
        row = self.get_rows.get((table, doc_id))
        return SimpleNamespace(id=doc_id, data=copy.deepcopy(row)) if row else None

    async def upsert(
        self,
        table: str,
        id: str = "",
        data: dict[str, Any] | None = None,
        scope: str | None = None,
    ) -> None:
        assert scope == TABLE_SCOPE
        self.scopes.append("upsert")
        self.upserts.append((table, id, copy.deepcopy(data or {})))

    async def bulk_upsert(
        self,
        table: str,
        documents: list[dict[str, Any]],
        scope: str | None = None,
        **kwargs: Any,
    ) -> SimpleNamespace:
        assert scope == TABLE_SCOPE
        assert kwargs.get("conflict_retries") == 0
        self.scopes.append("bulk")
        if self.fail_bulk:
            raise RuntimeError("simulated ledger failure")
        self.bulk.append((table, copy.deepcopy(documents)))
        return SimpleNamespace(count=len(documents))


class FakeConfig:
    def __init__(
        self,
        value: str = "Domain Administrator Read Only",
        team_presets: dict[str, list[str]] | None = None,
    ) -> None:
        self.value = value
        self.team_presets: Any = copy.deepcopy(
            TEAM_ROLE_PRESETS if team_presets is None else team_presets
        )

    async def get(self, key: str, default: Any = None, scope: str | None = None) -> Any:
        assert scope == TABLE_SCOPE
        if key == "cloudflare_team_provider_roles_csv":
            return self.value or default
        if key == "cloudflare_team_role_presets_json":
            return (
                self.team_presets
                if isinstance(self.team_presets, str)
                else json.dumps(self.team_presets)
            )
        raise AssertionError(key)


class FakeContext:
    def __init__(self) -> None:
        self.user_id = "user-1"
        self.email = "admin@example.com"
        self.org_id = PROVIDER_ORG
        self.organization = SimpleNamespace(id=PROVIDER_ORG, is_provider=True)
        self.execution_id = "exec-1"
        self.is_platform_admin = True
        self.is_function_key = False


class FakeClient:
    def __init__(
        self,
        roles: list[dict[str, Any]],
        members: list[dict[str, Any]],
        *,
        account_id: str = "acct-1",
        account_name: str = "Example",
    ) -> None:
        self.account_id = account_id
        self.account_name = account_name
        self.roles = copy.deepcopy(roles)
        self.members = copy.deepcopy(members)
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []
        self.fail_add: set[str] = set()

    async def __aenter__(self) -> FakeClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def list_roles(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.roles)

    async def list_members(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.members)

    async def add_member(self, email: str, role_ids: list[str]) -> dict[str, Any]:
        self.calls.append(("invite", email, tuple(role_ids)))
        if email in self.fail_add:
            raise RuntimeError("simulated invite failure")
        member = {
            "id": f"member-{email}",
            "email": email,
            "status": "pending",
            "role_ids": list(role_ids),
            "role_names": [],
            "user_id": "",
        }
        self.members.append(member)
        return copy.deepcopy(member)

    async def update_member_roles(
        self, member_id: str, role_ids: list[str]
    ) -> dict[str, Any]:
        self.calls.append(("update", member_id, tuple(role_ids)))
        for member in self.members:
            if member["id"] == member_id:
                member["role_ids"] = list(role_ids)
                return copy.deepcopy(member)
        raise RuntimeError("member missing")

    async def remove_member(self, member_id: str) -> None:
        self.calls.append(("remove", member_id, ()))
        self.members = [m for m in self.members if m["id"] != member_id]


@pytest.fixture
def cf(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(modules, "__path__", [str(SOLUTION_MODULES), *modules.__path__])
    for name in (
        "team_common",
        "team_role_presets",
        "halo_technicians",
        "cloudflare_members",
        "team_access",
        "access",
    ):
        monkeypatch.delitem(sys.modules, f"modules.{name}", raising=False)

    context = FakeContext()
    tables = FakeTables()
    config = FakeConfig()
    integrations = SimpleNamespace()
    organizations = SimpleNamespace()

    async def default_org_get(org_id: str) -> Any:
        return None

    async def default_integration_get(name: str, scope: str | None = None) -> Any:
        raise AssertionError("global integration fallback must not be used")

    async def default_mapping_get(
        name: str, scope: str | None = None, entity_id: str | None = None
    ) -> Any:
        return None

    organizations.get = default_org_get
    integrations.get = default_integration_get
    integrations.get_mapping = default_mapping_get
    fake_bifrost = SimpleNamespace(
        UserError=ValueError,
        context=context,
        tables=tables,
        config=config,
        integrations=integrations,
        organizations=organizations,
        workflow=lambda *args, **kwargs: lambda fn: fn,
    )
    monkeypatch.setitem(sys.modules, "bifrost", fake_bifrost)

    roster = importlib.import_module("modules.halo_technicians")
    members = importlib.import_module("modules.cloudflare_members")
    team = importlib.import_module("modules.team_access")
    access = importlib.import_module("modules.access")
    return SimpleNamespace(
        bifrost=fake_bifrost,
        context=context,
        tables=tables,
        config=config,
        integrations=integrations,
        organizations=organizations,
        roster=roster,
        members=members,
        team=team,
        access=access,
    )


@pytest.mark.asyncio
async def test_halo_reader_filters_agents_and_reports_missing_email(
    cf: SimpleNamespace,
) -> None:
    list_pages_seen: list[dict[str, Any]] = []
    detail_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/Agent"):
            list_pages_seen.append(dict(request.url.params))
            return httpx.Response(
                200,
                json={
                    "page_no": 1,
                    "record_count": 5,
                    "results": [
                        {
                            "id": 1,
                            "name": "Ada Tech",
                            "email": "Ada@Example.com",
                            "isdisabled": False,
                            "is_agent": True,
                        },
                        {
                            "id": 2,
                            "name": "Disabled",
                            "email": "disabled@example.com",
                            "isdisabled": True,
                            "is_agent": True,
                        },
                        {
                            "id": 3,
                            "name": "Not Agent",
                            "email": "user@example.com",
                            "isdisabled": False,
                            "is_agent": False,
                        },
                        {
                            "id": 4,
                            "name": "API Agent",
                            "email": "api@example.com",
                            "isdisabled": False,
                            "is_agent": True,
                        },
                        {
                            "id": 5,
                            "name": "No Email",
                            "email": "",
                            "isdisabled": False,
                            "is_agent": True,
                        },
                    ],
                },
            )
        if request.url.path.endswith("/Team"):
            return httpx.Response(200, json=TEAM_PAGE)
        detail_id = request.url.path.rsplit("/", 1)[-1]
        detail_ids.append(detail_id)
        assert request.url.params.get("includedetails") == "true"
        details = {
            "1": {
                "id": 1,
                "email": "Ada@Example.com",
                "isapiagent": False,
                "teams": [],
            },
            "4": {"id": 4, "email": "api@example.com", "isapiagent": True},
            "5": {"id": 5, "email": "", "isapiagent": False},
        }
        return httpx.Response(200, json=details[detail_id])

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://halo.example/api",
    ) as client:
        reader = importlib.import_module("modules.halo_technicians")
        result = await reader.HaloTechnicianReader(
            client, "https://halo.example/api", "secret"
        ).list_active_technicians()

    assert list_pages_seen == [
        {"pageinate": "true", "page_no": "1", "page_size": "100"}
    ]
    assert sorted(detail_ids) == ["1", "4", "5"]
    assert result["total_agents"] == 5
    assert result["teams"] == TEAM_PAGE
    assert result["technicians"] == [
        {
            "halo_agent_id": 1,
            "email": "ada@example.com",
            "display_name": "Ada Tech",
            "teams": [],
        }
    ]
    assert result["skipped"] == [
        {"halo_agent_id": 5, "reason": "missing_or_invalid_email"}
    ]


@pytest.mark.asyncio
async def test_halo_reader_includes_non_assignable_teams_and_missing_teams(
    cf: SimpleNamespace,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/Agent"):
            return httpx.Response(
                200,
                json={
                    "page_no": 1,
                    "record_count": 2,
                    "results": [
                        {
                            "id": 1,
                            "name": "One Tech",
                            "email": "one@example.com",
                            "isdisabled": False,
                            "is_agent": True,
                        },
                        {
                            "id": 2,
                            "name": "Two Tech",
                            "email": "two@example.com",
                            "isdisabled": False,
                            "is_agent": True,
                        },
                    ],
                },
            )
        if request.url.path.endswith("/Team"):
            return httpx.Response(200, json=TEAM_PAGE)
        detail_id = request.url.path.rsplit("/", 1)[-1]
        if detail_id == "1":
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "email": "one@example.com",
                    "isapiagent": False,
                    "teams": [
                        {
                            "team_id": 14,
                            "team_name": "Infrastructure",
                            "in_section": False,
                            "is_inactive": False,
                        },
                        {
                            "team_id": 14,
                            "team_name": "Infrastructure",
                            "in_section": False,
                            "is_inactive": False,
                        },
                        {
                            "team_id": 2,
                            "team_name": "Sales",
                            "in_section": True,
                            "is_inactive": False,
                        },
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "id": 2,
                "email": "two@example.com",
                "isapiagent": False,
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://halo.example/api",
    ) as client:
        result = await cf.roster.HaloTechnicianReader(
            client, "https://halo.example/api", "secret"
        ).list_active_technicians()

    assert result["technicians"] == [
        {
            "halo_agent_id": 1,
            "email": "one@example.com",
            "display_name": "One Tech",
            "teams": [
                {"id": 2, "name": "Sales"},
                {"id": 14, "name": "Infrastructure"},
            ],
        }
    ]
    assert result["skipped"] == [{"halo_agent_id": 2, "reason": "missing_teams"}]


@pytest.mark.asyncio
async def test_halo_detail_failure_is_a_halo_error(cf: SimpleNamespace) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/Agent"):
            return httpx.Response(
                200,
                json={
                    "page_no": 1,
                    "record_count": 1,
                    "results": [
                        {
                            "id": 1,
                            "name": "Ada Tech",
                            "email": "ada@example.com",
                            "isdisabled": False,
                            "is_agent": True,
                        }
                    ],
                },
            )
        return httpx.Response(500, text="vendor error body")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://halo.example/api",
    ) as client:
        reader = cf.roster.HaloTechnicianReader(
            client, "https://halo.example/api", "secret"
        )
        with pytest.raises(cf.roster.HaloTechnicianError, match="HTTP 500"):
            await reader.list_active_technicians()


@pytest.mark.asyncio
async def test_halo_reader_rejects_missing_pagination_acknowledgement(
    cf: SimpleNamespace,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"results": []})
        ),
        base_url="https://halo.example/api",
    ) as client:
        reader = importlib.import_module(
            "modules.halo_technicians"
        ).HaloTechnicianReader(client, "https://halo.example/api", "secret")
        with pytest.raises(RuntimeError, match="pagination acknowledgement"):
            await reader.list_active_technicians()


@pytest.mark.asyncio
async def test_cloudflare_member_client_projects_members_and_hides_errors(
    cf: SimpleNamespace,
) -> None:
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/roles"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": ROLE_PAGE,
                    "result_info": {"total_pages": 1},
                },
            )
        if request.url.path.endswith("/members") and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "id": "m1",
                            "email": "Tech@Example.com",
                            "status": "accepted",
                            "roles": [
                                {
                                    "id": "r-read",
                                    "name": "Domain Administrator Read Only",
                                }
                            ],
                            "policies": [
                                {
                                    "permission_groups": [
                                        {
                                            "name": "Zone Read",
                                            "meta": {"label": "zone_read"},
                                        }
                                    ]
                                }
                            ],
                            "user": {"id": "u1"},
                        }
                    ],
                    "result_info": {"total_pages": 1},
                },
            )
        return httpx.Response(
            403,
            json={
                "success": False,
                "errors": [{"code": 10000, "message": "denied; secret-token"}],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://api.cloudflare.com/client/v4",
    ) as http:
        client = importlib.import_module(
            "modules.cloudflare_members"
        ).CloudflareMembersClient("secret-token", "a" * 32, client=http)
        roles = await client.list_roles()
        members = await client.list_members()
        with pytest.raises(
            RuntimeError, match="HTTP 403: Cloudflare error code 10000"
        ) as exc:
            await client.remove_member("m1")

    assert roles == ROLE_PAGE
    assert members == [
        {
            "id": "m1",
            "email": "tech@example.com",
            "status": "accepted",
            "role_ids": ["r-read"],
            "role_names": ["Domain Administrator Read Only"],
            "has_policies": False,
            "policy_groups": ["zone_read"],
            "user_id": "u1",
        }
    ]
    assert seen[0][0:2] == (
        "GET",
        "/client/v4/accounts/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/roles",
    )
    assert seen[0][2] == {"page": "1", "per_page": "50"}
    assert "secret-token" not in str(exc.value)


ROLE_PAGE = [
    {"id": "r-read", "name": "Domain Administrator Read Only"},
    {"id": "r-admin-read", "name": "Administrator Read Only"},
    {"id": "r-super", "name": "Super Administrator - All Privileges"},
]


@pytest.fixture
def team(cf: SimpleNamespace) -> Any:
    return cf.team


def make_desired(*rows: tuple[str, str, list[str]]) -> list[dict[str, Any]]:
    return [
        {
            "email": email,
            "display_name": name,
            "halo_agent_id": index + 100,
            "role_names": roles,
        }
        for index, (email, name, roles) in enumerate(rows)
    ]


def test_plan_invites_updates_removes_and_leaves_unmanaged(team: Any) -> None:
    plan = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("new@example.com", "New Tech", ["Domain Administrator Read Only"]),
            ("managed@example.com", "Managed Tech", ["Domain Administrator Read Only"]),
            (
                "unmanaged@example.com",
                "Unmanaged Tech",
                ["Domain Administrator Read Only"],
            ),
        ),
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-managed",
                "email": "managed@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u2",
            },
            {
                "id": "m-unmanaged",
                "email": "unmanaged@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u3",
            },
            {
                "id": "m-old",
                "email": "old@example.com",
                "status": "accepted",
                "role_ids": ["r-read"],
                "role_names": ["Domain Administrator Read Only"],
                "user_id": "u4",
            },
        ],
        ledger=[
            {
                "account_id": "acct-1",
                "email": "managed@example.com",
                "status": "active",
                "member_id": "m-managed",
                "first_managed_at": "2026-01-01T00:00:00Z",
            },
            {
                "account_id": "acct-1",
                "email": "old@example.com",
                "status": "active",
                "member_id": "m-old",
                "first_managed_at": "2026-01-01T00:00:00Z",
            },
        ],
        adopt_existing=False,
        allow_super_admin_changes=True,
    )

    assert plan["summary"] == {
        "invite": 1,
        "update_roles": 1,
        "adopt_member": 0,
        "remove": 1,
        "mark_removed": 0,
        "unmanaged": 1,
        "blocked": 0,
    }
    actions = {action["email"]: action for action in plan["actions"]}
    assert actions["new@example.com"]["action"] == "invite"
    assert actions["managed@example.com"]["action"] == "update_roles"
    assert actions["managed@example.com"]["from_role_names"] == [
        "Super Administrator - All Privileges"
    ]
    assert actions["old@example.com"]["action"] == "remove"
    assert plan["unmanaged_members"][0]["email"] == "unmanaged@example.com"
    assert not plan["blocked"]


def test_plan_adopts_existing_only_when_requested(team: Any) -> None:
    plan = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("existing@example.com", "Existing", ["Domain Administrator Read Only"])
        ),
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-existing",
                "email": "existing@example.com",
                "status": "accepted",
                "role_ids": ["r-read"],
                "role_names": ["Domain Administrator Read Only"],
                "user_id": "u1",
            }
        ],
        ledger=[],
        adopt_existing=False,
    )
    assert not plan["actions"] and plan["summary"]["unmanaged"] == 1
    adopted = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("existing@example.com", "Existing", ["Domain Administrator Read Only"])
        ),
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-existing",
                "email": "existing@example.com",
                "status": "accepted",
                "role_ids": ["r-read"],
                "role_names": ["Domain Administrator Read Only"],
                "user_id": "u1",
            }
        ],
        ledger=[],
        adopt_existing=True,
    )
    assert adopted["actions"] == [
        {
            "action": "adopt_member",
            "email": "existing@example.com",
            "member_id": "m-existing",
            "current_status": "accepted",
            "display_name": "Existing",
            "halo_agent_id": 100,
            "from_role_names": ["Domain Administrator Read Only"],
            "role_names": ["Domain Administrator Read Only"],
            "role_ids": ["r-read"],
            "update_roles": False,
        }
    ]


def test_plan_blocks_removing_or_downgrading_last_super_admin(team: Any) -> None:
    blocked = team.plan_members(
        account_id="acct-1",
        desired_technicians=[],
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-super",
                "email": "owner@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u1",
            }
        ],
        ledger=[
            {
                "account_id": "acct-1",
                "email": "owner@example.com",
                "status": "active",
                "member_id": "m-super",
            }
        ],
        adopt_existing=False,
        allow_super_admin_changes=True,
    )
    assert blocked["blocked"][0]["action"] == "remove"
    assert "last accepted Super Administrator" in blocked["blocked"][0]["blocked"]

    allowed = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("tech@example.com", "Tech", ["Domain Administrator Read Only"])
        ),
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-owner",
                "email": "owner@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u1",
            },
            {
                "id": "m-tech",
                "email": "tech@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u2",
            },
        ],
        ledger=[
            {
                "account_id": "acct-1",
                "email": "tech@example.com",
                "status": "active",
                "member_id": "m-tech",
            }
        ],
        adopt_existing=False,
        allow_super_admin_changes=True,
    )
    assert not allowed["blocked"]


def test_plan_requires_explicit_flag_for_super_admin_changes(team: Any) -> None:
    plan = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("tech@example.com", "Tech", ["Domain Administrator Read Only"])
        ),
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-owner",
                "email": "owner@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u1",
            },
            {
                "id": "m-tech",
                "email": "tech@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u2",
            },
        ],
        ledger=[
            {
                "account_id": "acct-1",
                "email": "tech@example.com",
                "status": "active",
                "member_id": "m-tech",
            }
        ],
        adopt_existing=False,
    )
    assert (
        "allow_super_admin_changes=true" in plan["blocked"][0]["blocked"]
        and "last accepted Super Administrator" not in plan["blocked"][0]["blocked"]
    )


def test_plan_requires_explicit_flag_for_granting_super_admin(team: Any) -> None:
    invite = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("new@example.com", "New", ["Super Administrator - All Privileges"])
        ),
        roles=ROLE_PAGE,
        members=[],
        ledger=[],
        adopt_existing=False,
    )
    assert "Granting Super Administrator" in invite["blocked"][0]["blocked"]
    allowed_invite = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("new@example.com", "New", ["Super Administrator - All Privileges"])
        ),
        roles=ROLE_PAGE,
        members=[],
        ledger=[],
        adopt_existing=False,
        allow_super_admin_changes=True,
    )
    assert not allowed_invite["blocked"]

    promote = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("tech@example.com", "Tech", ["Super Administrator - All Privileges"])
        ),
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-tech",
                "email": "tech@example.com",
                "status": "accepted",
                "role_ids": ["r-read"],
                "role_names": ["Domain Administrator Read Only"],
                "user_id": "u1",
            }
        ],
        ledger=[
            {
                "account_id": "acct-1",
                "email": "tech@example.com",
                "status": "active",
                "member_id": "m-tech",
            }
        ],
        adopt_existing=False,
    )
    assert "Granting Super Administrator" in promote["blocked"][0]["blocked"]


def test_plan_treats_policy_members_as_unmanaged_and_blocks_changes(
    team: Any,
) -> None:
    plan = team.plan_members(
        account_id="acct-1",
        desired_technicians=make_desired(
            ("policy@example.com", "Policy Owner", ["Domain Administrator Read Only"]),
            ("tech@example.com", "Tech", ["Domain Administrator Read Only"]),
        ),
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-policy",
                "email": "policy@example.com",
                "status": "accepted",
                "role_ids": [],
                "role_names": [],
                "has_policies": True,
                "policy_groups": ["account_admin"],
                "user_id": "u1",
            },
            {
                "id": "m-tech",
                "email": "tech@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "has_policies": False,
                "user_id": "u2",
            },
        ],
        ledger=[
            {
                "account_id": "acct-1",
                "email": "tech@example.com",
                "status": "active",
                "member_id": "m-tech",
            }
        ],
        adopt_existing=True,
        allow_super_admin_changes=True,
    )
    emails = {action["email"] for action in plan["actions"]}
    assert emails == {"tech@example.com"}
    assert "policy-based members exist" in plan["actions"][0]["blocked"]
    unmanaged = {row["email"]: row for row in plan["unmanaged_members"]}
    assert unmanaged["policy@example.com"]["reason"] == "policy_based_access"


def test_plan_blocks_account_remap_for_active_ledger_row(team: Any) -> None:
    plan = team.plan_members(
        account_id="acct-new",
        desired_technicians=make_desired(
            ("managed@example.com", "Managed", ["Domain Administrator Read Only"])
        ),
        roles=ROLE_PAGE,
        members=[],
        ledger=[
            {
                "account_id": "acct-old",
                "email": "managed@example.com",
                "status": "active",
                "member_id": "m-old",
            }
        ],
        adopt_existing=False,
    )
    assert plan["actions"] == [
        {
            "action": "account_remap",
            "email": "managed@example.com",
            "member_id": "m-old",
            "from_account_id": "acct-old",
            "to_account_id": "acct-new",
            "blocked": (
                "Ledger membership belongs to a different Cloudflare account; "
                "reconcile the old account membership before remapping."
            ),
        }
    ]
    assert plan["stale_ledger"] == [
        {
            "email": "managed@example.com",
            "member_id": "m-old",
            "reason": "account_remap_blocked",
        }
    ]


def test_plan_reports_stale_ledger_rows_without_acting(team: Any) -> None:
    plan = team.plan_members(
        account_id="acct-new",
        desired_technicians=make_desired(
            ("managed@example.com", "Managed", ["Domain Administrator Read Only"])
        ),
        roles=ROLE_PAGE,
        members=[
            {
                "id": "m-new",
                "email": "managed@example.com",
                "status": "accepted",
                "role_ids": ["r-read"],
                "role_names": ["Domain Administrator Read Only"],
                "user_id": "u1",
            },
            {
                "id": "m-old",
                "email": "gone@example.com",
                "status": "accepted",
                "role_ids": ["r-read"],
                "role_names": ["Domain Administrator Read Only"],
                "user_id": "u2",
            },
        ],
        ledger=[
            {
                "account_id": "acct-new",
                "email": "managed@example.com",
                "status": "active",
                "member_id": "m-old",
            },
            {
                "account_id": "acct-old",
                "email": "gone@example.com",
                "status": "active",
                "member_id": "m-old",
            },
        ],
        adopt_existing=True,
    )
    assert [action["action"] for action in plan["actions"]] == ["adopt_member"]
    assert {row["reason"] for row in plan["stale_ledger"]} == {
        "account_mismatch",
        "account_or_member_mismatch",
    }


@pytest.mark.asyncio
async def test_audit_and_sync_preview_do_not_write(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 11,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                }
            ],
            "skipped": [],
            "total_agents": 1,
        }

    client = FakeClient(ROLE_PAGE, [])

    async def fake_connect(organization_id: str) -> FakeClient:
        assert organization_id == PROVIDER_ORG
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=PROVIDER_ORG, name="Provider")

    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)
    cf.organizations.get = org_get
    cf.config.value = ""

    audit = await cf.team.audit_team_access(PROVIDER_ORG)
    preview = await cf.team.sync_team_access(PROVIDER_ORG, apply=False)

    assert audit["organization"]["is_provider"] is True
    assert audit["read_only"] is True and preview["read_only"] is True
    assert audit["summary"]["invite"] == 1
    assert audit["actions"][0]["role_names"] == ["Administrator Read Only"]
    assert preview["actions"] == audit["actions"]
    assert client.calls == []
    assert cf.tables.upserts == [] and cf.tables.bulk == []


@pytest.mark.asyncio
async def test_sync_apply_writes_members_then_ledger(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {"halo_agent_id": 1, "email": "new@example.com", "display_name": "New"},
                {
                    "halo_agent_id": 2,
                    "email": "managed@example.com",
                    "display_name": "Managed",
                },
            ],
            "skipped": [],
            "total_agents": 2,
        }

    client = FakeClient(
        ROLE_PAGE,
        [
            {
                "id": "m-managed",
                "email": "managed@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u2",
            },
            {
                "id": "m-owner",
                "email": "owner@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u0",
            },
            {
                "id": "m-gone",
                "email": "gone@example.com",
                "status": "accepted",
                "role_ids": ["r-read"],
                "role_names": ["Domain Administrator Read Only"],
                "user_id": "u3",
            },
        ],
    )
    cf.tables.rows["cloudflare_team_memberships"] = [
        {
            "organization_id": PROVIDER_ORG,
            "account_id": "acct-1",
            "email": "managed@example.com",
            "member_id": "m-managed",
            "role_names": ["Super Administrator - All Privileges"],
            "status": "active",
            "first_managed_at": "2026-01-01T00:00:00Z",
        },
        {
            "organization_id": PROVIDER_ORG,
            "account_id": "acct-1",
            "email": "gone@example.com",
            "member_id": "m-gone",
            "role_names": ["Domain Administrator Read Only"],
            "status": "active",
            "first_managed_at": "2026-01-01T00:00:00Z",
        },
    ]

    async def fake_roster_call() -> dict[str, Any]:
        return await fake_roster()

    async def fake_connect(organization_id: str) -> FakeClient:
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=PROVIDER_ORG, name="Provider")

    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster_call
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)
    cf.organizations.get = org_get

    result = await cf.team.sync_team_access(
        PROVIDER_ORG,
        apply=True,
        allow_super_admin_changes=True,
        run_id="run-1",
    )

    assert result["mode"] == "apply" and result["read_only"] is False
    assert result["outcomes"] == {
        "applied": 3,
        "applied_ledger_failed": 0,
        "failed": 0,
        "skipped": 0,
    }
    assert result["ledger_failure"] is None
    assert result["ledger_updated"] == 3
    assert "bulk" in cf.tables.scopes
    assert client.calls == [
        ("update", "m-managed", ("r-read",)),
        ("invite", "new@example.com", ("r-read",)),
        ("remove", "m-gone", ()),
    ]
    assert [entry[0] for entry in cf.tables.bulk] == [
        "cloudflare_team_memberships",
        "cloudflare_team_memberships",
        "cloudflare_team_memberships",
    ]
    documents = [doc for _, docs in cf.tables.bulk for doc in docs]
    by_email = {doc["data"]["email"]: doc["data"] for doc in documents}
    assert by_email["new@example.com"]["status"] == "pending"
    assert by_email["managed@example.com"]["role_names"] == [
        "Domain Administrator Read Only"
    ]
    assert by_email["gone@example.com"]["status"] == "removed"
    assert by_email["gone@example.com"]["removed_at"]


@pytest.mark.asyncio
async def test_customer_sync_uses_enabled_grants_and_ignores_inactive_halo(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                }
            ],
            "skipped": [],
            "total_agents": 1,
        }

    client = FakeClient(ROLE_PAGE, [])

    async def fake_connect(organization_id: str) -> FakeClient:
        assert organization_id == CUSTOMER_ORG
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=CUSTOMER_ORG, name="Customer")

    cf.tables.rows["cloudflare_team_grants"] = [
        {
            "organization_id": CUSTOMER_ORG,
            "email": "tech@example.com",
            "role_names": ["Domain Administrator Read Only"],
            "enabled": True,
        },
        {
            "organization_id": CUSTOMER_ORG,
            "email": "disabled-grant@example.com",
            "role_names": ["Domain Administrator Read Only"],
            "enabled": False,
        },
        {
            "organization_id": CUSTOMER_ORG,
            "email": "gone@example.com",
            "role_names": ["Domain Administrator Read Only"],
            "enabled": True,
        },
    ]
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)
    cf.organizations.get = org_get

    result = await cf.team.sync_team_access(CUSTOMER_ORG, apply=False)

    assert result["desired_count"] == 1
    assert result["ignored_grants"] == [
        {"email": "gone@example.com", "reason": "not_active_halo_technician"}
    ]
    assert result["summary"]["invite"] == 1
    assert client.calls == []


@pytest.mark.asyncio
async def test_sync_apply_refuses_blocked_last_super_admin_before_writes(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                }
            ],
            "skipped": [],
            "total_agents": 1,
        }

    client = FakeClient(
        ROLE_PAGE,
        [
            {
                "id": "m-super",
                "email": "owner@example.com",
                "status": "accepted",
                "role_ids": ["r-super"],
                "role_names": ["Super Administrator - All Privileges"],
                "user_id": "u1",
            }
        ],
    )
    cf.tables.rows["cloudflare_team_memberships"] = [
        {
            "organization_id": PROVIDER_ORG,
            "account_id": "acct-1",
            "email": "owner@example.com",
            "member_id": "m-super",
            "role_names": ["Super Administrator - All Privileges"],
            "status": "active",
            "first_managed_at": "2026-01-01T00:00:00Z",
        }
    ]

    async def fake_connect(organization_id: str) -> FakeClient:
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=PROVIDER_ORG, name="Provider")

    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)
    cf.organizations.get = org_get

    with pytest.raises(ValueError, match="last accepted Super Administrator"):
        await cf.team.sync_team_access(
            PROVIDER_ORG, apply=True, allow_super_admin_changes=True
        )
    assert client.calls == []
    assert cf.tables.bulk == []


@pytest.mark.asyncio
async def test_sync_apply_reports_partial_failure_and_roster_gaps(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def incomplete_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                }
            ],
            "skipped": [{"halo_agent_id": 2, "reason": "missing_or_invalid_email"}],
            "total_agents": 2,
        }

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=PROVIDER_ORG, name="Provider")

    client = FakeClient(ROLE_PAGE, [])

    async def fake_connect(organization_id: str) -> FakeClient:
        return client

    cf.organizations.get = org_get
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", incomplete_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)
    preview = await cf.team.sync_team_access(PROVIDER_ORG, apply=False)
    assert preview["roster_blockers"] == [
        {
            "code": "incomplete_halo_roster",
            "count": 1,
            "agent_ids": [2],
        }
    ]
    with pytest.raises(ValueError, match="roster is incomplete"):
        await cf.team.sync_team_access(PROVIDER_ORG, apply=True)

    async def two_tech_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "good@example.com",
                    "display_name": "Good",
                },
                {"halo_agent_id": 2, "email": "bad@example.com", "display_name": "Bad"},
            ],
            "skipped": [],
            "total_agents": 2,
        }

    client.fail_add = {"bad@example.com"}
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", two_tech_roster
    )

    result = await cf.team.sync_team_access(PROVIDER_ORG, apply=True)

    assert result["outcomes"] == {
        "applied": 1,
        "applied_ledger_failed": 0,
        "failed": 1,
        "skipped": 0,
    }
    assert result["failed"] == [
        {
            "action": "invite",
            "email": "bad@example.com",
            "reason": "simulated invite failure",
        }
    ]
    assert result["ledger_updated"] == 1
    _, documents = cf.tables.bulk[0]
    assert [doc["data"]["email"] for doc in documents] == ["good@example.com"]


@pytest.mark.asyncio
async def test_sync_apply_skips_actions_after_write_budget(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                }
            ],
            "skipped": [],
            "total_agents": 1,
        }

    client = FakeClient(ROLE_PAGE, [])

    async def fake_connect(organization_id: str) -> FakeClient:
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=PROVIDER_ORG, name="Provider")

    cf.organizations.get = org_get
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)
    ticks = iter([0.0, 181.0])
    monkeypatch.setattr(cf.team, "time", SimpleNamespace(monotonic=lambda: next(ticks)))

    result = await cf.team.sync_team_access(PROVIDER_ORG, apply=True)

    assert result["outcomes"] == {
        "applied": 0,
        "applied_ledger_failed": 0,
        "failed": 0,
        "skipped": 1,
    }
    assert result["actions"][0]["reason"] == "write_time_budget_exceeded"
    assert client.calls == []


@pytest.mark.asyncio
async def test_provider_roles_cannot_grant_super_admin_without_allow_flag(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                }
            ],
            "skipped": [],
            "total_agents": 1,
        }

    client = FakeClient(ROLE_PAGE, [])

    async def fake_connect(organization_id: str) -> FakeClient:
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=PROVIDER_ORG, name="Provider")

    cf.organizations.get = org_get
    cf.config.value = "Super Administrator - All Privileges"
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)

    preview = await cf.team.sync_team_access(PROVIDER_ORG, apply=False)
    assert "Granting Super Administrator" in preview["blocked"][0]["blocked"]
    with pytest.raises(ValueError, match="Granting Super Administrator"):
        await cf.team.sync_team_access(PROVIDER_ORG, apply=True)
    assert client.calls == []


@pytest.mark.asyncio
async def test_set_grant_validates_customer_roster_and_applies_row(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                }
            ],
            "skipped": [],
            "total_agents": 1,
        }

    async def org_get(org_id: str) -> Any:
        if org_id == PROVIDER_ORG:
            return SimpleNamespace(id=PROVIDER_ORG, name="Provider")
        return SimpleNamespace(id=CUSTOMER_ORG, name="Customer")

    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    cf.organizations.get = org_get

    with pytest.raises(ValueError, match="Provider account membership"):
        await cf.team.set_team_grant(
            PROVIDER_ORG,
            "tech@example.com",
            role_names_csv="Domain Administrator Read Only",
            enabled=True,
            apply=False,
        )
    with pytest.raises(ValueError, match="not an active HaloPSA technician"):
        await cf.team.set_team_grant(
            CUSTOMER_ORG,
            "missing@example.com",
            role_names_csv="Domain Administrator Read Only",
            enabled=True,
            apply=False,
        )

    preview = await cf.team.set_team_grant(
        CUSTOMER_ORG,
        "Tech@Example.com",
        role_names_csv=" Analytics ",
        enabled=True,
        apply=False,
        updated_by="admin@example.com",
    )
    assert preview["read_only"] is True
    assert preview["grant"]["email"] == "tech@example.com"
    assert preview["grant"]["role_mode"] == "explicit"
    assert preview["grant"]["role_names"] == ["Analytics"]
    assert cf.tables.upserts == []

    applied = await cf.team.set_team_grant(
        CUSTOMER_ORG,
        "Tech@Example.com",
        role_names_csv=" Analytics ",
        enabled=True,
        apply=True,
        updated_by="admin@example.com",
    )
    assert applied["mode"] == "apply"
    assert cf.tables.upserts[0][0] == "cloudflare_team_grants"
    assert cf.tables.upserts[0][2]["enabled"] is True
    assert cf.tables.upserts[0][2]["role_mode"] == "explicit"


@pytest.mark.asyncio
async def test_connect_requires_exact_org_mapping_and_never_uses_global_default(
    cf: SimpleNamespace,
) -> None:
    async def missing_mapping(
        name: str, scope: str | None = None, entity_id: str | None = None
    ) -> Any:
        assert name == cf.members.INTEGRATION_NAME and scope == CUSTOMER_ORG
        return None

    async def forbidden_get(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("global integration fallback must not be used")

    cf.integrations.get_mapping = missing_mapping
    cf.integrations.get = forbidden_get
    with pytest.raises(RuntimeError, match="not mapped for this organization"):
        await cf.members.connect(CUSTOMER_ORG)

    async def wrong_org_mapping(
        name: str, scope: str | None = None, entity_id: str | None = None
    ) -> Any:
        return SimpleNamespace(
            organization_id=OTHER_ORG,
            entity_id="a" * 32,
            entity_name="Other",
            config={"api_token": "secret"},
        )

    cf.integrations.get_mapping = wrong_org_mapping
    with pytest.raises(RuntimeError, match="does not belong to the requested"):
        await cf.members.connect(CUSTOMER_ORG)


@pytest.mark.asyncio
async def test_sync_reports_ledger_failure_after_invite_and_skips_rest(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {"halo_agent_id": 1, "email": "one@example.com", "display_name": "One"},
                {"halo_agent_id": 2, "email": "two@example.com", "display_name": "Two"},
            ],
            "skipped": [],
            "total_agents": 2,
        }

    client = FakeClient(ROLE_PAGE, [])

    async def fake_connect(organization_id: str) -> FakeClient:
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=PROVIDER_ORG, name="Provider")

    cf.organizations.get = org_get
    cf.tables.fail_bulk = True
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)

    result = await cf.team.sync_team_access(PROVIDER_ORG, apply=True)

    assert result["outcomes"] == {
        "applied": 0,
        "applied_ledger_failed": 1,
        "failed": 0,
        "skipped": 1,
    }
    assert result["ledger_failure"] == {
        "action": "invite",
        "email": "one@example.com",
        "reason": "RuntimeError",
    }
    assert result["failed"] == [
        {
            "action": "invite",
            "email": "one@example.com",
            "reason": "ledger_save_failed:RuntimeError",
        }
    ]
    assert [action["outcome"] for action in result["actions"]] == [
        "applied_ledger_failed",
        "skipped",
    ]
    assert client.calls == [("invite", "one@example.com", ("r-read",))]


@pytest.mark.asyncio
async def test_provider_context_is_required_and_mismatched_provider_uuid_is_not_provider(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                }
            ],
            "skipped": [],
            "total_agents": 1,
        }

    grid = FakeClient(ROLE_PAGE, [])

    async def fake_connect(organization_id: str) -> FakeClient:
        return grid

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=org_id, name="Target")

    cf.organizations.get = org_get
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)

    cf.context.organization = None
    with pytest.raises(ValueError, match="Provider organization execution context"):
        await cf.team.audit_team_access(PROVIDER_ORG)

    cf.context.organization = SimpleNamespace(id=PROVIDER_ORG, is_provider=False)
    with pytest.raises(ValueError, match="Provider organization execution context"):
        await cf.team.audit_team_access(PROVIDER_ORG)

    with pytest.raises(ValueError, match="valid Bifrost organization UUID"):
        await cf.team.audit_team_access("not-a-uuid")

    cf.context.organization = SimpleNamespace(id=PROVIDER_ORG, is_provider=True)
    cf.context.org_id = PROVIDER_ORG
    result = await cf.team.audit_team_access(MISMATCHED_ORG)
    assert result["organization"]["is_provider"] is False
    assert result["summary"]["invite"] == 0

    with pytest.raises(RuntimeError, match="32-character hexadecimal account ID"):
        cf.members.CloudflareMembersClient("token", "not-an-account-id")


@pytest.mark.asyncio
async def test_workflows_require_platform_admin_and_validate_bool(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("audit", "sync", "grants"):
        monkeypatch.delitem(sys.modules, f"cloudflare_{name}_workflow", raising=False)
        spec = importlib.util.spec_from_file_location(
            f"cloudflare_{name}_workflow", ROOT / "functions" / f"{name}.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"cloudflare_{name}_workflow"] = module
        spec.loader.exec_module(module)
        if name == "audit":
            cf.audit = module
        elif name == "sync":
            cf.sync = module
        else:
            cf.grants = module

    cf.context.is_platform_admin = False
    with pytest.raises(ValueError, match="Platform administrator access"):
        await cf.audit.audit_cloudflare_team_access()
    cf.context.is_platform_admin = True

    with pytest.raises(ValueError, match="apply, adopt_existing"):
        await cf.sync.sync_cloudflare_team_access(apply="yes")
    with pytest.raises(ValueError, match="enabled and apply"):
        await cf.grants.set_cloudflare_team_grant(
            CUSTOMER_ORG, "tech@example.com", enabled="yes"
        )

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise OSError("platform socket unavailable")

    monkeypatch.setattr(cf.sync, "sync_team_access", boom)
    with pytest.raises(ValueError, match="Bifrost or integration I/O"):
        await cf.sync.sync_cloudflare_team_access()


def test_team_role_presets_validate_denied_roles_and_union(cf: SimpleNamespace) -> None:
    presets = cf.team.team_role_presets
    for denied in (
        "Super Administrator - All Privileges",
        "Administrator",
        "Billing Read",
        "Workers Platform Admin",
        "Cloudflare Pages Admin",
        "Cloudflare R2 Admin",
        "D1 Admin",
        "Workers KV Storage Admin",
        "Workflows Admin",
    ):
        with pytest.raises(ValueError, match="forbidden role"):
            presets.validate_role_presets({"Bad Team": [denied]})
    for bad in ([], {"": ["Analytics"]}, {"Team": "Analytics"}, {"Team": [""]}):
        with pytest.raises(ValueError):
            presets.validate_role_presets(bad)
    with pytest.raises(ValueError, match="duplicate role"):
        presets.validate_role_presets({"Team": ["Analytics", "analytics"]})
    with pytest.raises(ValueError, match="duplicate team"):
        presets.validate_role_presets({"Team": ["Analytics"], " team ": []})

    configured = presets.validate_role_presets(TEAM_ROLE_PRESETS)
    roles, source = presets.roles_for_teams(
        [
            {"id": 11, "name": "Field Engineers"},
            {"id": 9, "name": "Project Engineers"},
            {"id": 3, "name": "Dispatch"},
            {"id": 999, "name": "Unknown"},
        ],
        configured,
    )
    assert roles == sorted(PROJECT_ENGINEER_ROLES)
    assert [team["name"] for team in source] == [
        "Dispatch",
        "Field Engineers",
        "Project Engineers",
    ]
    infra_roles, _ = presets.roles_for_teams(
        [
            {"id": 14, "name": "Infrastructure"},
            {"id": 11, "name": "Field Engineers"},
        ],
        configured,
    )
    assert infra_roles == sorted(INFRASTRUCTURE_ROLES)
    no_roles, no_source = presets.roles_for_teams(
        [
            {"id": 3, "name": "Dispatch"},
            {"id": 2, "name": "Sales"},
            {"id": 13, "name": "Administration"},
        ],
        configured,
    )
    assert no_roles == []
    assert [team["name"] for team in no_source] == [
        "Administration",
        "Dispatch",
        "Sales",
    ]
    assert all(
        not presets.is_denied_preset_role(role)
        for roles in TEAM_ROLE_PRESETS.values()
        for role in roles
    )


@pytest.mark.asyncio
async def test_customer_team_grants_use_union_and_no_team_roles_removes(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    all_roles = sorted(
        {role for role_names in TEAM_ROLE_PRESETS.values() for role in role_names}
        | {"Administrator Read Only"}
    )
    client = FakeClient(
        role_page_with(*all_roles),
        [
            {
                "id": "m-no",
                "email": "noaccess@example.com",
                "status": "accepted",
                "role_ids": [],
                "role_names": [],
                "user_id": "u2",
            }
        ],
    )

    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "field@example.com",
                    "display_name": "Field Tech",
                    "teams": [
                        {"id": 11, "name": "Field Engineers"},
                        {"id": 14, "name": "Infrastructure"},
                    ],
                },
                {
                    "halo_agent_id": 2,
                    "email": "noaccess@example.com",
                    "display_name": "Noaccess Tech",
                    "teams": [{"id": 3, "name": "Dispatch"}],
                },
            ],
            "skipped": [],
            "teams": TEAM_PAGE,
            "total_agents": 2,
        }

    async def fake_connect(organization_id: str) -> FakeClient:
        assert organization_id == CUSTOMER_ORG
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=CUSTOMER_ORG, name="Customer")

    cf.organizations.get = org_get
    cf.tables.rows["cloudflare_team_grants"] = [
        {
            "organization_id": CUSTOMER_ORG,
            "email": "field@example.com",
            "role_names": [],
            "role_mode": "teams",
            "enabled": True,
        },
        {
            "organization_id": CUSTOMER_ORG,
            "email": "noaccess@example.com",
            "role_names": [],
            "role_mode": "teams",
            "enabled": True,
        },
    ]
    cf.tables.rows["cloudflare_team_memberships"] = [
        {
            "organization_id": CUSTOMER_ORG,
            "account_id": "acct-1",
            "email": "noaccess@example.com",
            "member_id": "m-no",
            "status": "active",
            "first_managed_at": "2026-01-01T00:00:00Z",
        }
    ]
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)

    result = await cf.team.sync_team_access(CUSTOMER_ORG, apply=False)

    assert result["desired_count"] == 1
    assert result["ignored_grants"] == [
        {"email": "noaccess@example.com", "reason": "no_team_roles"}
    ]
    desired = result["desired_members"][0]
    assert desired["email"] == "field@example.com"
    assert desired["role_mode"] == "teams"
    assert desired["effective_role_names"] == sorted(INFRASTRUCTURE_ROLES)
    assert desired["role_names"] == sorted(INFRASTRUCTURE_ROLES)
    assert [team["name"] for team in desired["source_teams"]] == [
        "Field Engineers",
        "Infrastructure",
    ]
    actions = {action["email"]: action for action in result["actions"]}
    assert actions["field@example.com"]["action"] == "invite"
    assert actions["field@example.com"]["role_names"] == sorted(INFRASTRUCTURE_ROLES)
    assert actions["noaccess@example.com"]["action"] == "remove"
    assert client.calls == []


@pytest.mark.asyncio
async def test_customer_explicit_override_replaces_team_presets(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(role_page_with("Analytics"), [])

    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                    "teams": [{"id": 14, "name": "Infrastructure"}],
                }
            ],
            "skipped": [],
            "teams": TEAM_PAGE,
            "total_agents": 1,
        }

    async def fake_connect(organization_id: str) -> FakeClient:
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=CUSTOMER_ORG, name="Customer")

    cf.organizations.get = org_get
    cf.tables.rows["cloudflare_team_grants"] = [
        {
            "organization_id": CUSTOMER_ORG,
            "email": "tech@example.com",
            "role_names": ["Analytics"],
            "role_mode": "explicit",
            "enabled": True,
        }
    ]
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)

    result = await cf.team.sync_team_access(CUSTOMER_ORG, apply=False)

    desired = result["desired_members"][0]
    assert desired["role_mode"] == "explicit"
    assert desired["role_names"] == ["Analytics"]
    assert desired["effective_role_names"] == ["Analytics"]
    assert desired["source_teams"] == []
    assert result["actions"][0]["role_names"] == ["Analytics"]


@pytest.mark.asyncio
async def test_team_drift_and_missing_teams_block_apply(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(ROLE_PAGE, [])

    async def fake_connect(organization_id: str) -> FakeClient:
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=PROVIDER_ORG, name="Provider")

    cf.organizations.get = org_get
    cf.config.value = ""
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)

    drifted_teams = copy.deepcopy(TEAM_PAGE)
    for team in drifted_teams:
        if team["id"] == 14:
            team["name"] = "Infrastructure Ops"
    roster = {
        "technicians": [
            {
                "halo_agent_id": 1,
                "email": "tech@example.com",
                "display_name": "Tech",
                "teams": [{"id": 14, "name": "Infrastructure Ops"}],
            }
        ],
        "skipped": [],
        "teams": drifted_teams,
        "total_agents": 1,
    }

    async def drift_roster() -> dict[str, Any]:
        return roster

    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", drift_roster
    )
    preview = await cf.team.sync_team_access(PROVIDER_ORG, apply=False)
    assert preview["roster_blockers"] == [
        {
            "code": "halo_team_configuration_drift",
            "team_name": "Infrastructure",
            "reason": "missing",
        }
    ]
    with pytest.raises(ValueError, match="roster is incomplete"):
        await cf.team.sync_team_access(PROVIDER_ORG, apply=True)

    async def missing_teams_roster() -> dict[str, Any]:
        return {
            "technicians": roster["technicians"],
            "skipped": [{"halo_agent_id": 2, "reason": "missing_teams"}],
            "teams": TEAM_PAGE,
            "total_agents": 2,
        }

    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", missing_teams_roster
    )
    preview = await cf.team.sync_team_access(PROVIDER_ORG, apply=False)
    assert preview["roster_blockers"] == [
        {
            "code": "incomplete_halo_roster",
            "count": 1,
            "agent_ids": [2],
        }
    ]
    with pytest.raises(ValueError, match="roster is incomplete"):
        await cf.team.sync_team_access(PROVIDER_ORG, apply=True)
    assert client.calls == []


@pytest.mark.asyncio
async def test_set_grant_role_mode_teams_explicit_and_preset_guard(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                    "teams": [{"id": 14, "name": "Infrastructure"}],
                }
            ],
            "skipped": [],
            "teams": TEAM_PAGE,
            "total_agents": 1,
        }

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=CUSTOMER_ORG, name="Customer")

    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    cf.organizations.get = org_get

    preview = await cf.team.set_team_grant(
        CUSTOMER_ORG,
        "tech@example.com",
        role_names_csv="",
        enabled=True,
        apply=False,
    )
    assert preview["grant"]["role_mode"] == "teams"
    assert preview["grant"]["role_names"] == []
    assert preview["effective_role_names"] == sorted(INFRASTRUCTURE_ROLES)
    assert [team["name"] for team in preview["source_teams"]] == ["Infrastructure"]
    assert preview["source_teams"][0]["role_names"] == list(INFRASTRUCTURE_ROLES)

    with pytest.raises(ValueError, match="allow_out_of_preset_roles=true"):
        await cf.team.set_team_grant(
            CUSTOMER_ORG,
            "tech@example.com",
            role_names_csv="Domain Administrator Read Only",
            enabled=True,
            apply=False,
            role_mode="explicit",
        )
    allowed = await cf.team.set_team_grant(
        CUSTOMER_ORG,
        "tech@example.com",
        role_names_csv="Domain Administrator Read Only",
        enabled=True,
        apply=False,
        role_mode="explicit",
        allow_out_of_preset_roles=True,
    )
    assert allowed["grant"]["role_mode"] == "explicit"
    assert allowed["grant"]["role_names"] == ["Domain Administrator Read Only"]
    assert allowed["effective_role_names"] == ["Domain Administrator Read Only"]
    with pytest.raises(ValueError, match="cannot be used with role_mode='teams'"):
        await cf.team.set_team_grant(
            CUSTOMER_ORG,
            "tech@example.com",
            role_names_csv="Analytics",
            enabled=True,
            apply=False,
            role_mode="teams",
        )
    with pytest.raises(ValueError, match="role_mode must be 'teams' or 'explicit'"):
        await cf.team.set_team_grant(
            CUSTOMER_ORG,
            "tech@example.com",
            role_names_csv="",
            enabled=True,
            apply=False,
            role_mode="bogus",
        )
    applied = await cf.team.set_team_grant(
        CUSTOMER_ORG,
        "tech@example.com",
        role_names_csv="",
        enabled=True,
        apply=True,
    )
    assert applied["mode"] == "apply"
    assert cf.tables.upserts[0][2]["role_mode"] == "teams"
    assert cf.tables.upserts[0][2]["role_names"] == []
    assert cf.tables.upserts[0][2]["enabled"] is True


@pytest.mark.asyncio
async def test_custom_team_presets_match_by_name_without_team_ids(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    cf.config.team_presets = {
        "Service Desk": ["Analytics", "DNS Record Read"],
        "Network Operations": ["Analytics", "DNS Record Admin"],
        "No Access": [],
    }
    custom_teams = [
        {"id": 501, "name": "Service Desk", "inactive": False},
        {"id": 777, "name": "Network Operations", "inactive": False},
        {"id": 900, "name": "No Access", "inactive": False},
    ]
    client = FakeClient(
        role_page_with("Analytics", "DNS Record Read", "DNS Record Admin"), []
    )

    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "delegated@example.com",
                    "display_name": "Delegated Tech",
                    "teams": [
                        {"id": 777, "name": "Network Operations"},
                        {"id": 501, "name": "Service Desk"},
                    ],
                },
                {
                    "halo_agent_id": 2,
                    "email": "noaccess@example.com",
                    "display_name": "Noaccess Tech",
                    "teams": [{"id": 900, "name": "No Access"}],
                },
            ],
            "skipped": [],
            "teams": custom_teams,
            "total_agents": 2,
        }

    async def fake_connect(organization_id: str) -> FakeClient:
        assert organization_id == CUSTOMER_ORG
        return client

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=CUSTOMER_ORG, name="Customer")

    cf.organizations.get = org_get
    cf.tables.rows["cloudflare_team_grants"] = [
        {
            "organization_id": CUSTOMER_ORG,
            "email": "delegated@example.com",
            "role_names": [],
            "role_mode": "teams",
            "enabled": True,
        },
        {
            "organization_id": CUSTOMER_ORG,
            "email": "noaccess@example.com",
            "role_names": [],
            "role_mode": "teams",
            "enabled": True,
        },
    ]
    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    monkeypatch.setattr(cf.team.cloudflare_members, "connect", fake_connect)

    result = await cf.team.sync_team_access(CUSTOMER_ORG, apply=False)

    assert result["desired_count"] == 1
    assert result["ignored_grants"] == [
        {"email": "noaccess@example.com", "reason": "no_team_roles"}
    ]
    desired = result["desired_members"][0]
    assert desired["effective_role_names"] == sorted(
        ["Analytics", "DNS Record Read", "DNS Record Admin"]
    )
    assert [team["name"] for team in desired["source_teams"]] == [
        "Network Operations",
        "Service Desk",
    ]
    assert result["actions"][0]["email"] == "delegated@example.com"
    assert result["actions"][0]["role_names"] == sorted(
        ["Analytics", "DNS Record Read", "DNS Record Admin"]
    )
    # Both an already-decoded JSON object and its JSON text are accepted.
    assert cf.team._configured_role_presets(
        TEAM_ROLE_PRESETS
    ) == cf.team._configured_role_presets(json.dumps(TEAM_ROLE_PRESETS))


@pytest.mark.asyncio
async def test_missing_or_invalid_team_presets_block_team_mode(
    cf: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_roster() -> dict[str, Any]:
        return {
            "technicians": [
                {
                    "halo_agent_id": 1,
                    "email": "tech@example.com",
                    "display_name": "Tech",
                    "teams": [{"id": 14, "name": "Infrastructure"}],
                }
            ],
            "skipped": [],
            "teams": TEAM_PAGE,
            "total_agents": 1,
        }

    async def org_get(org_id: str) -> Any:
        return SimpleNamespace(id=CUSTOMER_ORG, name="Customer")

    monkeypatch.setattr(
        cf.team.halo_technicians, "load_active_technicians", fake_roster
    )
    cf.organizations.get = org_get

    cf.config.team_presets = ""
    with pytest.raises(ValueError, match="no Halo team presets"):
        await cf.team.set_team_grant(
            CUSTOMER_ORG,
            "tech@example.com",
            role_names_csv="",
            enabled=True,
            apply=False,
            role_mode="teams",
        )
    cf.config.team_presets = "{not-json"
    with pytest.raises(ValueError, match="valid JSON"):
        await cf.team.sync_team_access(CUSTOMER_ORG, apply=False)
    cf.config.team_presets = ["Analytics"]
    with pytest.raises(ValueError, match="JSON object"):
        await cf.team.sync_team_access(CUSTOMER_ORG, apply=False)
    cf.config.team_presets = {"Infrastructure": ["Administrator"]}
    with pytest.raises(ValueError, match="forbidden role"):
        await cf.team.sync_team_access(CUSTOMER_ORG, apply=False)


def test_manifests_and_solution_metadata_match() -> None:
    assert (ROOT / "bifrost.solution.yaml").read_text().startswith("slug: cloudflare\n")
    definition = json.loads((ROOT / "integration-definition.json").read_text())
    assert definition["name"] == "CloudFlare Team Access"
    assert definition["entity_id_name"] == "Cloudflare Account ID"
    workflows = (ROOT / ".bifrost" / "workflows.yaml").read_text()
    assert "CloudFlare: Audit Team Access" in workflows
    assert "CloudFlare: Sync Team Access" in workflows
    assert "CloudFlare: Set Team Grant" in workflows
    assert "permission: configs.read" in workflows
    tables = (ROOT / ".bifrost" / "tables.yaml").read_text()
    assert "cloudflare_team_grants" in tables
    assert "cloudflare_team_memberships" in tables
    configs = yaml.safe_load((ROOT / ".bifrost" / "configs.yaml").read_text())[
        "configs"
    ]
    entries = {entry["key"]: entry for entry in configs.values()}
    assert "cloudflare_team_provider_roles_csv" in entries
    preset_entry = entries["cloudflare_team_role_presets_json"]
    assert preset_entry["type"] == "json"
    assert json.loads(preset_entry["default"]) == TEAM_ROLE_PRESETS


def test_solution_source_has_no_installation_specific_bindings() -> None:
    forbidden = ("00000000-0000-0000-0000-000000000002",)
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or "tests" in path.parts:
            continue
        text = path.read_text(encoding="utf-8").casefold()
        for value in forbidden:
            assert value not in text, f"{path.relative_to(ROOT)} contains {value!r}"
