# CityLinc Voice Agent — AlmaLinux 8.10 Production Deployment Guide

This guide deploys the **4-Worker Uvicorn Cluster + Redis 7 + Nginx TLS Reverse Proxy** stack on **AlmaLinux 8.10 (`el8`)**.

---

## 1. Prerequisites on AlmaLinux 8.10 VPS

Run as `root`:

```bash
dnf -y update
dnf -y install dnf-plugins-core epel-release git curl

# Install Docker CE + Docker Compose v2 plugin
dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
dnf -y install docker-ce docker-ce-cli containerd.io docker-compose-plugin
systemctl enable --now docker

# Install Nginx + Certbot (Let's Encrypt SSL)
dnf -y install nginx certbot python3-certbot-nginx
systemctl enable --now nginx
```

---

## 2. Firewall & SELinux Configuration (Mandatory on AlmaLinux 8)

AlmaLinux 8 enables `firewalld` and `SELinux` (`Enforcing`) by default. Without `httpd_can_network_connect`, Nginx returns `502 Bad Gateway` when proxying to `127.0.0.1:8000`.

```bash
# Allow HTTP (80) & HTTPS (443)
firewall-cmd --permanent --add-service=http
firewall-cmd --permanent --add-service=https
firewall-cmd --reload

# Allow Nginx to connect upstream to Docker localhost port 8000
setsebool -P httpd_can_network_connect 1
```

---

## 3. Deploy Application Code & Configure Secrets

```bash
mkdir -p /opt/citylinc
cd /opt/citylinc
# Clone or upload your repository into /opt/citylinc/calling_agent_vinu
cd /opt/citylinc/calling_agent_vinu

cp .env.production.example .env.production
chmod 600 .env.production
```

Generate strong production secrets (`>= 32` chars for JWT):

```bash
echo "ADMIN_JWT_SECRET=$(openssl rand -hex 32)"
echo "POLICY_ADMIN_API_KEY=$(openssl rand -hex 24)"
echo "REDIS_PASSWORD=$(openssl rand -hex 24)"
```

Edit `.env.production` and set:
- `ALLOWED_ORIGINS=https://<your-domain>`
- `ALLOWED_HOSTS=<your-domain>,127.0.0.1,localhost`
- `ADMIN_JWT_SECRET`, `POLICY_ADMIN_API_KEY`, `REDIS_PASSWORD`
- `ADMIN_BOOTSTRAP_PASSWORD` (strong initial password, >= 12 chars)
- `DATABASE_URL` (Supabase / PostgreSQL connection URL)
- `SARVAM_API_KEY`, `GEMINI_API_KEY` (optional), `EXOTEL_*`
- `MAX_CONNECTED_CALLS_PER_DAY=3`

---

## 4. Configure Reverse Proxy + Issue SSL Certificate

Option A (Standalone AlmaLinux 8 Nginx): follow steps below.
Option B (**Apache / cPanel EasyApache 4 VPS**, e.g. `callingagent.sarafoodsnsk.com`):
- Ensure required modules are loaded (`httpd -M | grep -E 'proxy_module|proxy_http|proxy_wstunnel|rewrite|headers|ssl'`):
  - `mod_proxy`
  - `mod_proxy_http`
  - `mod_proxy_wstunnel`
  - `mod_rewrite`
  - `mod_headers`
  - `mod_ssl`
- Verify SELinux allows Apache to proxy upstream to Docker loopback `127.0.0.1:8000`:
  ```bash
  getsebool httpd_can_network_connect
  setsebool -P httpd_can_network_connect 1
  ```
- Apply the VirtualHost directives in [`deploy/apache/citylinc.conf.example`](apache/citylinc.conf.example) via cPanel Custom VirtualHost Includes (`std` / `ssl`), ensuring:
  - `ProxyPreserveHost On` (required by FastAPI `TrustedHostMiddleware`)
  - `RequestHeader set X-Forwarded-Proto "https"` and `RequestHeader set X-Forwarded-Port "443"` (with `ADMIN_TRUSTED_PROXY_IPS=127.0.0.1,172.16.0.0/12`)
  - WebSocket upgrade rules (`mod_proxy_wstunnel` -> `ws://127.0.0.1:8000/...`) for `/ws/` and `/api/telephony/exotel/stream` placed **before** general `ProxyPass /`
  - `ProxyTimeout 300` and `TimeOut 300` so long Exotel/VoiceLink calls do not drop mid-stream

### Nginx Option (Standalone AlmaLinux 8):

Point your domain DNS (`A` record) to your VPS public IP first, then bootstrap HTTP-only Nginx so Certbot can issue your TLS certificate cleanly:

```bash
cat > /etc/nginx/conf.d/citylinc.conf <<'EOF'
server {
    listen 80;
    listen [::]:80;
    server_name YOUR_REAL_DOMAIN;
    location /.well-known/acme-challenge/ { root /var/www/html; }
    location / { proxy_pass http://127.0.0.1:8000; }
}
EOF

nginx -t && systemctl reload nginx
certbot --nginx -d YOUR_REAL_DOMAIN --non-interactive --agree-tos -m admin@YOUR_REAL_DOMAIN

# Now install full production WebSocket/SSL Nginx config
cp deploy/nginx/citylinc.conf /etc/nginx/conf.d/citylinc.conf
sed -i 's/voice.yourdomain.com/YOUR_REAL_DOMAIN/g' /etc/nginx/conf.d/citylinc.conf
nginx -t && systemctl reload nginx
```

---

## 5. Build & Start 4-Worker Production Cluster + Redis

```bash
cd /opt/citylinc/calling_agent_vinu
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build
```

Verify containers and logs:

```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs -f --tail=100 citylinc-backend
```

Expected log confirmation:
- `4` Uvicorn worker processes started (`--workers 4`)
- `[Startup Verified] Clustered Worker ... ready. Subscription confirmed...` (Redis Pub/Sub active)
- `Max 3 calls/day (IST), 180s max duration`

---

## 6. Post-Deploy Verification & Security Lock-Down

1. Health check via HTTPS:
   ```bash
   curl -fsS https://YOUR_REAL_DOMAIN/health
   ```
2. Admin Console UI:
   Open `https://YOUR_REAL_DOMAIN/admin` in browser and sign in.
3. After confirming Admin user exists in DB, harden `.env.production`:
   - Set `ADMIN_BOOTSTRAP_ENABLED=false`
   - Restart backend cleanly:
     ```bash
     docker compose --env-file .env.production -f docker-compose.prod.yml up -d citylinc-backend
     ```
4. Exotel Stream URL:
   Configure Exotel Voicebot applet / stream URL to:
   `wss://YOUR_REAL_DOMAIN/api/telephony/exotel/stream` (or handshake endpoint `https://YOUR_REAL_DOMAIN/api/telephony/exotel/stream`).
