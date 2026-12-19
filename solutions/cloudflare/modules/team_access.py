"""CloudFlare team access reconciliation, preview/apply service and grants."""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from typing import Any
from uuid import UUID

import modules.cloudflare_members as cloudflare_members
import modules.halo_technicians as halo_technicians
import modules.team_role_presets as team_role_presets
from bifrost import config, context, organizations, tables
from modules.cloudflare_members import CloudflareMemberError
from modules.halo_technicians import HaloTechnicianError
from modules.team_common import (
    normalize_email,
    parse_role_names_csv,
    utc_now_iso,
)

GRANTS_TABLE = "cloudflare_team_grants"
MEMBERSHIPS_TABLE = "cloudflare_team_memberships"
PROVIDER_ROLES_CONFIG = "cloudflare_team_provider_roles_csv"
TEAM_PRESETS_CONFIG = "cloudflare_team_role_presets_json"
DEFAULT_PROVIDER_ROLES = ("Administrator Read Only",)
MAX_TABLE_ROWS = 500
WRITE_BUDGET_SECONDS = 150.0


def _provider_scope() -> str:
    """Return the executing Provider organization's UUID for Solution data/config."""
    organization = getattr(context, "organization", None)
    scope = str(getattr(context, "org_id", "") or "").strip()
    if (
        organization is None
        or getattr(organization, "is_provider", False) is not True
        or not scope
    ):
        raise ValueError(
            "CloudFlare team access requires a Provider organization execution context."
        )
    try:
        UUID(scope)
    except ValueError:
        raise ValueError(
            "CloudFlare team access requires a valid Provider organization UUID."
        ) from None
    return scope


def _value(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _document_data(document: Any) -> dict[str, Any]:
    if document is None:
        return {}
    data = getattr(document, "data", None)
    if isinstance(data, dict):
        return dict(data)
    if isinstance(document, dict):
        nested = document.get("data")
        return dict(nested) if isinstance(nested, dict) else dict(document)
    return {}


def _row_id(organization_id: str, email: str) -> str:
    return hashlib.sha256(f"{organization_id}:{email}".encode()).hexdigest()


async def _get_organization(organization_id: str) -> dict[str, Any]:
    if (
        not isinstance(organization_id, str)
        or not organization_id.strip()
        or len(organization_id) > 64
    ):
        raise ValueError("A Bifrost organization UUID is required.")
    target = organization_id.strip()
    try:
        UUID(target)
    except ValueError:
        raise ValueError("A valid Bifrost organization UUID is required.") from None
    org = await organizations.get(target)
    if org is None:
        raise ValueError("The target Bifrost organization was not found.")
    current_org_id = _provider_scope()
    current_org = getattr(context, "organization", None)
    is_provider = bool(
        target == current_org_id and str(getattr(current_org, "id", "") or "") == target
    )
    return {
        "id": str(_value(org, "id", target)),
        "name": str(_value(org, "name", "") or ""),
        "is_provider": is_provider,
    }


async def _query_rows(table: str, organization_id: str) -> list[dict[str, Any]]:
    page = await tables.query(
        table,
        where={"organization_id": {"eq": organization_id}},
        order_by="email",
        order_dir="asc",
        limit=MAX_TABLE_ROWS,
        scope=_provider_scope(),
    )
    documents = list(getattr(page, "documents", None) or [])
    if len(documents) >= MAX_TABLE_ROWS:
        raise ValueError(
            f"The {table} table has reached its {MAX_TABLE_ROWS}-row bound."
        )
    return [_document_data(document) for document in documents]


async def _provider_roles() -> list[str]:
    raw = await config.get(PROVIDER_ROLES_CONFIG, default="", scope=_provider_scope())
    return parse_role_names_csv(raw, default=DEFAULT_PROVIDER_ROLES)


def _configured_role_presets(raw: Any) -> team_role_presets.PresetMap:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError(
                "cloudflare_team_role_presets_json must be valid JSON."
            ) from None
    return team_role_presets.validate_role_presets(raw)


async def _team_role_presets() -> team_role_presets.PresetMap:
    raw = await config.get(TEAM_PRESETS_CONFIG, default=None, scope=_provider_scope())
    return _configured_role_presets(raw)


def _role_maps(roles: list[dict[str, Any]]) -> tuple[dict[str, dict], dict[str, dict]]:
    by_name: dict[str, dict] = {}
    by_id: dict[str, dict] = {}
    for role in roles:
        role_id = str(role.get("id") or "").strip()
        name = " ".join(str(role.get("name") or "").split())
        if not role_id or not name:
            raise ValueError("Cloudflare returned an invalid role record.")
        if role_id in by_id and by_id[role_id]["name"] != name:
            raise ValueError("Cloudflare returned conflicting role records.")
        folded = name.casefold()
        if folded in by_name and by_name[folded]["id"] != role_id:
            raise ValueError("Cloudflare returned duplicate role names.")
        normalized = {"id": role_id, "name": name}
        by_id[role_id] = normalized
        by_name[folded] = normalized
    return by_name, by_id


def _resolve_roles(
    role_names: list[str], by_name: dict[str, dict], by_id: dict[str, dict]
) -> tuple[list[str], list[str]]:
    ids: list[str] = []
    names: list[str] = []
    seen: set[str] = set()
    for requested in role_names:
        role = by_name.get(requested.casefold()) or by_id.get(requested)
        if role is None:
            raise ValueError(
                f"Cloudflare role '{requested}' is not available on this account."
            )
        if role["id"] in seen:
            continue
        seen.add(role["id"])
        ids.append(role["id"])
        names.append(role["name"])
    if not ids:
        raise ValueError("At least one Cloudflare role is required.")
    return sorted(ids), sorted(names)


def _member_is_super_admin(role_names: list[str]) -> bool:
    return any("super administrator" in name.casefold() for name in role_names)


def plan_members(  # noqa: C901  deliberate preview/apply membership planner
    *,
    account_id: str,
    desired_technicians: list[dict[str, Any]],
    roles: list[dict[str, Any]],
    members: list[dict[str, Any]],
    ledger: list[dict[str, Any]],
    adopt_existing: bool,
    allow_super_admin_changes: bool = False,
) -> dict[str, Any]:
    """Pure desired-vs-current membership plan with Super Admin protection."""
    by_name, by_id = _role_maps(roles)
    desired_by_email: dict[str, dict[str, Any]] = {}
    for item in desired_technicians:
        email = normalize_email(item.get("email"))
        if email is None:
            raise ValueError("Desired technician has an invalid email address.")
        if email in desired_by_email:
            raise ValueError("Desired technician emails must be unique.")
        role_names = parse_role_names_csv(item.get("role_names"))
        role_ids, canonical = _resolve_roles(role_names, by_name, by_id)
        desired_record = {
            "email": email,
            "display_name": " ".join(str(item.get("display_name") or email).split())[
                :120
            ],
            "halo_agent_id": item.get("halo_agent_id"),
            "role_names": canonical,
            "role_ids": role_ids,
        }
        for key in ("role_mode", "source_teams", "effective_role_names"):
            if key in item:
                desired_record[key] = item[key]
        desired_by_email[email] = desired_record

    members_by_email: dict[str, dict[str, Any]] = {}
    for member in members:
        email = normalize_email(member.get("email"))
        if email is None:
            raise ValueError("Cloudflare returned a member with an invalid email.")
        if email in members_by_email:
            raise ValueError("Cloudflare returned duplicate member emails.")
        normalized_member = dict(member)
        normalized_member["email"] = email
        normalized_member["role_ids"] = sorted(
            str(role_id) for role_id in member.get("role_ids") or []
        )
        normalized_member["role_names"] = sorted(
            str(name) for name in member.get("role_names") or []
        )
        normalized_member["has_policies"] = member.get("has_policies") is True
        members_by_email[email] = normalized_member

    ledger_by_email: dict[str, dict[str, Any]] = {}
    for row in ledger:
        email = normalize_email(row.get("email"))
        if email is not None:
            ledger_by_email[email] = row

    actions: list[dict[str, Any]] = []
    unmanaged: list[dict[str, Any]] = []
    managed_existing: list[dict[str, Any]] = []
    stale_ledger: list[dict[str, Any]] = []

    for email in sorted(desired_by_email):
        desired = desired_by_email[email]
        existing = members_by_email.get(email)
        old_ledger = ledger_by_email.get(email)
        if (
            old_ledger is not None
            and str(old_ledger.get("status") or "") != "removed"
            and str(old_ledger.get("account_id") or "") != account_id
        ):
            stale_ledger.append(
                {
                    "email": email,
                    "member_id": str(old_ledger.get("member_id") or ""),
                    "reason": "account_remap_blocked",
                }
            )
            actions.append(
                {
                    "action": "account_remap",
                    "email": email,
                    "member_id": str(old_ledger.get("member_id") or ""),
                    "from_account_id": str(old_ledger.get("account_id") or ""),
                    "to_account_id": account_id,
                    "blocked": (
                        "Ledger membership belongs to a different Cloudflare "
                        "account; reconcile the old account membership before remapping."
                    ),
                }
            )
            continue
        if existing is not None and existing["has_policies"]:
            unmanaged.append(
                {
                    "email": email,
                    "status": existing["status"],
                    "role_names": existing["role_names"],
                    "reason": "policy_based_access",
                    "desired_role_names": desired["role_names"],
                    "desired_update": False,
                }
            )
            if (
                old_ledger is not None
                and str(old_ledger.get("status") or "") != "removed"
            ):
                stale_ledger.append(
                    {
                        "email": email,
                        "member_id": str(old_ledger.get("member_id") or ""),
                        "reason": "policy_based_member",
                    }
                )
            continue
        managed = bool(
            existing is not None
            and old_ledger is not None
            and str(old_ledger.get("status") or "") != "removed"
            and str(old_ledger.get("account_id") or "") == account_id
            and str(old_ledger.get("member_id") or "") == existing["id"]
        )
        if (
            existing is not None
            and old_ledger is not None
            and str(old_ledger.get("status") or "") != "removed"
            and not managed
        ):
            stale_ledger.append(
                {
                    "email": email,
                    "member_id": str(old_ledger.get("member_id") or ""),
                    "reason": "account_or_member_mismatch",
                }
            )
        if existing is None:
            actions.append(
                {
                    "action": "invite",
                    "email": email,
                    "display_name": desired["display_name"],
                    "halo_agent_id": desired["halo_agent_id"],
                    "role_names": desired["role_names"],
                    "role_ids": desired["role_ids"],
                }
            )
            continue
        roles_match = set(existing["role_ids"]) == set(desired["role_ids"])
        if managed:
            managed_existing.append(
                {
                    "email": email,
                    "member": existing,
                    "desired": desired,
                    "ledger": old_ledger,
                }
            )
            if not roles_match:
                actions.append(
                    {
                        "action": "update_roles",
                        "email": email,
                        "member_id": existing["id"],
                        "display_name": desired["display_name"],
                        "halo_agent_id": desired["halo_agent_id"],
                        "from_role_names": existing["role_names"],
                        "role_names": desired["role_names"],
                        "role_ids": desired["role_ids"],
                    }
                )
        elif adopt_existing:
            actions.append(
                {
                    "action": "adopt_member",
                    "email": email,
                    "member_id": existing["id"],
                    "current_status": existing["status"],
                    "display_name": desired["display_name"],
                    "halo_agent_id": desired["halo_agent_id"],
                    "from_role_names": existing["role_names"],
                    "role_names": desired["role_names"],
                    "role_ids": desired["role_ids"],
                    "update_roles": not roles_match,
                }
            )
        else:
            unmanaged.append(
                {
                    "email": email,
                    "status": existing["status"],
                    "role_names": existing["role_names"],
                    "reason": "existing_member",
                    "desired_role_names": desired["role_names"],
                    "desired_update": not roles_match,
                }
            )

    for email in sorted(ledger_by_email):
        old_ledger = ledger_by_email[email]
        if (
            str(old_ledger.get("status") or "") == "removed"
            or email in desired_by_email
        ):
            continue
        if str(old_ledger.get("account_id") or "") != account_id:
            stale_ledger.append(
                {
                    "email": email,
                    "member_id": str(old_ledger.get("member_id") or ""),
                    "reason": "account_mismatch",
                }
            )
            continue
        existing = members_by_email.get(email)
        if existing is not None and existing["has_policies"]:
            stale_ledger.append(
                {
                    "email": email,
                    "member_id": str(old_ledger.get("member_id") or ""),
                    "reason": "policy_based_member",
                }
            )
            continue
        if existing is None:
            actions.append(
                {
                    "action": "mark_removed",
                    "email": email,
                    "member_id": str(old_ledger.get("member_id") or ""),
                    "reason": "not_desired",
                }
            )
        elif str(old_ledger.get("member_id") or "") != existing["id"]:
            stale_ledger.append(
                {
                    "email": email,
                    "member_id": str(old_ledger.get("member_id") or ""),
                    "member_id_now": existing["id"],
                    "reason": "member_id_mismatch",
                }
            )
        else:
            actions.append(
                {
                    "action": "remove",
                    "email": email,
                    "member_id": existing["id"],
                    "from_role_names": existing["role_names"],
                    "reason": "not_desired",
                }
            )

    def _block(action: dict[str, Any], reason: str) -> None:
        reasons = list(action.get("blocked_reasons") or [])
        if reason not in reasons:
            reasons.append(reason)
        action["blocked_reasons"] = reasons
        action["blocked"] = " ".join(reasons)

    def _changes_super_admin(action: dict[str, Any]) -> bool:
        kind = action["action"]
        if kind == "remove":
            existing = members_by_email.get(action["email"])
            return bool(existing and _member_is_super_admin(existing["role_names"]))
        if kind == "update_roles":
            return _member_is_super_admin(
                action["from_role_names"]
            ) and not _member_is_super_admin(action["role_names"])
        if kind == "adopt_member":
            return bool(
                action.get("update_roles")
                and _member_is_super_admin(action["from_role_names"])
                and not _member_is_super_admin(action["role_names"])
            )
        return False

    def _grants_super_admin(action: dict[str, Any]) -> bool:
        kind = action["action"]
        if kind == "invite":
            return _member_is_super_admin(action["role_names"])
        if kind == "update_roles":
            return _member_is_super_admin(
                action["role_names"]
            ) and not _member_is_super_admin(action["from_role_names"])
        if kind == "adopt_member":
            return bool(
                action.get("update_roles")
                and _member_is_super_admin(action["role_names"])
                and not _member_is_super_admin(action["from_role_names"])
            )
        return False

    policy_based_present = any(
        member["status"] == "accepted" and member["has_policies"]
        for member in members_by_email.values()
    )
    for action in actions:
        if _changes_super_admin(action) and not allow_super_admin_changes:
            _block(
                action,
                "Changing or removing a Super Administrator requires "
                "allow_super_admin_changes=true.",
            )
        if _grants_super_admin(action) and not allow_super_admin_changes:
            _block(
                action,
                "Granting Super Administrator requires allow_super_admin_changes=true.",
            )
        if policy_based_present and (
            action["action"] in {"remove", "update_roles"}
            or (
                action["action"] == "adopt_member"
                and action.get("update_roles") is True
            )
        ):
            _block(
                action,
                "Cannot determine Super Administrator coverage while "
                "policy-based members exist.",
            )

    initial_super = {
        email
        for email, member in members_by_email.items()
        if member["status"] == "accepted"
        and _member_is_super_admin(member["role_names"])
    }
    if initial_super:
        final_roles = {
            email: set(member["role_names"])
            for email, member in members_by_email.items()
        }
        final_status = {
            email: member["status"] for email, member in members_by_email.items()
        }
        touched_super: list[dict[str, Any]] = []
        for action in actions:
            email = action["email"]
            kind = action["action"]
            changes_roles = kind == "update_roles" or (
                kind == "adopt_member" and action.get("update_roles") is True
            )
            if changes_roles:
                final_roles[email] = set(action["role_names"])
                if email in initial_super:
                    touched_super.append(action)
            elif kind == "remove":
                final_roles.pop(email, None)
                final_status.pop(email, None)
                if email in initial_super:
                    touched_super.append(action)
        remaining = [
            email
            for email in initial_super
            if email in final_roles
            and final_status.get(email) == "accepted"
            and _member_is_super_admin(sorted(final_roles[email]))
        ]
        if not remaining:
            for action in touched_super:
                _block(
                    action,
                    "Refusing to remove or downgrade the last accepted "
                    "Super Administrator.",
                )

    blocked = [action for action in actions if action.get("blocked")]
    counts = Counter(action["action"] for action in actions)
    summary = {
        key: counts.get(key, 0)
        for key in (
            "invite",
            "update_roles",
            "adopt_member",
            "remove",
            "mark_removed",
        )
    }
    summary["unmanaged"] = len(unmanaged)
    summary["blocked"] = len(blocked)
    return {
        "desired": list(desired_by_email.values()),
        "actions": actions,
        "unmanaged_members": unmanaged,
        "managed_existing": managed_existing,
        "stale_ledger": stale_ledger,
        "blocked": blocked,
        "summary": summary,
    }


def _roster_blockers(
    roster: dict[str, Any], presets: team_role_presets.PresetMap
) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    skipped = roster.get("skipped") or []
    if skipped:
        blockers.append(
            {
                "code": "incomplete_halo_roster",
                "count": len(skipped),
                "agent_ids": [
                    item.get("halo_agent_id")
                    for item in skipped
                    if isinstance(item, dict)
                ],
            }
        )
    technicians = roster.get("technicians")
    if not isinstance(technicians, list) or not technicians:
        blockers.append({"code": "no_active_halo_technicians"})
    halo_teams = roster.get("teams")
    if isinstance(halo_teams, list):
        blockers.extend(
            team_role_presets.team_configuration_blockers(halo_teams, presets)
        )
    return blockers


def _grant_role_mode(grant: dict[str, Any]) -> str:
    raw_mode = grant.get("role_mode")
    if raw_mode is None or raw_mode == "":
        return "explicit"
    if isinstance(raw_mode, str) and raw_mode in {"teams", "explicit"}:
        return raw_mode
    raise ValueError("A Cloudflare team grant has an invalid role_mode.")


def _desired_customer_grant(
    grant: dict[str, Any],
    tech: dict[str, Any],
    presets: team_role_presets.PresetMap,
) -> tuple[dict[str, Any] | None, str | None]:
    role_mode = _grant_role_mode(grant)
    source_teams: list[dict[str, Any]] = []
    if role_mode == "teams":
        if not presets:
            raise ValueError(
                "cloudflare_team_role_presets_json has no Halo team presets; "
                "configure the team role mapping before using role_mode=teams."
            )
        technician_teams = tech.get("teams")
        if not isinstance(technician_teams, list):
            raise ValueError(
                "An active HaloPSA technician is missing team memberships."
            )
        role_names, source_teams = team_role_presets.roles_for_teams(
            technician_teams, presets
        )
        if not role_names:
            return None, "no_team_roles"
    else:
        role_names = parse_role_names_csv(grant.get("role_names"))
    return {
        "email": tech["email"],
        "display_name": tech["display_name"],
        "halo_agent_id": tech["halo_agent_id"],
        "role_names": role_names,
        "role_mode": role_mode,
        "source_teams": source_teams,
        "effective_role_names": role_names,
    }, None


async def _desired_members(
    org: dict[str, Any],
    roster: dict[str, Any],
    presets: team_role_presets.PresetMap,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    technicians = roster.get("technicians")
    if not isinstance(technicians, list):
        technicians = []
    if org["is_provider"]:
        roles = await _provider_roles()
        return (
            [
                {
                    "email": tech["email"],
                    "display_name": tech["display_name"],
                    "halo_agent_id": tech["halo_agent_id"],
                    "role_names": roles,
                }
                for tech in technicians
            ],
            [],
        )
    active = {normalize_email(tech.get("email")): tech for tech in technicians}
    desired_by_email: dict[str, dict[str, Any]] = {}
    ignored: list[dict[str, Any]] = []
    for grant in await _query_rows(GRANTS_TABLE, org["id"]):
        if grant.get("enabled") is not True:
            continue
        email = normalize_email(grant.get("email"))
        if email is None:
            raise ValueError("A Cloudflare team grant has an invalid email address.")
        if email not in active:
            ignored.append(
                {
                    "email": email,
                    "reason": "not_active_halo_technician",
                }
            )
            continue
        if email in desired_by_email:
            raise ValueError("Duplicate enabled Cloudflare team grants were found.")
        desired, ignored_reason = _desired_customer_grant(grant, active[email], presets)
        if ignored_reason is not None:
            ignored.append({"email": email, "reason": ignored_reason})
            continue
        assert desired is not None
        desired_by_email[email] = desired
    return (
        sorted(desired_by_email.values(), key=lambda item: item["email"]),
        ignored,
    )


def _ledger_data(
    *,
    org_id: str,
    account_id: str,
    email: str,
    member_id: str,
    halo_agent_id: Any,
    display_name: str,
    role_names: list[str],
    status: str,
    first_managed_at: str,
    now: str,
    action: str,
    run_id: str,
    removed_at: str | None = None,
) -> dict[str, Any]:
    return {
        "organization_id": org_id,
        "account_id": account_id,
        "email": email,
        "member_id": member_id,
        "halo_agent_id": halo_agent_id,
        "display_name": display_name,
        "role_names": sorted(role_names),
        "status": status,
        "first_managed_at": first_managed_at,
        "updated_at": now,
        "removed_at": removed_at,
        "last_action": action,
        "last_run_id": run_id,
    }


def _base_result(
    org: dict[str, Any],
    client: cloudflare_members.CloudflareMembersClient,
    roster: dict[str, Any],
    roster_blockers: list[dict[str, Any]],
    ignored: list[dict[str, Any]],
    members: list[dict[str, Any]],
    plan: dict[str, Any],
) -> dict[str, Any]:
    technicians = roster.get("technicians") if isinstance(roster, dict) else []
    return {
        "organization": org,
        "account": {"id": client.account_id, "name": client.account_name},
        "roster": {
            "total_agents": roster.get("total_agents"),
            "active_technicians": len(
                technicians if isinstance(technicians, list) else []
            ),
            "skipped": roster.get("skipped") or [],
        },
        "roster_blockers": roster_blockers,
        "desired_count": len(plan["desired"]),
        "desired_members": plan["desired"],
        "ignored_grants": ignored,
        "current_members": [
            {
                "email": member["email"],
                "status": member["status"],
                "role_names": member["role_names"],
                "has_policies": member.get("has_policies") is True,
            }
            for member in sorted(members, key=lambda item: item["email"])
        ],
        "summary": plan["summary"],
        "actions": plan["actions"],
        "unmanaged_members": plan["unmanaged_members"],
        "stale_ledger": plan["stale_ledger"],
        "blocked": plan["blocked"],
    }


async def audit_team_access(
    organization_id: str,
    *,
    adopt_existing: bool = False,
    allow_super_admin_changes: bool = False,
) -> dict[str, Any]:
    """Read-only comparison of desired and current Cloudflare access."""
    if type(adopt_existing) is not bool or type(allow_super_admin_changes) is not bool:
        raise ValueError(
            "adopt_existing and allow_super_admin_changes must be booleans."
        )
    org = await _get_organization(organization_id)
    presets = await _team_role_presets()
    roster = await halo_technicians.load_active_technicians()
    roster_blockers = _roster_blockers(roster, presets)
    desired, ignored = await _desired_members(org, roster, presets)
    async with await cloudflare_members.connect(org["id"]) as client:
        roles = await client.list_roles()
        members = await client.list_members()
        ledger = await _query_rows(MEMBERSHIPS_TABLE, org["id"])
        plan = plan_members(
            account_id=client.account_id,
            desired_technicians=desired,
            roles=roles,
            members=members,
            ledger=ledger,
            adopt_existing=adopt_existing,
            allow_super_admin_changes=allow_super_admin_changes,
        )
        result = _base_result(
            org, client, roster, roster_blockers, ignored, members, plan
        )
        result["mode"] = "preview"
        result["read_only"] = True
        return result


async def _save_membership(doc_id: str, data: dict[str, Any]) -> None:
    saved = await tables.bulk_upsert(
        MEMBERSHIPS_TABLE,
        [{"id": doc_id, "data": data}],
        scope=_provider_scope(),
        conflict_retries=0,
    )
    if getattr(saved, "count", 1) != 1:
        raise RuntimeError(
            "Cloudflare change was sent but the Bifrost membership ledger write "
            "was incomplete; reconcile before retrying."
        )


async def sync_team_access(  # noqa: C901  deliberate preview/apply reconciler
    organization_id: str,
    *,
    apply: bool,
    adopt_existing: bool = False,
    allow_super_admin_changes: bool = False,
    run_id: str = "",
) -> dict[str, Any]:
    """Preview or apply one mapped Cloudflare account's membership reconciliation."""
    if (
        type(apply) is not bool
        or type(adopt_existing) is not bool
        or type(allow_super_admin_changes) is not bool
    ):
        raise ValueError(
            "apply, adopt_existing and allow_super_admin_changes must be booleans."
        )
    sync_started = time.monotonic()
    org = await _get_organization(organization_id)
    presets = await _team_role_presets()
    roster = await halo_technicians.load_active_technicians()
    roster_blockers = _roster_blockers(roster, presets)
    desired, ignored = await _desired_members(org, roster, presets)
    now = utc_now_iso()
    async with await cloudflare_members.connect(org["id"]) as client:
        roles = await client.list_roles()
        members = await client.list_members()
        ledger = await _query_rows(MEMBERSHIPS_TABLE, org["id"])
        plan = plan_members(
            account_id=client.account_id,
            desired_technicians=desired,
            roles=roles,
            members=members,
            ledger=ledger,
            adopt_existing=adopt_existing,
            allow_super_admin_changes=allow_super_admin_changes,
        )
        result = _base_result(
            org, client, roster, roster_blockers, ignored, members, plan
        )
        result["mode"] = "apply" if apply else "preview"
        result["read_only"] = not apply
        if not apply:
            return result
        if roster_blockers:
            raise ValueError(
                "Refusing to apply Cloudflare team changes while the HaloPSA "
                "technician roster is incomplete."
            )
        if plan["blocked"]:
            reasons = sorted(
                {
                    str(action.get("blocked") or "blocked action")
                    for action in plan["blocked"]
                }
            )
            raise ValueError(
                "Refusing to apply Cloudflare team changes: " + "; ".join(reasons)
            )

        ledger_by_email = {
            email: row
            for row in ledger
            if (email := normalize_email(row.get("email"))) is not None
        }
        failures: list[dict[str, Any]] = []
        action_by_email = {action["email"]: action for action in plan["actions"]}
        ledger_writes = 0
        ledger_failure: dict[str, Any] | None = None

        for action in plan["actions"]:
            email = action["email"]
            kind = action["action"]
            if time.monotonic() - sync_started > WRITE_BUDGET_SECONDS:
                action["outcome"] = "skipped"
                action["reason"] = "write_time_budget_exceeded"
                continue
            ledger_doc: tuple[str, dict[str, Any]] | None = None
            try:
                if kind == "invite":
                    member = await client.add_member(email, action["role_ids"])
                    ledger_doc = (
                        _row_id(org["id"], email),
                        _ledger_data(
                            org_id=org["id"],
                            account_id=client.account_id,
                            email=email,
                            member_id=member["id"],
                            halo_agent_id=action.get("halo_agent_id"),
                            display_name=action.get("display_name") or email,
                            role_names=action["role_names"],
                            status=member["status"],
                            first_managed_at=now,
                            now=now,
                            action=kind,
                            run_id=run_id,
                        ),
                    )
                elif kind == "update_roles":
                    member = await client.update_member_roles(
                        action["member_id"], action["role_ids"]
                    )
                    old_row = ledger_by_email.get(email) or {}
                    ledger_doc = (
                        _row_id(org["id"], email),
                        _ledger_data(
                            org_id=org["id"],
                            account_id=client.account_id,
                            email=email,
                            member_id=action["member_id"],
                            halo_agent_id=action.get("halo_agent_id"),
                            display_name=action.get("display_name") or email,
                            role_names=action["role_names"],
                            status=member["status"],
                            first_managed_at=str(
                                old_row.get("first_managed_at") or now
                            ),
                            now=now,
                            action=kind,
                            run_id=run_id,
                        ),
                    )
                elif kind == "adopt_member":
                    if action.get("update_roles"):
                        member = await client.update_member_roles(
                            action["member_id"], action["role_ids"]
                        )
                        status = member["status"]
                    else:
                        status = str(action.get("current_status") or "unknown")
                    old_row = ledger_by_email.get(email) or {}
                    ledger_doc = (
                        _row_id(org["id"], email),
                        _ledger_data(
                            org_id=org["id"],
                            account_id=client.account_id,
                            email=email,
                            member_id=action["member_id"],
                            halo_agent_id=action.get("halo_agent_id"),
                            display_name=action.get("display_name") or email,
                            role_names=action["role_names"],
                            status=status,
                            first_managed_at=str(
                                old_row.get("first_managed_at") or now
                            ),
                            now=now,
                            action=kind,
                            run_id=run_id,
                        ),
                    )
                elif kind == "remove":
                    await client.remove_member(action["member_id"])
                    old_row = ledger_by_email.get(email) or {}
                    ledger_doc = (
                        _row_id(org["id"], email),
                        _ledger_data(
                            org_id=org["id"],
                            account_id=client.account_id,
                            email=email,
                            member_id=action["member_id"],
                            halo_agent_id=old_row.get("halo_agent_id"),
                            display_name=str(old_row.get("display_name") or email),
                            role_names=old_row.get("role_names") or [],
                            status="removed",
                            first_managed_at=str(
                                old_row.get("first_managed_at") or now
                            ),
                            now=now,
                            action=kind,
                            run_id=run_id,
                            removed_at=now,
                        ),
                    )
                elif kind == "mark_removed":
                    old_row = ledger_by_email.get(email) or {}
                    ledger_doc = (
                        _row_id(org["id"], email),
                        _ledger_data(
                            org_id=org["id"],
                            account_id=client.account_id,
                            email=email,
                            member_id=str(old_row.get("member_id") or ""),
                            halo_agent_id=old_row.get("halo_agent_id"),
                            display_name=str(old_row.get("display_name") or email),
                            role_names=old_row.get("role_names") or [],
                            status="removed",
                            first_managed_at=str(
                                old_row.get("first_managed_at") or now
                            ),
                            now=now,
                            action=kind,
                            run_id=run_id,
                            removed_at=now,
                        ),
                    )
                else:
                    raise ValueError(f"Unsupported Cloudflare team action: {kind}.")
            except (
                CloudflareMemberError,
                HaloTechnicianError,
                ValueError,
                RuntimeError,
            ) as exc:
                action["outcome"] = "failed"
                action["reason"] = str(exc)[:200]
                failures.append(
                    {
                        "action": kind,
                        "email": email,
                        "reason": str(exc)[:200],
                    }
                )
                continue
            action["outcome"] = "applied"
            if ledger_doc is not None:
                try:
                    await _save_membership(*ledger_doc)
                except Exception as exc:  # noqa: BLE001 - report ledger failure as data after the vendor write
                    action["outcome"] = "applied_ledger_failed"
                    action["ledger_error"] = type(exc).__name__
                    failures.append(
                        {
                            "action": kind,
                            "email": email,
                            "reason": f"ledger_save_failed:{type(exc).__name__}",
                        }
                    )
                    ledger_failure = {
                        "action": kind,
                        "email": email,
                        "reason": type(exc).__name__,
                    }
                    break
                ledger_writes += 1

        if ledger_failure is not None:
            for action in plan["actions"]:
                if "outcome" not in action:
                    action["outcome"] = "skipped"
                    action["reason"] = "ledger_save_failed"

        noop_documents: list[dict[str, Any]] = []
        if ledger_failure is None:
            for entry in plan["managed_existing"]:
                email = entry["email"]
                if email in action_by_email:
                    continue
                member = entry["member"]
                desired_member = entry["desired"]
                old_row = entry["ledger"]
                noop_documents.append(
                    {
                        "id": _row_id(org["id"], email),
                        "data": _ledger_data(
                            org_id=org["id"],
                            account_id=client.account_id,
                            email=email,
                            member_id=member["id"],
                            halo_agent_id=desired_member.get("halo_agent_id"),
                            display_name=desired_member.get("display_name") or email,
                            role_names=desired_member["role_names"],
                            status=member["status"],
                            first_managed_at=str(
                                old_row.get("first_managed_at") or now
                            ),
                            now=now,
                            action="unchanged",
                            run_id=run_id,
                        ),
                    }
                )
        if noop_documents:
            try:
                saved = await tables.bulk_upsert(
                    MEMBERSHIPS_TABLE,
                    noop_documents,
                    scope=_provider_scope(),
                    conflict_retries=0,
                )
            except Exception as exc:  # noqa: BLE001 - report ledger refresh failure as data
                ledger_failure = {
                    "action": "ledger_refresh",
                    "email": "",
                    "reason": type(exc).__name__,
                }
            else:
                if getattr(saved, "count", len(noop_documents)) != len(noop_documents):
                    ledger_failure = {
                        "action": "ledger_refresh",
                        "email": "",
                        "reason": "incomplete",
                    }
                else:
                    ledger_writes += len(noop_documents)
        result["failed"] = failures
        result["ledger_failure"] = ledger_failure
        result["ledger_updated"] = ledger_writes
        counts = Counter(action.get("outcome") for action in plan["actions"])
        result["outcomes"] = {
            "applied": counts.get("applied", 0),
            "applied_ledger_failed": counts.get("applied_ledger_failed", 0),
            "failed": counts.get("failed", 0),
            "skipped": counts.get("skipped", 0),
        }
        return result


def _selected_grant_mode(
    role_mode: str, role_names_csv: str, existing: dict[str, Any] | None
) -> str:
    requested_mode = role_mode.strip().lower()
    if requested_mode and requested_mode not in {"teams", "explicit"}:
        raise ValueError("role_mode must be 'teams' or 'explicit'.")
    existing_mode = ""
    if existing is not None and isinstance(existing.get("role_mode"), str):
        existing_mode = existing["role_mode"].strip().lower()
    if requested_mode:
        selected_mode = requested_mode
    elif role_names_csv.strip():
        selected_mode = "explicit"
    elif existing_mode in {"teams", "explicit"}:
        selected_mode = existing_mode
    elif existing is not None and existing.get("role_names"):
        selected_mode = "explicit"
    else:
        selected_mode = "teams"
    if selected_mode == "teams" and role_names_csv.strip():
        raise ValueError("role_names_csv cannot be used with role_mode='teams'.")
    return selected_mode


def _require_team_role_presets(
    presets: team_role_presets.PresetMap, roster: dict[str, Any]
) -> None:
    if not presets:
        raise ValueError(
            "cloudflare_team_role_presets_json has no Halo team presets; "
            "configure the team role mapping before using role_mode=teams."
        )
    if team_role_presets.team_configuration_blockers(roster.get("teams"), presets):
        raise ValueError("Halo team configuration drift blocks team role resolution.")


def _enabled_grant_roles(
    selected_mode: str,
    role_names_csv: str,
    tech: dict[str, Any],
    allow_out_of_preset_roles: bool,
    presets: team_role_presets.PresetMap,
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    if selected_mode == "teams":
        if not presets:
            raise ValueError(
                "cloudflare_team_role_presets_json has no Halo team presets; "
                "configure the team role mapping before using role_mode=teams."
            )
        technician_teams = tech.get("teams")
        if not isinstance(technician_teams, list):
            raise ValueError(
                "The active HaloPSA technician has no team membership data."
            )
        effective_role_names, source_teams = team_role_presets.roles_for_teams(
            technician_teams, presets
        )
        return [], effective_role_names, source_teams
    role_names = parse_role_names_csv(role_names_csv)
    if not allow_out_of_preset_roles and any(
        not team_role_presets.is_preset_role(role, presets) for role in role_names
    ):
        raise ValueError(
            "Explicit Cloudflare roles outside the Halo team presets "
            "require allow_out_of_preset_roles=true."
        )
    return role_names, role_names, []


def _disabled_grant_roles(
    selected_mode: str,
    role_names_csv: str,
    existing: dict[str, Any] | None,
) -> tuple[list[str], list[str]]:
    if selected_mode == "teams":
        return [], []
    if role_names_csv.strip():
        role_names = parse_role_names_csv(role_names_csv)
        return role_names, role_names
    if existing is not None and isinstance(existing.get("role_names"), list):
        existing_roles = existing.get("role_names")
        role_names = parse_role_names_csv(existing_roles) if existing_roles else []
        return role_names, role_names
    return [], []


async def set_team_grant(
    organization_id: str,
    email: str,
    *,
    role_names_csv: str,
    enabled: bool,
    apply: bool,
    updated_by: str = "",
    role_mode: str = "",
    allow_out_of_preset_roles: bool = False,
) -> dict[str, Any]:
    """Preview or save one customer-account grant row."""
    if (
        type(enabled) is not bool
        or type(apply) is not bool
        or type(allow_out_of_preset_roles) is not bool
    ):
        raise ValueError(
            "enabled, apply and allow_out_of_preset_roles must be booleans."
        )
    if not isinstance(role_names_csv, str):
        raise ValueError("role_names_csv must be bounded text.")
    if not isinstance(role_mode, str):
        raise ValueError("role_mode must be bounded text.")
    org = await _get_organization(organization_id)
    if org["is_provider"]:
        raise ValueError(
            "Provider account membership is derived from active HaloPSA technicians; "
            "grant rows apply only to customer accounts."
        )
    normalized_email = normalize_email(email)
    if normalized_email is None:
        raise ValueError("Enter a valid technician email address.")
    presets = await _team_role_presets()
    doc_id = _row_id(org["id"], normalized_email)
    existing_doc = await tables.get(GRANTS_TABLE, doc_id, scope=_provider_scope())
    existing = _document_data(existing_doc) if existing_doc else None
    selected_mode = _selected_grant_mode(role_mode, role_names_csv, existing)
    source_teams: list[dict[str, Any]] = []
    effective_role_names: list[str] = []
    if enabled:
        roster = await halo_technicians.load_active_technicians()
        active = {
            email_value: tech
            for tech in roster.get("technicians") or []
            if isinstance(tech, dict)
            and (email_value := normalize_email(tech.get("email"))) is not None
        }
        tech = active.get(normalized_email)
        if tech is None:
            raise ValueError(
                "The grant email is not an active HaloPSA technician email."
            )
        if selected_mode == "teams":
            _require_team_role_presets(presets, roster)
        role_names, effective_role_names, source_teams = _enabled_grant_roles(
            selected_mode,
            role_names_csv,
            tech,
            allow_out_of_preset_roles,
            presets,
        )
    else:
        role_names, effective_role_names = _disabled_grant_roles(
            selected_mode, role_names_csv, existing
        )
    data = {
        "organization_id": org["id"],
        "email": normalized_email,
        "role_names": [] if selected_mode == "teams" else sorted(role_names),
        "role_mode": selected_mode,
        "enabled": enabled,
        "updated_at": utc_now_iso(),
        "updated_by": str(updated_by or "")[:120],
    }
    if apply:
        await tables.upsert(GRANTS_TABLE, id=doc_id, data=data, scope=_provider_scope())
    return {
        "mode": "apply" if apply else "preview",
        "read_only": not apply,
        "grant": data,
        "previous": existing,
        "effective_role_names": effective_role_names,
        "source_teams": source_teams,
    }
