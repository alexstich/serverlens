# Access from cloud MCP clients (HTTP)

The recommended way to use ServerLens is SSH + stdio: no open ports, no tokens. A cloud client (claude.ai, Claude Code on the web) cannot open an SSH connection, so for it ServerLens speaks **MCP Streamable HTTP**.

```
cloud client ──HTTPS + Bearer token──▶ nginx ──▶ 127.0.0.1:9600/mcp (ServerLens)
```

ServerLens itself still listens on localhost only. TLS and the public address belong to the reverse proxy.

Run it as a **separate service with its own config**. The endpoint is on the internet, so give it a narrower whitelist than the one you use over SSH.

## 1. Config

`/etc/serverlens/config-cloud.yaml` (`root:serverlens`, `640`):

```yaml
server:
  host: "127.0.0.1"
  port: 9600
  transport: "http"

auth:
  tokens:
    - hash: "$argon2id$..."      # serverlens token generate
      expires: "2026-06-25"
  max_failed_attempts: 0         # no lockout, see below

audit:
  enabled: true
  path: "/var/log/serverlens/audit-cloud.log"

logs:
  sources:
    - name: "app"
      path: "/var/log/app"
      type: "directory"
      pattern: "*.log"
      mask_fields: ["email", "text"]        # JSON logs: hide by key, at any depth
      redact:                               # any logs: same rules as for configs
        - pattern: '[\w.+-]+@[\w-]+(?:\.[\w-]+)+'
          replacement: "[EMAIL]"
```

- `max_failed_attempts: 0` turns off the per-IP lockout. All users of a cloud client share its outbound IPs, so with a lockout a stranger's wrong token would lock you out. Tokens are 256-bit random values; limit the request rate in nginx instead. ServerLens prints a warning at startup while the lockout is off.
- `mask_fields` and `redact` apply to log sources only. The systemd journal has its own: if you enable `journal`, repeat the rules in that section (`journal.mask_fields`, `journal.redact`). Without them the journal is served as is.
- Changing tokens requires a restart (`systemctl restart serverlens-cloud`): `reload` re-reads the whitelist, not the tokens.
- Do not add the `serverlens` user to the `docker` group for this service: that group is equivalent to root. Without it `system_docker` reports that Docker is not available.

## 2. Service

```bash
sudo cp etc/serverlens-cloud.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now serverlens-cloud
```

## 3. nginx

```nginx
limit_req_zone $binary_remote_addr zone=serverlens:1m rate=5r/s;

server {
    listen 443 ssl;
    server_name lens.example.com;
    # ssl_certificate ...; ssl_certificate_key ...;

    location = /mcp {
        # Outbound addresses of your MCP client. A second barrier, not a replacement for the token.
        # allow 203.0.113.0/24;
        # deny all;

        limit_req zone=serverlens burst=20 nodelay;
        client_max_body_size 1m;
        proxy_pass http://127.0.0.1:9600;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_read_timeout 60s;
    }
    location / { return 404; }
}
```

`X-Real-IP` is what the audit log and the rate limiter see as the client address.

## 4. Check

```bash
curl -s https://lens.example.com/mcp -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Without a token the answer is `401`.
