"""Configurable Halo team -> Cloudflare role presets for customer accounts.

Presets come from the Solution's ``cloudflare_team_role_presets_json`` config
and are validated against a fixed deny list every time they are loaded, so a
configuration change cannot derive privileged or developer-platform roles.
Team memberships match by Halo team name; ticket-assignment visibility
("Can be assigned to" / in_section) is not required.
"""

from __future__ import annotations

from typing import Any

_DENIED_PREFIXES = (
    "billing",
    "cloudflare pages",
    "cloudflare r2",
    "d1 ",
    "kv ",
    "r2 ",
    "workflows ",
    "workers ",
)

PresetMap = dict[str, tuple[str, tuple[str, ...]]]


def normalize_team_name(value: object) -> str:
    return " ".join(str(value or "").split())


def is_denied_preset_role(name: str) -> bool:
    """Return True for roles that must never be derived from a Halo team."""
    folded = normalize_team_name(name).casefold()
    return (
        not folded
        or "super administrator" in folded
        or folded == "administrator"
        or folded.startswith(_DENIED_PREFIXES)
    )


def validate_role_presets(raw: Any) -> PresetMap:
    """Validate a JSON team-name -> role-name mapping and return its normalized form."""
    if not isinstance(raw, dict):
        raise ValueError(
            "cloudflare_team_role_presets_json must be a JSON object mapping "
            "Halo team names to Cloudflare role arrays."
        )
    presets: PresetMap = {}
    for raw_team, raw_roles in raw.items():
        if not isinstance(raw_team, str) or not normalize_team_name(raw_team):
            raise ValueError("Halo team role presets require non-empty team names.")
        team_name = normalize_team_name(raw_team)
        team_key = team_name.casefold()
        if team_key in presets:
            raise ValueError(
                f"Halo team role presets contain duplicate team {team_name!r}."
            )
        if not isinstance(raw_roles, list):
            raise ValueError(
                f"Halo team role preset {team_name!r} must contain a role array."
            )
        role_names: list[str] = []
        seen: set[str] = set()
        for raw_role in raw_roles:
            if not isinstance(raw_role, str) or not normalize_team_name(raw_role):
                raise ValueError("Halo team role presets contain an empty role name.")
            role = normalize_team_name(raw_role)
            if is_denied_preset_role(role):
                raise ValueError(
                    f"Halo team role preset {team_name!r} contains forbidden role {role!r}."
                )
            folded = role.casefold()
            if folded in seen:
                raise ValueError(
                    f"Halo team role preset {team_name!r} contains duplicate role {role!r}."
                )
            seen.add(folded)
            role_names.append(role)
        presets[team_key] = (team_name, tuple(role_names))
    return presets


def is_preset_role(name: str, presets: PresetMap) -> bool:
    """Return whether a Cloudflare role name is in the configured preset universe."""
    folded = normalize_team_name(name).casefold()
    return any(
        role.casefold() == folded
        for _, (_, role_names) in presets.items()
        for role in role_names
    )


def roles_for_teams(
    teams: list[dict[str, Any]], presets: PresetMap
) -> tuple[list[str], list[dict[str, Any]]]:
    """Return the union of configured roles and the matched Halo teams."""
    if not isinstance(teams, list):
        raise ValueError("HaloPSA team memberships are invalid.")
    matched: dict[str, dict[str, Any]] = {}
    for team in teams:
        if not isinstance(team, dict):
            raise ValueError("HaloPSA team memberships are invalid.")
        team_name = team.get("name")
        if not isinstance(team_name, str) or not normalize_team_name(team_name):
            raise ValueError("HaloPSA team memberships contain an invalid team name.")
        team_key = normalize_team_name(team_name).casefold()
        preset = presets.get(team_key)
        if preset is None:
            continue
        canonical_name, role_names = preset
        source = matched.get(team_key)
        if source is None:
            source = {
                "id": team.get("id"),
                "name": canonical_name,
                "role_names": list(role_names),
            }
            matched[team_key] = source
        elif source["id"] is None and team.get("id") is not None:
            source["id"] = team.get("id")
    source_teams = sorted(
        matched.values(), key=lambda item: (str(item["name"]).casefold(), item["name"])
    )
    roles_by_key: dict[str, str] = {}
    for source in source_teams:
        for role in source["role_names"]:
            roles_by_key.setdefault(role.casefold(), role)
    return sorted(roles_by_key.values()), source_teams


def team_configuration_blockers(
    halo_teams: list[dict[str, Any]], presets: PresetMap
) -> list[dict[str, Any]]:
    """Report configured Halo teams that are missing or inactive."""
    if not isinstance(halo_teams, list):
        return [
            {
                "code": "halo_team_configuration_drift",
                "reason": "team_list_missing",
            }
        ]
    by_name: dict[str, dict[str, Any]] = {}
    for row in halo_teams:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if isinstance(name, str) and normalize_team_name(name):
            by_name[normalize_team_name(name).casefold()] = row
    blockers: list[dict[str, Any]] = []
    for expected_key in sorted(presets, key=lambda key: presets[key][0].casefold()):
        expected_name, _ = presets[expected_key]
        row = by_name.get(expected_key)
        if row is None:
            blockers.append(
                {
                    "code": "halo_team_configuration_drift",
                    "team_name": expected_name,
                    "reason": "missing",
                }
            )
        elif row.get("inactive") is True:
            blocker: dict[str, Any] = {
                "code": "halo_team_configuration_drift",
                "team_name": expected_name,
                "reason": "inactive",
            }
            if isinstance(row.get("id"), int):
                blocker["team_id"] = row["id"]
            blockers.append(blocker)
    return blockers
