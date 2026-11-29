# vpnctl subscriptions: offline MVP / Подписки (первый этап)

**Status:** prototype only. Offline rendering tested by unit tests; **not yet deployed as a subscription server**. Does not modify 3x-ui, DNS, NGINX, Xray, or production servers.

This module builds per-user, base64-encoded VLESS subscription responses for v2RayTun-style clients. Each user has a persistent VLESS UUID and an independent 32-byte random URL token. The same token remains valid when the RU entry address changes and the subscription is re-rendered. Tokens are credentials: protect and do not share them.

## Create a private registry

```bash
cd ~/vpnctl
mkdir -p private
chmod 700 private
python3 vpnctl.py --lang ru subscriptions --store private/users.json add alice
python3 vpnctl.py --lang ru subscriptions --store private/users.json list
```

To reuse an existing 3x-ui UUID during an eventual migration:

```bash
python3 vpnctl.py --lang ru subscriptions --store private/users.json add bob --uuid "EXISTING-USER-UUID"
```

**Important:** this only stores the UUID locally. It does not synchronize a client into 3x-ui or automatically grant access on an entry server.

## Define public-facing RU entry endpoints

Create `private/subscription-endpoints.json` (private, mode 0600):

```json
{
  "nodes": [
    {
      "id": "RU-Primary",
      "role": "entry",
      "country": "RU",
      "publish": true,
      "address": "ru-in.example.com",
      "port": 443,
      "public_key": "REPLACE_WITH_REAL_43_CHARACTER_PUBLIC_KEY_____",
      "short_id": "a1b2c3d4",
      "sni": "edge.example.com",
      "path": "/connect-v1",
      "fingerprint": "chrome"
    }
  ]
}
```

Values are **examples**, not production credentials. `address` must be a DNS hostname, not an IP. `country: RU`, `role: entry`, and `publish: true` are explicit publishing gates. This validates metadata, **not physical geolocation**: the operator must independently ensure these hosts are approved Russian entry servers. Never include FI-IN-1, FI-IN-2, or NO-OUT in this file.

## Render offline

```bash
python3 vpnctl.py --lang ru subscriptions --store private/users.json render \
  --endpoints private/subscription-endpoints.json \
  --output private/subscriptions-out
```

Each active user produces a private file named by their opaque subscription token, containing a base64-encoded list of VLESS links. Disabled users are omitted. The output directory must be absent or empty; rendering never overwrites a live publication directory.

A future HTTPS service can map a permanent address of the form `https://sub.aksellpllus.com/s/<token>` to that content, but **HTTPS serving, atomic publishing, access control, user expiry, real client refresh tests and domain failover are not yet implemented**. Never host the private registry itself under a public document root.

## Disable, enable, rotate

```bash
python3 vpnctl.py --lang ru subscriptions --store private/users.json disable alice
python3 vpnctl.py --lang ru subscriptions --store private/users.json enable alice
python3 vpnctl.py --lang ru subscriptions --store private/users.json rotate alice
```

After disable/rotate, re-render and atomically replace the eventual published content. Old subscription endpoints **must** be removed on publication; the current offline renderer does not revoke previously served files or revoke existing VLESS UUID access. Rotation changes the subscription URL and therefore requires communicating the new URL.

## Security limitations and next phase

- Registry and rendered content are ignored by Git under `private/`. Verify ignore status before use; never commit real identifiers, subscription tokens or private keys.
- Tokens are 32 random bytes, encoded URL-safe; registry writes use mode 0600 in a private mode-0700 directory. Renderer creates private files (0600).
- Metadata checks are not a substitute for physically verifying the server location and actual VPN path.
- A subscription URL does **not** automatically switch VPN clients; v2RayTun behavior must be validated.
- A subscription service alone does not replace an unavailable RU-IN; until a replacement is live, existing connections will fail.
- Next: publish-only Ansible role for a dedicated, separately hosted subscription endpoint; atomic deployment/revocation; 3x-ui user synchronization via supported interface; integration tests in v2RayTun and simulated RU-IP replacement.
