"""CloudFlare: Sync Team Access (preview by default)."""

from __future__ import annotations

import asyncio

from bifrost import UserError, context, workflow
from modules.access import require_platform_admin
from modules.team_access import sync_team_access


@workflow(
    name="CloudFlare: Sync Team Access",
    description=(
        "Preview or apply invitation, role-policy update and managed-member "
        "removal for one mapped Cloudflare account from HaloPSA technicians "
        "and grants."
    ),
    category="CloudFlare",
    tags=["cloudflare", "identity", "team", "access", "reconcile"],
)
async def sync_cloudflare_team_access(
    organization_id: str = "",
    apply: bool = False,
    adopt_existing: bool = False,
    allow_super_admin_changes: bool = False,
) -> dict:
    """Reconcile one mapped account; preview unless apply=true."""
    require_platform_admin()
    if (
        not isinstance(organization_id, str)
        or type(apply) is not bool
        or type(adopt_existing) is not bool
        or type(allow_super_admin_changes) is not bool
    ):
        raise UserError(
            "organization_id must be text; apply, adopt_existing and "
            "allow_super_admin_changes must be booleans."
        )
    target = organization_id.strip() or str(getattr(context, "org_id", "") or "")
    if not target:
        raise UserError("An organization UUID is required to sync Cloudflare access.")
    try:
        async with asyncio.timeout(240):
            return await sync_team_access(
                target,
                apply=apply,
                adopt_existing=adopt_existing,
                allow_super_admin_changes=allow_super_admin_changes,
                run_id=str(getattr(context, "execution_id", "") or ""),
            )
    except (ValueError, RuntimeError) as exc:
        raise UserError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - convert SDK/platform I/O failures to safe workflow errors
        raise UserError(
            "CloudFlare team access sync failed during Bifrost or integration I/O "
            f"({type(exc).__name__}); reconcile before retrying."
        ) from None
