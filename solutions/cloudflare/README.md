# CloudFlare Team Access

Bifrost-owned technician identity and membership machinery for Cloudflare accounts.

The Solution reads active human technicians from HaloPSA (`/Agent`) and reconciles
their named Cloudflare member identities through account-owned API tokens. It is
preview-first and platform-admin only.

## Source of truth

- **Technicians:** active human HaloPSA agents, with each active agent's
  `/Agent/{id}` detail read to exclude API/service agents and confirm the email.
  Disabled agents, non-agents and API agents are excluded; active agents without
  a valid email or with missing/malformed team memberships are reported in
  `roster.skipped` / `roster_blockers`. Halo team membership counts even when the
  membership's "Can be assigned to" checkbox is off (`in_section=false`): a
  visibility-only team member still gets team-derived roles. Team names come
  from `/Team`; a renamed, missing or inactive configured team blocks apply.
  Audit and preview still return the rest; `apply=true` refuses to run while the
  roster or configured Halo team mapping is incomplete.
- **Provider account:** every active HaloPSA technician is targeted in the mapped
  account for the Provider organization, with the roles in config
  `cloudflare_team_provider_roles_csv` (default: `Administrator Read Only`).
- **Customer accounts:** access is explicit. Save a grant for the customer Bifrost
  organization and technician email with `CloudFlare: Set Team Grant`, then run
  `CloudFlare: Sync Team Access` for that organization. Each grant has
  `role_mode`:
  - `teams`: roles are the union of the configured Halo team presets below,
    recomputed every sync. A technician with no preset roles resolves to no grant
    (`ignored_grants` reason `no_team_roles`). Configure
    `cloudflare_team_role_presets_json` for your own Halo team names and
    Cloudflare roles before using this mode.
  - `explicit`: `role_names` replace the team presets. Roles outside the
    configured preset universe require `allow_out_of_preset_roles=true` when
    setting the grant.
- **Halo team role presets:** config value `cloudflare_team_role_presets_json`
  maps HaloPSA team names (matched case-insensitively after whitespace
  normalization) to Cloudflare account role arrays. The manifest ships a starter
  matrix for common MSP teams; replace it with your teams and roles. Use `[]` for
  teams that should grant no access. Super Administrator, `Administrator`,
  Billing roles and developer-platform roles are always refused. Multiple teams
  union their role sets. Starter matrix:

  | Halo team(s) | Customer Cloudflare roles |
  | --- | --- |
  | Dispatch, Sales, Administration | None |
  | First Contact Resolution, Account Managers, Project Managers, Scoping Engineers | `Minimal Account Access`, `DNS Record Read`, `Zone Settings Read`, `Analytics` |
  | Field Engineers | Read bundle + `DNS Record Admin`, `Cache Purge`, `Cloudflare Tunnel: Read` |
  | Project Engineers | Field bundle + `Zone Settings Admin`, `SSL/TLS Admin`, `Cache Admin`, `Firewall`, `DNSSEC Admin`, `Cloudflare Tunnel: Admin`, `Audit Logs Viewer` |
  | Infrastructure | Project bundle + `Account Rulesets Admin`, `Cloudflare Zero Trust`, `Cloudflare Access`, `Cloudflare Gateway`, `Observability Read` |
- **Managed memberships:** `cloudflare_team_memberships` records the memberships
  Bifrost invited or adopted, tied to the exact Cloudflare account ID and member
  ID. Only matching ledger memberships are ever removed or deprovisioned;
  unrelated account members, policy-based members, and mismatched ledger rows
  are reported and left untouched.

## Setup

0. Install the Solution into your Bifrost Provider organization (`--org
   <provider-org>`), not `--global`. Grants, ledger rows and configuration are
   addressed in the executing Provider organization's scope, and the workflows
   refuse to run outside a Provider organization context.
1. In each Cloudflare account (the Provider's own and each customer account),
   create an
   **account-owned API token** with `Account Settings Read` and
   `Account Settings Write` (or `SCIM Provisioning`) for the account's members
   and roles. Do not use a Global API Key or a personal user token.
2. Create a `CloudFlare Team Access` integration mapping for the Bifrost
   organization:
   - Entity ID: the Cloudflare Account ID.
   - `api_token` secret: that account's member-management token.
   The workflow resolves the exact organization mapping and never falls back to
   a global integration default or another organization's mapping.
3. Review `cloudflare_team_role_presets_json` in the Provider organization config
   scope and replace the starter Halo team names and Cloudflare role names with
   your own. Optionally set `cloudflare_team_provider_roles_csv` to the Provider
   account's desired role names (default: `Administrator Read Only`).

Use a separate integration token for this Solution; the existing read-only
`Cloudflare` inventory integration is not a member-administration credential.

## Workflows

- **`CloudFlare: Audit Team Access`** — read-only. Lists the mapped account's
  members, resolves Cloudflare roles, compares them with the desired HaloPSA
  roster (Provider account) or enabled grants (customer account), and returns
  planned actions without writing to Cloudflare or the tables.
- **`CloudFlare: Sync Team Access`** — preview by default (`apply=false`). With
  `apply=true`, invites missing active technicians, updates role policies on
  managed members, adopts existing members only when `adopt_existing=true`, and
  removes/deactivates managed memberships that are no longer desired. Refuses to
  apply if a planned change would remove the last accepted Super Administrator.
  Changing or removing any Super Administrator, or granting a Super
  Administrator role, requires `allow_super_admin_changes=true`; accounts with
  policy-based members are treated as uncertain and access-changing actions are
  blocked. A ledger save failure returns `ledger_failure` and marks remaining
  actions skipped instead of losing the run report.
- **`CloudFlare: Set Team Grant`** — preview/apply one customer-account grant row.
  With `role_mode=teams` (the default when `role_names_csv` is empty), the
  preview shows the derived `effective_role_names` and `source_teams`; with
  `role_mode=explicit`, supply `role_names_csv` (and
  `allow_out_of_preset_roles=true` for roles outside the preset universe). Set
  `enabled=false` to disable the grant so the next sync deprovisions the managed
  membership.

`organization_id` defaults to the workflow execution organization (the Provider
organization when run from the installed Provider workflow). Pass a customer
organization UUID explicitly for customer accounts. Every run requires a
Provider organization execution context (`context.organization.is_provider is
true`); the Provider account is recognized only when the target equals that
execution organization. Grants and the managed-membership ledger are read and
written in the executing Provider organization's table scope so customer syncs
cannot fork ledger history by caller context. The workflows do not assume a
particular Provider organization UUID.

## Safety

- Every Cloudflare write is behind `apply=true`; preview is the default.
- An incomplete or empty HaloPSA roster or configured Halo team drift blocks
  apply; audit/preview show `roster_blockers`.
- Existing Cloudflare members not in the ledger are reported as unmanaged and
  are never changed or removed unless `adopt_existing=true` is explicitly passed.
- Members using Cloudflare's policy-based access model are reported as unmanaged
  and never rewritten; access-changing reconciliation is blocked while they exist
  because their Super Administrator status cannot be verified.
- Ledger rows only match when both Cloudflare account ID and member ID agree.
  Mismatched rows are reported in `stale_ledger` and left untouched.
- Member writes are sequential, bounded by a 150-second write budget from the
  start of the run, and each successful Cloudflare write saves its ledger row
  immediately. A partial failure is returned as data; remaining writes are marked
  skipped if the budget is exhausted. If a ledger save fails after a Cloudflare
  write, that action is reported as `applied_ledger_failed`, remaining actions
  are marked skipped, and `ledger_failure` is returned for reconciliation.
- An active ledger row whose Cloudflare account ID no longer matches the
  mapping blocks the organization's apply with an `account_remap` action and a
  `stale_ledger` entry, so the old account's access cannot be silently
  forgotten. Recovery after an intentional account move: clean up the old
  account membership manually, then set the old ledger row to `status: removed`
  (or remove it) before rerunning the sync.
- No error result or log contains the integration token.

Before relying on apply, run a live read-only `CloudFlare: Audit Team Access`
against the Provider account and confirm which members Cloudflare returns with
`has_policies` / `policy_groups`; members with no role assignments who use
Cloudflare policy-based access are intentionally treated as unmanaged and block
access-changing actions. Members that have both legacy roles and the policy view
Cloudflare returns for them remain role-based.
