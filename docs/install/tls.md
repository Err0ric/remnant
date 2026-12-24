# HTTPS and certificates

| Bind address | Protocol |
|---|---|
| `127.0.0.1`, `::1`, `localhost` | Plain HTTP (local use only) |
| Anything else, including `0.0.0.0` in Docker | HTTPS, always |

There is no setting that serves plain HTTP on a network address.

## Default: generated self-signed certificate

On first start off loopback the server creates `data/tls/server.crt` and `data/tls/server.key` (mode 0600) and reuses them on every restart. The startup output prints the certificate's SHA-256 fingerprint:

```
Remnant listening on https://0.0.0.0:8080
Self-signed certificate: /srv/data/tls/server.crt
Verify in your browser: SHA-256 6A:3C:CD:...:D3:08
```

Compare it with the fingerprint your browser shows before accepting the warning. The certificate covers `localhost`, `127.0.0.1`, `::1`, and the machine's hostname. Add the names analysts actually type:

```
APP__SERVER__PUBLIC_NAMES=siem.corp.example,192.0.2.10
```

Names are only read when the certificate is created. To regenerate, stop the server, delete `data/tls/`, and start it again.

## Bring your own certificate

Use a certificate from your internal CA so browsers and the CLI trust it without warnings.

```yaml
# config/app.yaml
server:
  host: 0.0.0.0
  tls_cert: /srv/config/tls/siem.crt   # PEM, full chain
  tls_key: /srv/config/tls/siem.key    # PEM, readable only by the service account
```

Both must be set. If either file is missing the server refuses to start.

## Behind a reverse proxy

Run the proxy on the same host and bind the app to loopback, so the hop between them never leaves the machine:

```
APP__SERVER__HOST=127.0.0.1
```

```nginx
server {
    listen 443 ssl;
    server_name siem.corp.example;
    ssl_certificate     /etc/ssl/siem.crt;
    ssl_certificate_key /etc/ssl/siem.key;
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 120s;   # longer than the 30 s query timeout
    }
}
```

### First setup through a proxy

With no accounts the app lets nobody in, also on loopback: behind the proxy every request comes from `127.0.0.1`, so the app cannot tell the network from you. The first administrator is created with the one-time setup link. Two ways to open it:

- Set the public name and the public URL **before the first start** (Docker: `APP_PUBLIC_NAME` and `APP_PUBLIC_URL`; systemd: `APP__SERVER__PUBLIC_NAMES=siem.corp.example` and `APP__SERVER__PUBLIC_URL=https://siem.corp.example`), and the link in the server log goes through the proxy. Both are needed: the app answers only to names it has been told, so with the URL alone the link ends in "bad host".
- Or leave the proxy out of it and open the link through an SSH tunnel to the server. On your own computer:

```bash
ssh -L 8080:127.0.0.1:8080 alice@siem.corp.example
```

Then, on the server, print a fresh link (it works once and expires in 30 minutes):

```bash
# systemd install
sudo -u remnant sh -c 'set -a; . /etc/remnant/remnant.env; set +a; cd /var/lib/remnant && exec /opt/remnant/backend/.venv/bin/app-admin "$@"' app-admin setup-link
# Docker
docker compose exec app app-admin setup-link
```

On an install bound to loopback the link is `http://127.0.0.1:8080/setup#...`: open it in the browser on your own computer, and the tunnel carries it to the server. Create the account, close the tunnel, and sign in at the public address. A Docker install listens on the network, so its link names the server (`https://<name>:8080/setup#...`) and opens without a tunnel from any computer that reaches that port.

Set `trusted_proxies` as well (see [Trusted proxies](#trusted-proxies-each-persons-own-address) below), so the limit on wrong setup links and wrong passwords counts each person's own address instead of the proxy's. A valid setup link always works, even when wrong ones from the same address have reached the limit.

### Proxy on a different host (SSL offload on an existing nginx)

Docker installs always serve HTTPS inside the container, so a proxy on another host re-encrypts to the app instead of sending plain HTTP. Users see the proxy's certificate; the app's self-signed certificate is only used on the hop between them.

```nginx
location / {
    proxy_pass https://192.0.2.20:8080;   # the app's address
    proxy_ssl_verify off;                 # self-signed backend; or proxy_ssl_trusted_certificate with data/tls/server.crt
    proxy_set_header Host $host;
}
```

```
APP_BIND=0.0.0.0
APP_PUBLIC_NAME=siem.corp.example
APP_PUBLIC_URL=https://siem.corp.example
```

The UI makes ordinary requests, plus server-sent event streams: **Live** on Logs (`/api/search/live`, ADR-0036) and the **Live** page (`/api/live/stream`, ADR-0059). Keep `proxy_read_timeout` above the 30 second query timeout for ordinary requests. For Live:

- The server sends `X-Accel-Buffering: no` and `Cache-Control: no-cache`, which nginx honors; if your proxy ignores them, turn buffering off for that path.
- A stream lasts up to the live time limit (Settings, default 30 minutes). A proxy read timeout shorter than that ends a quiet stream early; the page then shows it stopped and offers Resume. The server sends a keep-alive line every 2 seconds, so a read timeout of 60 seconds or more is enough.

```nginx
location /api/search/live {
    proxy_pass http://127.0.0.1:8080;
    proxy_buffering off;
    proxy_read_timeout 120s;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

Give `/api/live/stream` the same block if your proxy needs one. It has no time limit: it runs while the Live page is on screen.

Caddy streams `text/event-stream` responses without buffering by default; no change is needed.

**Many Live pages in one browser.** The app itself speaks HTTP/1.1, where a browser keeps about 6 connections to one site, shared by all its windows. Each Live page on screen holds one, and each Live search on Logs holds one until it is paused or stopped, also in a background tab. A Live page in the background holds none. With 6 held in one browser its other pages would wait, so one person can have 5 open, Live pages and Live searches together, over all their browsers and command lines (`server.live_per_user`; at most 2 of them Live searches). To have more, serve HTTP/2 between the browser and the proxy, which shares one connection, then raise `server.live_per_user` (not tested yet with this app): `listen 443 ssl http2;` in nginx (`http2 on;` from 1.25.1); Caddy uses it by default.

**A computer that drops off the network.** On Linux, Docker included, the app gives up a live view whose computer has not answered for a minute, so the person's place is free again; a quiet one is never cut. Behind a proxy the app sees only the proxy's connection, so the proxy decides how soon it notices.

Allow port 8080 on the app's host only from the proxy nodes. `APP_PUBLIC_URL` must be the address users type, because the setup link, alert links, and the SSO return address are built from it. The generated certificate is valid for 825 days; to renew it, stop the app, delete `data/tls/`, and start it again.

### Trusted proxies: each person's own address

Behind a proxy every request comes from the proxy, so the audit log would show the proxy's address for every sign-in, and a few wrong passwords from anyone would lock everyone out for five minutes. List the proxy in `server.trusted_proxies` (Compose: `TRUSTED_PROXIES`; systemd: `APP__SERVER__TRUSTED_PROXIES`), as IPs or CIDRs, comma separated:

```
TRUSTED_PROXIES=192.0.2.10,192.0.2.11,192.0.2.20
```

- Only a request whose TCP peer is in the list has its `X-Forwarded-For` read. It is read from the right, and the first address that is not a listed proxy is the client.
- For an HA pair, list the node addresses: traffic reaches the app from a node, not from the VIP. Listing the VIP too does no harm.
- List proxies only, never a client subnet: anything listed can set the client address. `0.0.0.0/0` and `::/0` are refused.
- The startup log names the list: `Trusted proxies: 192.0.2.10, 192.0.2.11, 192.0.2.20`, or `none (forwarded headers ignored)`. Request log lines show `client` (the person) and `peer` (the proxy).
- The proxy must send the header: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` as in the examples above.

### Forward-auth proxies (Authelia, oauth2-proxy, and similar)

A forward-auth proxy can sit in front of the browser pages: people pass its login first, then the app's own sign-in. Clients that authenticate with a token cannot follow a login redirect, so their paths need a bypass rule in the proxy. The app still checks its own token on every one of them.

| Client | Paths (from the app's routers) | Token the app checks |
|---|---|---|
| OpenTelemetry senders (Claude Code telemetry, the Claude hooks plugin, the endpoint agent, the MCP inventory script) | `/api/otlp/v1/logs`, `/api/otlp/v1/metrics` | Per-source ingest token |
| MCP clients (Claude Desktop, Claude Code) | `/api/mcp` | Per-user MCP token |
| The `remnant` CLI and TUI | Any path under `/api/` | Per-user API token (`Authorization: Bearer`); browser cookies are not accepted with it |
| Monitoring | `/api/health` | None; returns status only |

For the CLI, either bypass `/api/` when the request carries an `Authorization` header (if your proxy can match headers), or point the CLI at the app's own address and allow that in the firewall. Authelia example for the first two rows:

```yaml
access_control:
  rules:
    - domain: siem.example.internal
      resources: ['^/api/otlp/v1/(logs|metrics)$', '^/api/mcp$', '^/api/health$']
      policy: bypass
    - domain: siem.example.internal
      policy: two_factor
```

#### Invite, reset, and setup links behind forward-auth

These links carry their one-time code after `#` (`https://siem.example.internal/account#...`, `/setup#...`). Browsers never send that part to a server, so the code stays out of proxy and SSO access logs. The catch: when the proxy sends the browser to its login and back, the part after `#` is dropped, and the person lands on the page without the code.

- The page then says: "This link lost its code during sign-in. Open the invite link again now that you're signed in." Opening the same link a second time works, because the proxy session now exists and no redirect happens.
- Nothing is spent by that visit. A link is used up only when a password is set or a single sign-on link finishes; a page load without the code, a wrong code, a too-short password, or an abandoned sign-in leaves it valid.
- Copy message on the Users page puts this note in the text you send with the link.
- Do not work around it by moving the code into the query string or bypassing `/account` and `/setup` in the proxy for convenience: the query string lands in every access log on the path, and the bypass would expose those pages without the proxy's login.

With forward-auth and the app's own sign-in through the same Authelia (see [sso-authelia.md](sso-authelia.md)), the second sign-in is one click.
