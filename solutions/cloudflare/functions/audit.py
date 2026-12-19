"""CloudFlare: Audit Team Access (read-only)."""

from __future__ import annotations

import asyncio

from bifrost import UserError, context, workflow
from modules.access import require_platform_admin
from modules.team_access import audit_team_access


@workflow(
    name="CloudFlare: Audit Team Access",
    description=(
        "Read-only comparison of active HaloPSA technicians and managed customer "
        "grants against one mapped Cloudflare account's members and roles."
    ),
    category="CloudFlare",
    tags=["cloudflare", "identity", "team", "access", "read-only"],
)
async def audit_cloudflare_team_access(
    organization_id: str = "",
    adopt_existing: bool = False,
    allow_super_admin_changes: bool = False,
) -> dict:
    """Return the current account members and planned access reconciliation."""
    require_platform_admin()
    if (
        not isinstance(organization_id, str)
        or type(adopt_existing) is not bool
        or type(allow_super_admin_changes) is not bool
    ):
        raise UserError(
            "organization_id must be text; adopt_existing and "
            "allow_super_admin_changes must be booleans."
        )
    target = organization_id.strip() or str(getattr(context, "org_id", "") or "")
    if not target:
        raise UserError("An organization UUID is required to audit Cloudflare access.")
    try:
        async with asyncio.timeout(150):
            return await audit_team_access(
                target,
                adopt_existing=adopt_existing,
                allow_super_admin_changes=allow_super_admin_changes,
            )
    except (ValueError, RuntimeError) as exc:
        raise UserError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - convert SDK/platform I/O failures to safe workflow errors
        raise UserError(
            "CloudFlare team access audit failed during Bifrost or integration I/O "
            f"({type(exc).__name__}); no changes were made."
        ) from None
