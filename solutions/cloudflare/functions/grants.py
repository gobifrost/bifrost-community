"""CloudFlare: Set Team Grant (preview by default)."""

from __future__ import annotations

import asyncio

from bifrost import UserError, context, workflow
from modules.access import require_platform_admin
from modules.team_access import set_team_grant


@workflow(
    name="CloudFlare: Set Team Grant",
    description=(
        "Preview or save one customer-account grant from Halo team role presets "
        "or explicit roles; revoke with enabled=false."
    ),
    category="CloudFlare",
    tags=["cloudflare", "identity", "team", "access", "grant"],
)
async def set_cloudflare_team_grant(
    organization_id: str,
    email: str,
    role_names_csv: str = "",
    enabled: bool = True,
    apply: bool = False,
    role_mode: str = "",
    allow_out_of_preset_roles: bool = False,
) -> dict:
    """Preview or save one customer-account grant row."""
    require_platform_admin()
    if (
        not isinstance(organization_id, str)
        or not isinstance(email, str)
        or not isinstance(role_names_csv, str)
        or type(enabled) is not bool
        or type(apply) is not bool
    ):
        raise UserError(
            "organization_id, email and role_names_csv must be text; "
            "enabled and apply must be booleans."
        )
    if not isinstance(role_mode, str) or type(allow_out_of_preset_roles) is not bool:
        raise UserError(
            "role_mode must be text; allow_out_of_preset_roles must be a boolean."
        )
    try:
        async with asyncio.timeout(60):
            return await set_team_grant(
                organization_id.strip(),
                email,
                role_names_csv=role_names_csv,
                enabled=enabled,
                apply=apply,
                updated_by=str(getattr(context, "email", "") or ""),
                role_mode=role_mode,
                allow_out_of_preset_roles=allow_out_of_preset_roles,
            )
    except (ValueError, RuntimeError) as exc:
        raise UserError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - convert SDK/platform I/O failures to safe workflow errors
        raise UserError(
            "CloudFlare team grant update failed during Bifrost or integration I/O "
            f"({type(exc).__name__}); reconcile before retrying."
        ) from None
