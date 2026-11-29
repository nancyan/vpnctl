# Subscription architecture

[English usage](subscriptions.en.md) · [Русская инструкция](subscriptions.ru.md)

## Implemented boundary

The subscription layer has three parts: a private local user registry, an offline renderer, and an opt-in HTTPS publisher. It distributes VLESS + REALITY + XHTTP profiles for approved Russian entry nodes. It does not provision those UUIDs on VPN servers or change the existing RU → EU relay → exit route.

| Component | Responsibility | Secrets it receives |
| --- | --- | --- |
| Controller | Registry changes, endpoint validation, bundle generation, SSH deployment | User UUIDs and tokens; public client-facing connection parameters |
| Publication host or mirror | HTTPS delivery of one immutable bundle through NGINX | Only rendered subscription payloads and their opaque token filenames |
| RU entry | VPN client authentication and forwarding | The users provisioned independently in Xray/3x-ui |
| EU relays and exits | Private transit and Internet egress | No subscription publication role |
| Client | Import, refresh, profile selection and VPN connection | Its own subscription URL and downloaded profiles |

No private REALITY key, panel password or subscription registry is needed on the publication host. A subscription payload does contain a user's VPN UUID: its URL is a bearer credential, and base64 encoding does not provide encryption.

## Stable identity

Each registry record has a stable VLESS UUID, an independent random 32-byte URL token and an enabled state. The UUID can be imported from an existing 3x-ui user. The random token determines `https://sub.example.com/s/<token>`.

Changing endpoint addresses, keys or labels preserves the subscription token. Rotating the token deliberately changes the user's subscription URL. The same user UUID appears in every profile returned to that user; it must already be configured in the correct inbound on every advertised RU entry.

Endpoint validation permits only `role: entry`, `country: RU`, `publish: true` and DNS addresses. This is an operator-maintained publication allowlist. The country label does not verify physical geography, reachability, routing or ownership. EU relay and exit addresses must not be added as direct-client fallback profiles.

## Render and publication lifecycle

1. A local registry mutation takes an exclusive file lock and writes the resulting private JSON atomically.
2. Rendering validates all records and endpoints before building a complete, private output directory. Each enabled user has one base64 payload file; `manifest.json` maps token filenames to SHA-256 checksums.
3. The publishing playbook validates the bundle, confirms the selected host's explicit inventory opt-in, checks the TLS certificate and configures only its managed NGINX virtual host.
4. The remote helper validates the staged bundle again and prepares a new release under `/var/lib/vpnctl/subscriptions`.
5. A local publication lock serializes writers. An atomic replacement of the `current` symlink exposes the complete new release. NGINX file caching is disabled so subsequent requests resolve the current release. A response whose file was already opened can finish from the old release; multiple HTTP requests are not one snapshot transaction.

Checksums detect corrupt or inconsistent files; the manifest is not a cryptographic signature. Local private storage and authenticated SSH protect the publication source. The directory and helper ownership checks prevent accidental overwrite of unrelated existing paths; they are not protection against an administrator who already controls the host.

The unit of atomicity is one publication host. Mirrors are updated independently, and a partial failure leaves different hosts on different releases until publication is retried. An old bundle remains capable of restoring old tokens if an operator deliberately republishes it; treat bundle backups as sensitive credentials and do not use an old release as an automatic rollback after a revocation.

## HTTPS and coexistence with VPN listeners

The role owns `/etc/nginx/sites-enabled/zz-vpnctl-subscriptions.conf`, the publication helper and the publication data directory. It does not rewrite existing site files, NGINX Stream maps, 3x-ui databases, Xray configuration, DNS or firewall rules.

The default listener is TLS on `127.0.0.1:9443`. It can share an existing public NGINX Stream port `443` when the subscription domain's SNI is routed to that address. A separate subscription DNS name and `server_name`, distinct from the VPN client SNI, select the subscription virtual host. Operators must verify this mapping; the role does not infer or change arbitrary existing Stream routing.

To preserve the existing implicit HTTPS default, the role supports the standard Debian/Ubuntu include layout: the main `http` block ends with `include /etc/nginx/sites-enabled/*;`, and its `zz-vpnctl-subscriptions.conf` must load after all existing sites. Shared HTTPS on `9443` must use the exact loopback listener if already configured; wildcard-only bindings or Stream listeners on that port are rejected for separate review. The role checks the actual configuration load order before reload.

Direct TLS on `443` is an explicit option for a host without a conflicting listener. A syntax-only `nginx -t` is insufficient to detect every cross-module bind conflict, so the role also checks for existing port use. TLS certificate issuance and renewal remain operator-managed prerequisites.

Only exact `/s/<43-character-url-safe-token>` paths expose subscription payloads. `/healthz` returns `204`; other paths return `404`. The virtual host disables directory listing, request logging and open-file caching, sends `Cache-Control: no-store`, and does not expose manifests or release directories. The endpoint allows GET/HEAD only. It sends a profile title and an update interval in hours, following the [v2RayTun header documentation](https://docs.v2raytun.com/overview/supported-headers).

## Revocation semantics

| Operation | After rendering and publishing on every mirror | What is unaffected |
| --- | --- | --- |
| Disable a user | The old subscription URL returns `404` | Cached profiles, their UUIDs and established VPN sessions |
| Rotate a token | The old URL returns `404`; the new URL returns the current profiles | The user's VPN UUID |
| Enable a disabled user | The existing token is served again | VPN-side provisioning |
| Change an entry | The existing URL serves the updated profile list | Client refresh timing and DNS caches |
| Revoke a UUID in Xray/3x-ui | Controlled by that VPN server's own behavior | A separately published subscription until it is disabled and republished |

A subscription server cannot erase credentials already downloaded by a client. Full access revocation needs the UUID revoked on each entry as well as a new subscription publication. Expiry enforcement, traffic quota accounting and automatic 3x-ui synchronization are outside this feature. No fabricated usage or quota headers are emitted.

## Availability without another VPS

The service is logically separate from a particular entry IP and may run on existing RU hosts. A separate subscription VPS is not required. Identical bundles can be mirrored on two existing RU hosts, both configured for the same permanent subscription domain and valid TLS certificates.

A stable domain alone does not provide high availability. If the only entry and its subscription endpoint share one unavailable host, both services are unavailable. Moving the domain to a healthy mirror requires DNS changes and is subject to resolver/client caches. Adding multiple DNS addresses is not a guarantee that every client tries another address successfully. The project does not implement health-based DNS changes or client-side URL failover.

An entry replacement can preserve user UUIDs, subscription tokens and domain names, but the new inbound must be provisioned first. Clients then need to resolve or refresh the new endpoint. Existing individual IP-based `vless://` profiles require a one-time migration to subscriptions.

## Verification boundaries

Automated tests can verify registry operations, generated formats, bundle validation, atomic replacement and NGINX behavior. They do not establish that a deployment is reachable from every client network or that each version of v2RayTun selects a fallback automatically.

Before migrating users, perform a targeted acceptance check on an isolated host: public HTTPS and certificate validation, one real subscription import, one refresh without changing the URL, a normal VPN connection through an advertised entry, and an old-token retrieval after disable/rotation. Test every mirror's publication. Fault-switching experiments on production traffic require a separate operational decision.

## Subsequent work

- Optional, separately scoped synchronization with a supported 3x-ui interface, preserving its configuration ownership.
- Real client integration and RU entry replacement exercises.
- Operator-selected DNS/availability automation and observability that does not log bearer URLs.
- User expiry and quota enforcement backed by actual VPN-side state.
