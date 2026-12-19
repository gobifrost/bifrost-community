"""Read active technicians from the HaloPSA agent directory."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlsplit

import httpx
from bifrost import integrations
from modules.team_common import normalize_email

INTEGRATION_NAME = "HaloPSA"
PAGE_SIZE = 100
MAX_PAGES = 10
MAX_AGENTS = MAX_PAGES * PAGE_SIZE
MAX_TEAMS = 500
DETAIL_CONCURRENCY = 8
MAX_CALLS = MAX_PAGES + MAX_AGENTS + 1
REQUEST_TIMEOUT_SECONDS = 20.0


class HaloTechnicianError(RuntimeError):
    """Safe HaloPSA roster read failure."""


def _validate_base_url(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HaloTechnicianError("HaloPSA integration is missing base_url.")
    base = value.strip().rstrip("/")
    parsed = urlsplit(base)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise HaloTechnicianError(
            "HaloPSA integration must use a credential-free HTTPS API URL."
        )
    return base


class HaloTechnicianReader:
    """Bounded reader for HaloPSA's /Agent directory."""

    def __init__(self, client: httpx.AsyncClient, base_url: str, token: str) -> None:
        self._client = client
        self._base_url = _validate_base_url(base_url)
        self._headers = {"Authorization": f"Bearer {token}"}
        self._calls = 0

    async def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        self._calls += 1
        if self._calls > MAX_CALLS:
            raise HaloTechnicianError("HaloPSA agent read exceeded its call bound.")
        try:
            response = await self._client.get(
                self._base_url + path, headers=self._headers, params=params
            )
        except httpx.HTTPError as exc:
            raise HaloTechnicianError(
                f"HaloPSA agent read failed: {type(exc).__name__}."
            ) from exc
        if response.status_code != 200:
            raise HaloTechnicianError(
                f"HaloPSA agent read failed with HTTP {response.status_code}."
            )
        try:
            return response.json()
        except ValueError as exc:
            raise HaloTechnicianError("HaloPSA returned invalid JSON.") from exc

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        payload = await self._get_json(path, params)
        if not isinstance(payload, dict):
            raise HaloTechnicianError("HaloPSA returned an invalid agent page.")
        return payload

    async def _get_teams(self) -> list[dict[str, Any]]:
        payload = await self._get_json("/Team", {})
        if not isinstance(payload, list) or len(payload) > MAX_TEAMS:
            raise HaloTechnicianError("HaloPSA returned an invalid team list.")
        teams: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for row in payload:
            if not isinstance(row, dict):
                raise HaloTechnicianError("HaloPSA returned an invalid team row.")
            team_id = row.get("id")
            name = row.get("name")
            inactive = row.get("inactive")
            if (
                type(team_id) is not int
                or team_id <= 0
                or team_id in seen_ids
                or not isinstance(name, str)
                or not " ".join(name.split())
                or type(inactive) is not bool
            ):
                raise HaloTechnicianError("HaloPSA returned an invalid team row.")
            seen_ids.add(team_id)
            teams.append(
                {
                    "id": team_id,
                    "name": " ".join(name.split()),
                    "inactive": inactive,
                }
            )
        return teams

    async def list_active_technicians(self) -> dict[str, Any]:  # noqa: C901  bounded Halo roster/detail orchestration
        """Return active human technicians, skipped active agents, and page count."""
        summaries: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        total: int | None = None
        pages = 0
        for page in range(1, MAX_PAGES + 1):
            payload = await self._get(
                "/Agent",
                {
                    "pageinate": "true",
                    "page_no": page,
                    "page_size": PAGE_SIZE,
                },
            )
            pages = page
            if payload.get("page_no") != page:
                raise HaloTechnicianError(
                    "HaloPSA agent pagination acknowledgement is missing."
                )
            rows = payload.get("results")
            count = payload.get("record_count")
            if (
                not isinstance(rows, list)
                or len(rows) > PAGE_SIZE
                or type(count) is not int
                or count < 0
                or count > MAX_AGENTS
            ):
                raise HaloTechnicianError("HaloPSA agent page is malformed.")
            if total is None:
                total = count
            elif total != count:
                raise HaloTechnicianError(
                    "HaloPSA agent count changed during the read."
                )
            for row in rows:
                if not isinstance(row, dict):
                    raise HaloTechnicianError("HaloPSA returned an invalid agent row.")
                agent_id = row.get("id")
                disabled = row.get("isdisabled")
                is_agent = row.get("is_agent")
                if (
                    type(agent_id) is not int
                    or agent_id <= 0
                    or agent_id in seen_ids
                    or type(disabled) is not bool
                    or type(is_agent) is not bool
                ):
                    raise HaloTechnicianError(
                        "HaloPSA agent row lacks identity or account classification."
                    )
                seen_ids.add(agent_id)
                if disabled or not is_agent:
                    continue
                summaries.append(row)
            if len(seen_ids) >= total:
                break
            if len(rows) < PAGE_SIZE:
                raise HaloTechnicianError("HaloPSA agent page is incomplete.")
        else:
            raise HaloTechnicianError("HaloPSA agent list exceeds the page bound.")

        gate = asyncio.Semaphore(DETAIL_CONCURRENCY)

        async def _detail(summary: dict[str, Any]) -> dict[str, Any]:
            async with gate:
                detail = await self._get(
                    f"/Agent/{summary['id']}", {"includedetails": "true"}
                )
            if detail.get("id") != summary["id"]:
                raise HaloTechnicianError(
                    "HaloPSA agent detail does not match the listed agent."
                )
            return {"summary": summary, "detail": detail}

        try:
            async with asyncio.TaskGroup() as task_group:
                detail_tasks = [
                    task_group.create_task(_detail(row)) for row in summaries
                ]
        except* HaloTechnicianError as group:
            raise group.exceptions[0] from None
        details = [task.result() for task in detail_tasks]
        teams_meta = await self._get_teams()
        team_names = {team["id"]: team["name"] for team in teams_meta}
        technicians: dict[str, dict[str, Any]] = {}
        skipped: list[dict[str, Any]] = []
        for entry in details:
            summary = entry["summary"]
            detail = entry["detail"]
            agent_id = summary["id"]
            api_agent = detail.get("isapiagent")
            if api_agent is True or (
                isinstance(api_agent, str)
                and api_agent.strip().lower() in {"true", "1"}
            ):
                continue
            email = normalize_email(detail.get("email") or summary.get("email"))
            if email is None:
                skipped.append(
                    {
                        "halo_agent_id": agent_id,
                        "reason": "missing_or_invalid_email",
                    }
                )
                continue
            name = " ".join(
                str(summary.get("name") or detail.get("name") or "").split()
            )
            if not name:
                first = str(
                    detail.get("firstname") or summary.get("firstname") or ""
                ).strip()
                last = str(
                    detail.get("surname") or summary.get("surname") or ""
                ).strip()
                name = " ".join(part for part in (first, last) if part) or email
            teams_raw = detail.get("teams")
            if not isinstance(teams_raw, list):
                skipped.append(
                    {
                        "halo_agent_id": agent_id,
                        "reason": "missing_teams",
                    }
                )
                continue
            memberships: dict[int, dict[str, Any]] = {}
            malformed_teams = False
            for membership in teams_raw:
                if not isinstance(membership, dict):
                    malformed_teams = True
                    break
                team_id = membership.get("team_id")
                if type(team_id) is not int or team_id <= 0:
                    malformed_teams = True
                    break
                if membership.get("is_inactive") is True:
                    continue
                team_name = team_names.get(team_id) or " ".join(
                    str(membership.get("team_name") or "").split()
                )
                memberships[team_id] = {"id": team_id, "name": team_name}
            if malformed_teams:
                skipped.append(
                    {
                        "halo_agent_id": agent_id,
                        "reason": "missing_teams",
                    }
                )
                continue
            if email in technicians:
                raise HaloTechnicianError(
                    "HaloPSA has more than one active technician with the same email."
                )
            technicians[email] = {
                "halo_agent_id": agent_id,
                "email": email,
                "display_name": name[:120],
                "teams": [memberships[key] for key in sorted(memberships)],
            }
        return {
            "technicians": sorted(technicians.values(), key=lambda item: item["email"]),
            "skipped": sorted(skipped, key=lambda item: item["halo_agent_id"]),
            "teams": teams_meta,
            "total_agents": total,
            "pages": pages,
        }


async def load_active_technicians() -> dict[str, Any]:
    """Resolve the shared HaloPSA integration and read the active roster."""
    integration = await integrations.get(INTEGRATION_NAME, scope="global")
    if integration is None:
        raise HaloTechnicianError("HaloPSA integration is not connected.")
    config = dict(getattr(integration, "config", None) or {})
    base_url = config.get("base_url")
    oauth = getattr(integration, "oauth", None)
    token = getattr(oauth, "access_token", None) if oauth else None
    if not isinstance(token, str) or not token:
        raise HaloTechnicianError("HaloPSA OAuth access token is unavailable.")
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=5.0),
        follow_redirects=False,
    ) as client:
        reader = HaloTechnicianReader(client, str(base_url or ""), token)
        return await reader.list_active_technicians()
