"""Cloudflare account-member HTTP client for preview/apply reconciliation."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

import httpx
from bifrost import integrations
from modules.team_common import normalize_email

INTEGRATION_NAME = "CloudFlare Team Access"
API_BASE_URL = "https://api.cloudflare.com/client/v4"
REQUEST_TIMEOUT_SECONDS = 20.0
PAGE_SIZE = 50
MAX_PAGES = 20
MAX_ROLES = 250
ACCOUNT_ID_RE = re.compile(r"[0-9a-fA-F]{32}")


class CloudflareMemberError(RuntimeError):
    """Sanitized Cloudflare account-member API failure."""


def _required_text(value: object, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise CloudflareMemberError(
            f"CloudFlare Team Access integration is missing {label}."
        )
    return text


def _errors(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    return [
        str(item.get("code"))
        for item in payload.get("errors") or []
        if isinstance(item, dict) and item.get("code") is not None
    ]


def _member_summary(item: Any) -> dict[str, Any]:  # noqa: C901  maps Cloudflare's optional member fields
    if not isinstance(item, dict):
        raise CloudflareMemberError("Cloudflare returned an invalid member record.")
    member_id = _required_text(item.get("id"), "member id")
    email = normalize_email(item.get("email"))
    if email is None:
        raise CloudflareMemberError("Cloudflare returned an invalid member email.")
    status = item.get("status")
    if not isinstance(status, str) or not status:
        status = "unknown"
    roles = item.get("roles")
    role_ids: list[str] = []
    role_names: list[str] = []
    if isinstance(roles, list):
        for role in roles:
            if not isinstance(role, dict):
                raise CloudflareMemberError("Cloudflare returned an invalid role.")
            role_id = role.get("id")
            if isinstance(role_id, str) and role_id:
                role_ids.append(role_id)
            name = role.get("name")
            if isinstance(name, str) and name:
                role_names.append(name)
    user = item.get("user")
    user_id = ""
    if isinstance(user, dict):
        raw_user_id = user.get("id")
        if isinstance(raw_user_id, str):
            user_id = raw_user_id
    policies = item.get("policies")
    policy_groups: list[str] = []
    if isinstance(policies, list):
        for policy in policies:
            if not isinstance(policy, dict):
                continue
            for group in policy.get("permission_groups") or []:
                if not isinstance(group, dict):
                    continue
                meta = group.get("meta")
                label = (
                    str(meta.get("label") or "").strip()
                    if isinstance(meta, dict)
                    else ""
                )
                name = str(group.get("name") or "").strip()
                if label or name:
                    policy_groups.append(label or name)
    has_policies = bool(policy_groups) and not (role_ids or role_names)
    return {
        "id": member_id,
        "email": email,
        "status": status,
        "role_ids": sorted(set(role_ids)),
        "role_names": sorted(set(role_names)),
        "has_policies": has_policies,
        "policy_groups": sorted(set(policy_groups)),
        "user_id": user_id,
    }


class CloudflareMembersClient:
    """Small bounded client for one Cloudflare account's members and roles."""

    def __init__(
        self,
        token: str,
        account_id: str,
        *,
        account_name: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = _required_text(token, "api_token")
        self.account_id = _required_text(account_id, "account mapping")
        if not ACCOUNT_ID_RE.fullmatch(self.account_id):
            raise CloudflareMemberError(
                "Cloudflare account mapping must be a 32-character hexadecimal account ID."
            )
        self.account_name = account_name
        self._client = client or httpx.AsyncClient(
            base_url=API_BASE_URL,
            headers={"Authorization": f"Bearer {self._token}"},
            timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=5.0),
            follow_redirects=False,
        )
        self._owns_client = client is None

    async def __aenter__(self) -> CloudflareMembersClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            response = await self._client.request(
                method, path, params=params, json=json
            )
        except httpx.HTTPError as exc:
            raise CloudflareMemberError(
                f"Cloudflare member API request failed: {type(exc).__name__}."
            ) from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise CloudflareMemberError(
                f"Cloudflare member API returned HTTP {response.status_code} "
                "with invalid JSON."
            ) from exc
        errors = _errors(payload)
        if (
            not response.is_success
            or not isinstance(payload, dict)
            or payload.get("success") is not True
        ):
            detail = (
                f"Cloudflare error code {errors[0]}"
                if errors
                else "Cloudflare request failed"
            )
            raise CloudflareMemberError(
                f"Cloudflare member API returned HTTP {response.status_code}: {detail}"
            )
        return payload

    async def list_roles(self) -> list[dict[str, str]]:
        roles: list[dict[str, str]] = []
        for page in range(1, MAX_PAGES + 1):
            payload = await self._request(
                "GET",
                f"/accounts/{self.account_id}/roles",
                params={"page": page, "per_page": PAGE_SIZE},
            )
            rows = payload.get("result")
            if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
                raise CloudflareMemberError(
                    "Cloudflare returned an invalid roles page."
                )
            for row in rows:
                if not isinstance(row, dict):
                    raise CloudflareMemberError(
                        "Cloudflare returned an invalid role record."
                    )
                role_id = _required_text(row.get("id"), "role id")
                name = _required_text(row.get("name"), "role name")
                roles.append({"id": role_id, "name": name})
                if len(roles) > MAX_ROLES:
                    raise CloudflareMemberError(
                        "Cloudflare account role list exceeds the bound."
                    )
            info = payload.get("result_info")
            total_pages = info.get("total_pages") if isinstance(info, dict) else None
            if (
                not rows
                or len(rows) < PAGE_SIZE
                or (isinstance(total_pages, int) and page >= total_pages)
            ):
                return roles
        raise CloudflareMemberError("Cloudflare role list exceeds the page bound.")

    async def list_members(self) -> list[dict[str, Any]]:
        members: list[dict[str, Any]] = []
        seen_emails: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            payload = await self._request(
                "GET",
                f"/accounts/{self.account_id}/members",
                params={"page": page, "per_page": PAGE_SIZE},
            )
            rows = payload.get("result")
            if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
                raise CloudflareMemberError(
                    "Cloudflare returned an invalid members page."
                )
            for row in rows:
                member = _member_summary(row)
                if member["email"] in seen_emails:
                    raise CloudflareMemberError(
                        "Cloudflare returned a duplicate member email."
                    )
                seen_emails.add(member["email"])
                members.append(member)
                if len(members) > MAX_PAGES * PAGE_SIZE:
                    raise CloudflareMemberError(
                        "Cloudflare account member list exceeds the bound."
                    )
            info = payload.get("result_info")
            total_pages = info.get("total_pages") if isinstance(info, dict) else None
            if (
                not rows
                or len(rows) < PAGE_SIZE
                or (isinstance(total_pages, int) and page >= total_pages)
            ):
                return members
        raise CloudflareMemberError("Cloudflare member list exceeds the page bound.")

    async def add_member(self, email: str, role_ids: list[str]) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            f"/accounts/{self.account_id}/members",
            json={"email": email, "roles": sorted(set(role_ids))},
        )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise CloudflareMemberError(
                "Cloudflare did not return the invited member; reconcile before retrying."
            )
        return _member_summary(result)

    async def update_member_roles(
        self, member_id: str, role_ids: list[str]
    ) -> dict[str, Any]:
        payload = await self._request(
            "PUT",
            f"/accounts/{self.account_id}/members/{_required_text(member_id, 'member id')}",
            json={"roles": [{"id": role_id} for role_id in sorted(set(role_ids))]},
        )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise CloudflareMemberError(
                "Cloudflare did not return the updated member; reconcile before retrying."
            )
        return _member_summary(result)

    async def remove_member(self, member_id: str) -> None:
        await self._request(
            "DELETE",
            f"/accounts/{self.account_id}/members/{_required_text(member_id, 'member id')}",
        )


async def connect(organization_id: str) -> CloudflareMembersClient:
    """Resolve one organization's own mapped Cloudflare member-admin credential."""
    try:
        UUID(str(organization_id))
    except ValueError:
        raise CloudflareMemberError(
            "CloudFlare Team Access requires a valid organization UUID."
        ) from None
    mapping = await integrations.get_mapping(INTEGRATION_NAME, scope=organization_id)
    if mapping is None:
        raise CloudflareMemberError(
            "CloudFlare Team Access integration is not mapped for this organization."
        )
    mapping_org = str(getattr(mapping, "organization_id", "") or "").strip()
    if mapping_org != organization_id:
        raise CloudflareMemberError(
            "CloudFlare Team Access mapping does not belong to the requested organization."
        )
    config = dict(getattr(mapping, "config", None) or {})
    token = _required_text(config.get("api_token"), "api_token secret")
    account_id = _required_text(getattr(mapping, "entity_id", None), "account mapping")
    account_name = str(getattr(mapping, "entity_name", "") or "").strip()
    return CloudflareMembersClient(token, account_id, account_name=account_name)
