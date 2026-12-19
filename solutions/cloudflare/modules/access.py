"""Authorization guard for provider-wide CloudFlare team operations."""

from __future__ import annotations

from bifrost import UserError, context


def require_platform_admin() -> None:
    """Require a trusted, interactive platform-administrator execution."""
    if (
        not getattr(context, "user_id", None)
        or getattr(context, "is_platform_admin", False) is not True
        or getattr(context, "is_function_key", False)
    ):
        raise UserError("Platform administrator access is required.")
