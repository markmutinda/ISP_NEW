#!/usr/bin/env bash
# Renews the *.netily.co.ke wildcard cert (if needed), reloads nginx, and installs
# a certbot deploy hook so future renewals reach nginx automatically.
#
# Why this exists: the cert is issued on the HOST with certbot + the DigitalOcean
# DNS plugin and nginx reads it via the /etc/letsencrypt bind mount. Nothing ever
# told nginx to reload after a renewal, so it kept serving the old cert from memory
# until it expired (Cloudflare then shows error 526). The netily_certbot container
# can't help: it writes to a separate volume and has no DNS plugin for wildcards.
#
# Run on the VPS as root:  bash scripts/fix-ssl-cert.sh
set -euo pipefail

CERT_NAME="netily.co.ke"
LIVE="/etc/letsencrypt/live/${CERT_NAME}/fullchain.pem"
NGINX="netily_nginx"
HOOK="/etc/letsencrypt/renewal-hooks/deploy/reload-netily-nginx.sh"

expiry() { openssl x509 -enddate -noout | cut -d= -f2; }
served() { echo | openssl s_client -connect 127.0.0.1:443 -servername "$CERT_NAME" 2>/dev/null | expiry; }

echo "== Before"
echo "  On disk : $(expiry < "$LIVE")"
echo "  Served  : $(served)"

# 1. Renew only if the cert on disk expires within 30 days
if ! openssl x509 -checkend $((30*24*3600)) -noout < "$LIVE" >/dev/null; then
  echo "== Renewing ${CERT_NAME} (DNS-01 via DigitalOcean)"
  certbot renew --cert-name "$CERT_NAME" --force-renewal
else
  echo "== Cert on disk is still valid; nginx just needs a reload"
fi

# 2. Install the reload hook (certbot runs it after every successful renewal)
mkdir -p "$(dirname "$HOOK")"
cat > "$HOOK" <<EOF
#!/bin/sh
docker exec ${NGINX} nginx -t && docker exec ${NGINX} nginx -s reload
EOF
chmod +x "$HOOK"
echo "== Installed deploy hook: $HOOK"

# 3. Reload nginx now
docker exec "$NGINX" nginx -t
docker exec "$NGINX" nginx -s reload
sleep 2

echo "== After"
echo "  On disk : $(expiry < "$LIVE")"
echo "  Served  : $(served)"

# 4. Confirm automatic renewal is scheduled
if systemctl list-timers 2>/dev/null | grep -q certbot; then
  echo "== certbot.timer is active (renewal is automatic)"
elif crontab -l 2>/dev/null | grep -q "certbot renew"; then
  echo "== certbot renew is in root's crontab (renewal is automatic)"
else
  echo "!! No certbot timer or cron found. Add one:"
  echo "   (crontab -l 2>/dev/null; echo '0 3 * * * certbot renew --quiet') | crontab -"
fi
