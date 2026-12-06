# CityLinc Voice Agent — AlmaLinux 8.10 + cPanel/Apache Production Deployment Guide

This guide deploys the **4-Worker Uvicorn Cluster + Redis 7 + Persistent SQLite** stack behind **cPanel-managed Apache (EasyApache 4)** on **AlmaLinux 8.10 (`el8`)**. Nginx must **not** be installed or used on this host.

---

## 1. Prerequisites on AlmaLinux 8.10 + cPanel VPS

Run as `root` (or verify existing packages before making changes):

```bash
# Confirm Docker Engine & Compose plugin are installed and active
docker --version
docker compose version
systemctl is-active docker

# Confirm target cPanel account owner for callingagent.sarafoodsnsk.com
/scripts/whoowns callingagent.sarafoodsnsk.com

# Confirm required Apache modules are loaded
httpd -M | grep -E 'proxy_module|proxy_http_module|proxy_wstunnel_module|rewrite_module|ssl_module|headers_module'
```

- **Required Apache modules:** `mod_proxy`, `mod_proxy_http`, `mod_proxy_wstunnel`, `mod_rewrite`, `mod_ssl`.
- **Recommended Apache module (`mod_headers`):** Required for `RequestHeader set X-Forwarded-Proto "https"` and `X-Forwarded-Port "443"`. If `headers_module` is absent from `httpd -M`, enable `ea-apache24-mod_headers` in EasyApache 4 (snippets guard `RequestHeader` with `<IfModule mod_headers.c>` so configtest remains safe).

---

## 2. Firewall & SELinux Configuration (Mandatory on AlmaLinux 8)

AlmaLinux 8 enables `firewalld` and `SELinux` (`Enforcing`) by default. Without `httpd_can_network_connect`, Apache returns `502 Bad Gateway` when proxying upstream to `127.0.0.1:8000`.

```bash
# Confirm HTTP (80) & HTTPS (443) are allowed (port 8000 stays loopback-only)
firewall-cmd --list-services
ss -tlnp | grep ':8000' || true

# Verify SELinux boolean allowing Apache to proxy to 127.0.0.1:8000
getsebool httpd_can_network_connect
# If off, enable persistently:
setsebool -P httpd_can_network_connect 1
```

---

## 3. Deploy Application Code & Configure `.env.production`

```bash
mkdir -p /opt/citylinc
cd /opt/citylinc
# Clone or upload your repository into /opt/citylinc/calling_agent_vinu
cd /opt/citylinc/calling_agent_vinu

cp .env.production.example .env.production
chmod 600 .env.production
```

Generate strong production secrets (`>= 32` chars for JWT; URL-safe characters only for `REDIS_PASSWORD`):

```bash
echo "ADMIN_JWT_SECRET=$(openssl rand -hex 32)"
echo "POLICY_ADMIN_API_KEY=$(openssl rand -hex 24)"
echo "REDIS_PASSWORD=$(openssl rand -hex 24)"
echo "VOICELINK_AUTH_TOKEN=$(openssl rand -hex 24)"
```

Edit `.env.production` and set:
- `ALLOWED_ORIGINS=https://callingagent.sarafoodsnsk.com`
- `ALLOWED_HOSTS=callingagent.sarafoodsnsk.com,127.0.0.1,localhost`
- `ADMIN_TRUSTED_PROXY_IPS=127.0.0.1` and `FORWARDED_ALLOW_IPS=127.0.0.1` *(after `up -d`, inspect the exact `<project>_citylinc-prod-net` gateway via `docker network inspect <net> --format '{{(index .IPAM.Config 0).Gateway}}'` and append `<gateway>/32` to `ADMIN_TRUSTED_PROXY_IPS` and `<gateway>` to `FORWARDED_ALLOW_IPS`; never use `*` or `172.16.0.0/12`)*
- `ADMIN_JWT_SECRET`, `POLICY_ADMIN_API_KEY`, `REDIS_PASSWORD`
- `ADMIN_BOOTSTRAP_ENABLED=true`, `ADMIN_BOOTSTRAP_PASSWORD` (strong initial password, >= 12 chars)
- `CALL_RECORDS_DB_PATH=/app/data/sqlite/call_records.db`
- `WEBHOOK_AUTH_REQUIRED=true`, `VOICELINK_AUTH_TOKEN`, `TELEPHONY_AUTH_TOKEN`
- `SARVAM_API_KEY`, `GEMINI_API_KEY` (optional), `DATABASE_URL` (optional best-effort PostgreSQL replication), `EXOTEL_*`
- `MAX_CONNECTED_CALLS_PER_DAY=3`

---

## 4. Build & Start 4-Worker Production Cluster + Redis

`docker-compose.prod.yml` enforces `${REDIS_PASSWORD:?...}` interpolation at parse time, so you **must** pass `--env-file .env.production` on every `docker compose` command:

```bash
cd /opt/citylinc/calling_agent_vinu

# Validate Compose syntax and interpolation cleanly before starting
docker compose --env-file .env.production -f docker-compose.prod.yml config --quiet

# Build Dockerfile.prod and start Redis + 4-worker backend (bound strictly to 127.0.0.1:8000)
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build
```

Verify containers, logs, and local loopback health before exposing via Apache:

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml ps
docker compose --env-file .env.production -f docker-compose.prod.yml logs --tail=100 citylinc-backend
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/health/dependencies
```

Expected confirmation:
- `4` Uvicorn worker processes started (`--workers 4`)
- `[Startup Verified] Clustered Worker ... ready. Subscription confirmed...`
- `sqlite_prod_data` mounted at `/app/data/sqlite` (`UID 1000`) and Redis `noeviction` healthy

---

## 5. Configure cPanel Apache Userdata Includes (HTTP + HTTPS)

> [!CAUTION]
> Never edit `/etc/apache2/conf/httpd.conf` directly and never put `<VirtualHost>`, `ServerName`, `SSLEngine`, `SSLCertificateFile`, or `SSLCertificateKeyFile` inside cPanel userdata include files. cPanel generates outer VirtualHosts and AutoSSL TLS certificates automatically.

Replace `<cpanel_user>` with the domain owner returned by `/scripts/whoowns callingagent.sarafoodsnsk.com`:

```bash
CPANEL_USER="<cpanel_user>"
DOMAIN="callingagent.sarafoodsnsk.com"

mkdir -p "/etc/apache2/conf.d/userdata/std/2_4/${CPANEL_USER}/${DOMAIN}"
mkdir -p "/etc/apache2/conf.d/userdata/ssl/2_4/${CPANEL_USER}/${DOMAIN}"

cp deploy/apache/std/callingagent.conf.example \
   "/etc/apache2/conf.d/userdata/std/2_4/${CPANEL_USER}/${DOMAIN}/callingagent.conf"
cp deploy/apache/ssl/callingagent.conf.example \
   "/etc/apache2/conf.d/userdata/ssl/2_4/${CPANEL_USER}/${DOMAIN}/callingagent.conf"
```

Validate, rebuild cPanel httpd configuration, and restart Apache safely:

```bash
/scripts/ensure_vhost_includes --user="${CPANEL_USER}"
/scripts/rebuildhttpdconf
apachectl configtest
/scripts/restartsrv_httpd
```

- Verify the include snippets require:
  - `ProxyPreserveHost On`
  - `<IfModule mod_headers.c>` guarding `RequestHeader set X-Forwarded-Proto "https"` and `RequestHeader set X-Forwarded-Port "443"` (enable `ea-apache24-mod_headers` in EasyApache 4 so HTTPS scheme headers reach Uvicorn)
  - `RewriteCond %{REQUEST_URI} !^/\.well-known/` (`std`) and `ProxyPass /.well-known !` (`ssl`) so AutoSSL / DCV renewals are never shadowed
  - `mod_proxy_wstunnel` + `RewriteEngine On` rules for `/api/telephony/exotel/stream` and `/ws/` (`ws://127.0.0.1:8000/...`) placed **before** `ProxyPass /`
  - `ProxyTimeout 300`, `TimeOut 300`, and `LimitRequestBody 15728640`

---

## 6. Post-Deploy Verification & Security Lock-Down

1. Health check via HTTPS:
   ```bash
   curl -fsS https://callingagent.sarafoodsnsk.com/health
   curl -fsS https://callingagent.sarafoodsnsk.com/health/dependencies
   ```
2. Admin Console UI:
   Open `https://callingagent.sarafoodsnsk.com/admin` in browser and sign in.
3. After confirming the initial admin user exists in persistent `/app/data/sqlite/call_records.db`, harden `.env.production`:
   - Set `ADMIN_BOOTSTRAP_ENABLED=false`
   - Optionally set `SQLITE_REQUIRE_EXISTING_DB=true`
   - Recreate backend cleanly (always passing `--env-file .env.production`):
     ```bash
     docker compose --env-file .env.production -f docker-compose.prod.yml up -d citylinc-backend
     ```
4. Exotel / VoiceLink Stream URL:
   Configure carrier WebSocket / stream endpoint to `wss://callingagent.sarafoodsnsk.com/api/telephony/exotel/stream`.
