# VPN subscriptions: local web dashboard / Локальная панель подписок

The dashboard runs on **your own Windows/WSL computer**, not on a VPS.
It reuses vpnctl's private registry, validated VLESS rendering and existing
Ansible publication playbook. No cloud dashboard or new listening public port.

## Start on WSL Ubuntu

From the repository root, after activating the existing virtual environment:

\`\`\`bash
python3 -m tools.subscription_ui \
  --inventory inventory/local.yml \
  --publish-host test_vps \
  --base-url https://sub-test.aksellpllus.com
\`\`\`

Open \`http://127.0.0.1:18766/\` in a Windows browser (if not opened automatically).
Stop with \`Ctrl+C\` in Ubuntu. If the browser cannot reach WSL's localhost,
consult Windows WSL localhost-forwarding configuration; never bind this panel
to \`0.0.0.0\` or forward it to a public interface.

## User interface

- **Add user:** Supply a name and **the UUID of an already provisioned
  Xray user**. Leaving the UUID blank creates a new local UUID but does
  not provision it on the actual VPN server.
- **Show link:** Reveal a private \`https://.../s/<token>\` URL; never share
  the token in public logs, screenshots or GitHub.
- **Enable/disable or rotate:** Changes the local registry. These changes
  take effect on the live HTTPS site only **after a new bundle is published**.
  Rotating a token revokes the previous subscription URL on publication.
- **Build bundle:** Produces a new immutable private \`vless-plain\` bundle
  in \`private/subscriptions-ui/ui-...\` and runs the publisher validator.
- **Publish:** Select the new bundle, type \`PUBLISH\`, and click to invoke
  the existing Ansible playbook. Publication atomically replaces the full
  subscription set for the configured host, including disabled/rotated users.
  It does **not** change Xray or create new VPN clients.

**Safety:** Binds only to 127.0.0.1. Uses an in-memory CSRF token, Origin and
Host checks, no request logging, no secret URLs in page links. Local server is
single user only; never expose through reverse proxies, remote desktops, LAN
port forwarding or public interfaces. Prefer a trusted operator workstation.
If no \`--inventory\` and \`--publish-host\` are given, the publication control
is disabled. Credentials and payloads remain under the Git-ignored \`private/\`.
The browser does not continuously monitor servers and cannot automatically
repair VPN connections.

To test without enabling publication, omit \`--inventory\` and \`--publish-host\`.
