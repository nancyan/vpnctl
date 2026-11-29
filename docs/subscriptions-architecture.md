# Subscription architecture (proposal)

Status: design draft. No production deployment or DNS changes.

## Goals

- A stable, per-user HTTPS subscription URL that survives replacement of the Russian entry VPS.
- Keep public client profiles restricted to Russian entry nodes. Finnish relay and Norwegian exit addresses must not appear in subscription payloads.
- Support v2RayTun-compatible subscription delivery; validate actual client import and refresh before migration.
- Preserve user UUIDs across entry-host replacements, while keeping subscription tokens independent of UUIDs.
- Support deployment on existing infrastructure before paying for another VPS.

## Architecture

The subscription service is logically independent of the RU-IN server lifecycle:

- `sub.aksellpllus.com`: permanent public HTTPS subscription address, hosted separately from RU-IN; availability from client networks must be verified.
- `vpnctl`: local source of truth for users, tokens, enabled entry nodes and generated client profiles.
- RU-IN: user-facing VLESS + REALITY entry; outbound relay routing stays private.
- FI-IN-1 / FI-IN-2 / NO-OUT: transit and exit; not published as alternative direct user endpoints.

Each user receives a unique unpredictable URL token (not their VLESS UUID). A subscription response contains only approved user-facing entry profiles. Never publish the live credentials or tokens in Git.

## Failure behavior and limitations

- Replacing an entry IP can be handled by updating DNS and/or centrally generated subscriptions, subject to client DNS caches and refresh behavior.
- With only one RU-IN, a failure means interruption until that host is replaced; subscription hosting cannot replace an unavailable entry server.
- Two mirrored subscription URLs do not provide automatic URL failover in all clients.
- v2RayTun refresh timing, auto-selection and on-demand behavior require testing on supported client versions.
- Already-issued `vless://` profiles containing a literal IP require one-time user migration to a domain-backed profile or a subscription.

## Proposed vpnctl stages

1. **Inventory and secrets**: private, versioned schema for entry nodes, users, UUIDs, revocation status and per-user subscription tokens; ensure secrets are not logged.
2. **Render**: deterministic VLESS profiles and subscription format, including XHTTP and REALITY options; publishing allowlist for RU-IN entries only.
3. **Publish**: atomically deploy HTTPS subscription output to a separate subscription host, with restrictive storage, rate limiting, and no indexing or caching of sensitive content.
4. **Sync**: apply user records to entry instances via a separately audited, opt-in process; do not modify 3x-ui SQLite as an external writer.
5. **Deploy**: idempotent NGINX, certificates and Xray deployment on explicitly authorized test hosts, with backups and validation.
6. **Healthcheck and recovery**: independently validate subscription retrieval, actual VPN routing and rollback/recovery procedures.

## Security and operational requirements

- Avoid static public repositories or public storage for subscription contents and UUIDs.
- Use HTTPS; random high-entropy per-user token; rate limits; optional token rotation/revocation; safe logs.
- Verify stable domain ownership, certificate renewals, cache headers and non-availability of listing/indexes.
- Preserve no-touch policy for all running production servers until separate staging validation and explicit operator approval.
- Test consumer behavior in v2RayTun before moving existing users.

## Implementation checkpoints

- [ ] Subscription source-of-truth schema and CLI user management
- [ ] Pure unit-tested rendering and output validation
- [ ] v2RayTun import and update integration test
- [ ] HTTPS publishing role on isolated test VPS
- [ ] Entry-node sync with 3x-ui ownership boundaries
- [ ] Host replacement simulation without reissuing the subscription URL
- [ ] Non-disruptive production migration plan
