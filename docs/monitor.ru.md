# vpnctl monitor — read-only MVP

This experimental command probes **publicly addressable endpoints** from the
machine running vpnctl. It does not SSH into hosts, change services, restart
Xray, modify subscriptions, or inspect user traffic.

1. Copy `examples/monitor.example.json` into a **local untracked** file and
   replace the example DNS names with your actual public domains.
2. Choose `tcp` for a simple socket check, `tls` for a certificate-validated
   TLS handshake, or `https` for the public `/healthz` endpoint expecting 204.
   If HTTPS is served behind an SNI router on port 443, probe port 443, not
   the server's loopback port 9443.
3. Run once:

```bash
python3 vpnctl.py monitor --config private/monitor.json
python3 vpnctl.py monitor --config private/monitor.json --json
```

Results: `healthy` if all configured probes succeed, `degraded` otherwise.
Individual results are `healthy`, `failed` (TLS / HTTP mismatch) or
`unreachable` (connection / DNS / timeout). Exit code is 0 for healthy,
1 for degraded, 2 for invalid/unreadable configuration.

**Limits:** This is a single snapshot, not a scheduler, alerting system or
proof of end-to-end VPN health. TCP success alone does not prove Xray works.
Host-specific services on loopback require additional authorized probes.
Do not place subscription tokens, UUIDs, credentials or /s/ URLs in the
monitor config. No automatic repair/failover is enabled.
