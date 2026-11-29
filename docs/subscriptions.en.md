# vpnctl subscriptions

[Русский](subscriptions.ru.md) · [Architecture](subscriptions-architecture.md)

`vpnctl` creates a stable HTTPS subscription URL for each user, such as `https://sub.example.com/s/<random-token>`. The URL returns the current list of approved Russian entry profiles. Entry addresses and connection parameters can change while the user's subscription URL stays the same.

The feature includes a local user registry, subscription generation and NGINX publication. A publication atomically replaces the entire served set on one host. Registry commands alone do not change a server: render and publish again after each relevant change.

**Scope:** this feature does not provision users in Xray/3x-ui, change VPN routes, obtain certificates or manage DNS. HTTPS delivery and actual VPN connectivity are separate checks. Validate import and refresh in the client versions you use before migrating users.

## 1. Prepare private local data

Run these commands on the controller: Linux or Ubuntu in WSL. Publication requires Ansible and working SSH access to the selected host.

```bash
cd ~/vpnctl
source .venv/bin/activate
umask 077
mkdir -p private
chmod 700 private
```

Keep the registry, endpoints, URLs and generated bundles under `private/`, which is ignored by Git. Never put UUIDs, tokens or the registry in a public repository or website directory.

### Migrate an existing user

Use the UUID **already provisioned in the correct inbound on every published RU entry**. Reading it interactively keeps the value out of shell command history:

```bash
read -r -s -p 'Existing user UUID: ' existing_uuid
printf '\n'
python3 vpnctl.py --lang en subscriptions --store private/users.json \
  add alice --uuid "$existing_uuid"
unset existing_uuid

python3 vpnctl.py --lang en subscriptions --store private/users.json list
```

`alice` is a local label. The registry stores the VLESS UUID and an independent random subscription token. Normal `add` and `list` output does not print these secrets.

Calling `add alice` without `--uuid` generates a new UUID. Provision it separately on every selected entry before distributing the subscription. A local registry entry does not automatically grant VPN access.

## 2. Describe client-facing entries

```bash
cp examples/subscription-endpoints.example.json private/subscription-endpoints.json
chmod 600 private/subscription-endpoints.json
```

Edit the copy with the **RU entry's** actual inbound parameters. The example deliberately contains an invalid public-key placeholder, so it cannot accidentally be used as a working profile.

| Field | Value |
| --- | --- |
| `id` | Short client profile label, such as `RU-Primary` |
| `role`, `country`, `publish` | `entry`, `RU`, `true` respectively |
| `address` | Client-accessible entry DNS name |
| `port` | External entry port, not the loopback Xray port behind NGINX |
| `public_key`, `short_id`, `sni` | REALITY settings for that inbound |
| `path`, `mode` | XHTTP path and mode matching the server |
| `spx` | Optional public Reality spiderX path (`spx`), such as `/spider-path` |
| `host` | Optional XHTTP host; an empty string preserves `host=` |
| `x_padding_bytes` | Optional XHTTP padding range, e.g. `100-1000` |
| `extra` | Optional XHTTP object with string `mode`, `scMaxEachPostBytes`, `xPaddingBytes` |
| `fingerprint` | Defaults to `firefox`; `chrome` can be selected explicitly |

Only explicitly published RU entry nodes with DNS addresses are accepted. Do not include FI-IN or NO-OUT in this file. `country: RU` is operator-supplied metadata, not a geolocation check; verify that each endpoint is an approved Russian entry.

The user's UUID is used in every profile in their subscription, so it must be configured on both entries when publishing two RU nodes. Each entry may have its own REALITY public key and transport settings.

## 3. Render a bundle

```bash
python3 vpnctl.py --lang en subscriptions --store private/users.json render \
  --endpoints private/subscription-endpoints.json \
  --output private/subscriptions-001
```

The output directory must be absent or empty with mode `0700`. Each enabled user gets a file containing a base64-encoded list of VLESS links. The filename is their opaque token. `manifest.json` records SHA-256 checksums. Local files have mode `0600`.

All parameters are checked before output is written. An invalid entry must not leave a partially rendered bundle. Use a new directory, such as `private/subscriptions-002`, for each update. A bundle with no enabled users is valid: publishing it removes every previously served subscription.

## 4. Prepare the publication host

An existing RU host can serve subscriptions; another VPS is not required. For mirrors, deploy the same bundle to each selected RU host.

The host must already have:

- Debian/Ubuntu, active NGINX under systemd, Python 3, OpenSSL and the `www-data` group.
- A valid certificate covering the subscription domain and its private key. Configure renewal and the corresponding NGINX reload separately.
- HTTPS reachability for the subscription domain from client networks.

Copy the sample inventory into the private directory, then edit the SSH endpoint/user, domain and certificate paths:

```bash
cp examples/subscription-inventory.example.yml private/subscription-inventory.yml
chmod 600 private/subscription-inventory.yml
```

If you already have a working inventory, add the variables to the selected host there and use that inventory path instead. Do not replace an existing inventory with the example file.

Main settings:

```yaml
vpnctl_subscription_host: true
vpnctl_subscription_domain: sub.example.com
vpnctl_subscription_certificate: /etc/letsencrypt/live/sub.example.com/fullchain.pem
vpnctl_subscription_certificate_key: /etc/letsencrypt/live/sub.example.com/privkey.pem
vpnctl_subscription_listen: '127.0.0.1:9443'
vpnctl_subscription_title: 'My VPN'
vpnctl_subscription_update_hours: 1
```

### Connect HTTPS to the existing layout

The dedicated subscription virtual host listens on `127.0.0.1:9443` by default. This fits an existing public NGINX Stream listener on `443` that sends ordinary HTTPS traffic to that loopback address. Use a separate subscription DNS name, distinct from the VPN profile's client SNI. The subscription domain must follow that Stream route, rather than the VPN inbound route. The role does not modify the SNI map; confirm the routing before publishing.

The supported layout is the standard Debian/Ubuntu NGINX structure: the main `http` block must end with `include /etc/nginx/sites-enabled/*;`, and the managed `zz-vpnctl-subscriptions.conf` must load after all existing site files. This preserves the previous default HTTPS website. If HTTPS already uses `9443`, an exact `127.0.0.1:9443 ssl` listener is expected; a wildcard-only listener, Stream on that port or a custom include order needs separate review. The role stops without rewriting existing VPN files.

On a separate HTTPS host with no existing listener on `443`, set `vpnctl_subscription_listen: '443'`. The role refuses conflicts with existing listeners or configuration. Do not select this mode on a host where NGINX Stream or Xray already owns `443`.

The role manages its own `/etc/nginx/sites-enabled/zz-vpnctl-subscriptions.conf`, data under `/var/lib/vpnctl/subscriptions` and a publication helper. It refuses to overwrite an unknown existing configuration file. Certificate and NGINX syntax checks precede activation; failure rolls back the role's virtual-host changes.

## 5. Publish

```bash
python3 vpnctl.py --lang en \
  --inventory private/subscription-inventory.yml \
  publish-subscriptions --host ru_primary \
  --bundle private/subscriptions-001 --apply
```

Enter `APPLY` at the prompt. Add `--yes` for previously configured automation. The command targets one explicit host; `--all` publication is not supported.

Files are verified against the manifest, transferred through a private temporary directory, and prepared as a separate release. The `current` pointer switches atomically to a fully prepared release. New requests after publication use the new set; a request that already opened a file before the switch can finish sending the old response. This does not create a transaction across several client HTTP requests. A lock serializes publication on the host. NGINX receives read access to the published files; the local user registry is not transferred.

For a mirror named `ru_backup`, publish **the same bundle** with another command. Multiple-host updates are not a distributed transaction. If an update fails partway through, retry on the mirrors that did not receive it.

## 6. Obtain and import the URL

```bash
python3 vpnctl.py --lang en subscriptions --store private/users.json \
  url alice --base-url https://sub.example.com \
  --output private/alice.subscription-url
```

The URL containing the token is saved to a private file. Without `--output`, the explicit `url` command prints it to the terminal. Treat this as intentional secret disclosure and send the URL only to its intended user. Existing output files are not overwritten; after rotation, save the new URL to a new filename, such as `private/alice-2.subscription-url`.

`--base-url` accepts an HTTPS DNS origin without user information, query parameters or an additional path. An explicit valid TLS port is allowed. The resulting path is always `/s/<token>`.

In v2RayTun, import the HTTPS URL **as a subscription**, refresh its server list, then connect to the required profile. Users with existing standalone `vless://` profiles need a one-time subscription import. Server-side updates do not convert those old individual profiles into subscriptions.

NGINX sends the profile title and `profile-update-interval`. The [v2RayTun header documentation](https://docs.v2raytun.com/overview/supported-headers) defines the interval in hours. This is a client hint, not a promise of background refresh or automatic server selection. The server does not invent traffic counters, quotas or expiry information.

## Verify the result

Check public HTTPS without a secret URL:

```bash
curl --silent --show-error --fail --max-time 10 \
  --output /dev/null --write-out 'HTTPS: %{http_code}\n' \
  https://sub.example.com/healthz
```

Expect `204`. This checks HTTPS virtual-host reachability, not subscription content or VPN connectivity.

Next, import the saved URL into your client. Only the approved RU profiles should appear. Connect and check the actual exit IP. To exercise refresh, change one node's `id`, render and publish a new bundle, then refresh the existing subscription in the client. The new label should appear while the HTTPS URL remains unchanged. Passing CI does not replace this client check.

## Update, disable and rotate

| Goal | Local change | Required follow-up |
| --- | --- | --- |
| Change an entry address or settings | Edit `private/subscription-endpoints.json` | Render a new bundle and publish it to every mirror |
| Disable subscription retrieval | `disable alice` | Render and publish; the old URL should return `404` |
| Restore retrieval | `enable alice` | Render and publish; the token is preserved |
| Replace a leaked URL | `rotate alice` | Render and publish; use `url` to obtain and distribute the new URL |
| Revoke VPN access entirely | Revoke the UUID in Xray/3x-ui on all entries | Also disable the subscription and publish the new bundle |

Example:

```bash
python3 vpnctl.py --lang en subscriptions --store private/users.json disable alice
python3 vpnctl.py --lang en subscriptions --store private/users.json render \
  --endpoints private/subscription-endpoints.json \
  --output private/subscriptions-002
python3 vpnctl.py --lang en --inventory private/subscription-inventory.yml \
  publish-subscriptions --host ru_primary \
  --bundle private/subscriptions-002 --apply
```

**Subscription revocation and VPN access revocation are separate operations.** Previously downloaded VLESS profiles contain the UUID and can remain cached. Returning `404` does not erase those profiles or disconnect existing sessions. Automatic UUID, expiry and quota synchronization with Xray/3x-ui is outside this feature.

Rotation changes the HTTPS URL. Ordinary server-address updates preserve the token and URL. A revocation is effective everywhere only after every mirror has been updated; a mirror serving an old bundle can still serve the old token.

## Availability and storage

A permanent domain separates the subscription URL from a host IP. It does not create a backup server or remove DNS and client cache delays. If subscriptions share the only RU entry and that host fails, both services fail. You can deploy identical subscriptions to a second existing RU host in advance and move DNS when needed; DNS switching and client cache behavior remain separate concerns.

NGINX permits GET/HEAD only at the exact token route, does not expose manifests or directory listings, disables request logging for this virtual host and disables subscription-file caching. Anyone who has the HTTPS URL can retrieve its contents; base64 is not encryption. Protect a backup of the private registry: recovering users' original tokens depends on it.
