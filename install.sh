#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Riproduttore MP3 via QR code: installazione / aggiornamento su Debian/Ubuntu
#
#   sudo bash install.sh              installa o aggiorna (rilanciabile senza danni)
#   sudo bash install.sh --password   cambia la password dell'area di gestione
#
# Variabili opzionali:  DOMAIN=altro.dominio.it  PORT=8090  sudo -E bash install.sh
# ---------------------------------------------------------------------------
set -euo pipefail

DOMAIN="${DOMAIN:-mp3.sa-robotics.com}"
PORT="${PORT:-8090}"
SITE_NAME="${SITE_NAME:-SA Robotics}"
APP_USER=mp3player
APP_DIR=/opt/mp3player
DATA_DIR=/var/lib/mp3player
AUDIO_DIR=$DATA_DIR/audio
ENV_FILE=/etc/mp3player.env
SERVICE=mp3player
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

c_ok()   { printf '\033[32m✔ %s\033[0m\n' "$*"; }
c_info() { printf '\033[36m▸ %s\033[0m\n' "$*"; }
c_warn() { printf '\033[33m! %s\033[0m\n' "$*"; }
die()    { printf '\033[31m✘ %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Esegui come root:  sudo bash install.sh"
command -v apt-get >/dev/null || die "Questo script supporta solo Debian/Ubuntu (apt)."
[ -f "$SRC_DIR/app.py" ] || die "app.py non trovato accanto a install.sh"

# --- password ---------------------------------------------------------------
ask_password_hash() {
  local p1 p2
  while true; do
    read -r -s -p "Password per l'area di gestione (min 8 caratteri): " p1; echo >&2
    read -r -s -p "Ripeti la password: " p2; echo >&2
    if [ "$p1" != "$p2" ]; then c_warn "Le password non coincidono, riprova." >&2; continue; fi
    if [ "${#p1}" -lt 8 ]; then c_warn "Troppo corta, riprova." >&2; continue; fi
    break
  done
  printf '%s' "$p1" | python3 "$APP_DIR/app.py" --hash-password
}

if [ "${1:-}" = "--password" ]; then
  [ -f "$ENV_FILE" ] || die "$ENV_FILE non esiste: esegui prima l'installazione."
  HASH="$(ask_password_hash)"
  sed -i "s|^ADMIN_PASSWORD_HASH=.*|ADMIN_PASSWORD_HASH=$HASH|" "$ENV_FILE"
  systemctl restart "$SERVICE"
  c_ok "Password aggiornata (le sessioni aperte sono state chiuse)."
  exit 0
fi

# --- web server presente? -----------------------------------------------------
[ -d /usr/local/psa ] && die "Rilevato Plesk: configura il proxy da Plesk invece di usare questo script (vedi README)."

if systemctl is-active --quiet apache2 2>/dev/null; then
  WEB=apache
elif command -v nginx >/dev/null || ! ss -ltn 2>/dev/null | grep -qE ':80\s'; then
  WEB=nginx
else
  die "La porta 80 è occupata da un servizio diverso da nginx/apache: controlla con  ss -ltnp | grep :80"
fi
c_info "Dominio: $DOMAIN   ·   Web server: $WEB"

# --- pacchetti ------------------------------------------------------------------
c_info "Installo i pacchetti necessari…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
PKGS="python3 python3-venv curl certbot"
if [ "$WEB" = nginx ]; then PKGS="$PKGS nginx python3-certbot-nginx"; else PKGS="$PKGS python3-certbot-apache"; fi
# shellcheck disable=SC2086
apt-get install -y -qq $PKGS >/dev/null
c_ok "Pacchetti installati"

# --- utente, cartelle, file -------------------------------------------------
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR" "$AUDIO_DIR"
install -m 644 "$SRC_DIR/app.py" "$APP_DIR/app.py"
if compgen -G "$SRC_DIR/audio/*.mp3" >/dev/null; then
  cp -n "$SRC_DIR"/audio/*.mp3 "$AUDIO_DIR"/ || true
  c_ok "Copiati gli mp3 presenti nella cartella audio/"
fi
chown -R "$APP_USER:$APP_USER" "$DATA_DIR"
chmod 750 "$DATA_DIR"

if [ ! -x "$APP_DIR/venv/bin/python" ]; then
  python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install -q --upgrade pip qrcode
c_ok "Applicazione installata in $APP_DIR"

# --- configurazione -----------------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
  HASH="$(ask_password_hash)"
  SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  cat > "$ENV_FILE" <<EOF
HOST=127.0.0.1
PORT=$PORT
MP3_DIR=$AUDIO_DIR
SITE_NAME=$SITE_NAME
PUBLIC_URL=https://$DOMAIN
MAX_UPLOAD_MB=100
SESSION_HOURS=12
SECRET_KEY=$SECRET
ADMIN_PASSWORD_HASH=$HASH
EOF
  c_ok "Configurazione creata in $ENV_FILE"
else
  c_ok "Configurazione esistente mantenuta ($ENV_FILE)"
fi
chown root:"$APP_USER" "$ENV_FILE"
chmod 640 "$ENV_FILE"

# --- servizio systemd -----------------------------------------------------------
cat > /etc/systemd/system/$SERVICE.service <<EOF
[Unit]
Description=Riproduttore MP3 via QR code
After=network.target

[Service]
Type=simple
User=$APP_USER
Group=$APP_USER
EnvironmentFile=$ENV_FILE
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/app.py
Restart=on-failure
RestartSec=3
MemoryMax=128M
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q "$SERVICE"
systemctl restart "$SERVICE"

for _ in $(seq 1 10); do
  curl -fs "http://127.0.0.1:$PORT/health" >/dev/null && break
  sleep 1
done
curl -fs "http://127.0.0.1:$PORT/health" >/dev/null \
  || die "Il servizio non risponde. Controlla:  journalctl -u $SERVICE -n 50"
c_ok "Servizio $SERVICE attivo sulla porta $PORT"

# --- reverse proxy (scritto solo la prima volta, per non perdere l'HTTPS di certbot) ---
if [ "$WEB" = nginx ]; then
  # sites-available solo se nginx.conf include davvero sites-enabled, altrimenti conf.d
  if [ -d /etc/nginx/sites-available ] && grep -qE '^\s*include\s+/etc/nginx/sites-enabled' /etc/nginx/nginx.conf; then
    CONF=/etc/nginx/sites-available/$SERVICE
    LINK=/etc/nginx/sites-enabled/$SERVICE
  else
    CONF=/etc/nginx/conf.d/$SERVICE.conf
    LINK=""
  fi
  if [ ! -f "$CONF" ]; then
    cat > "$CONF" <<'EOF'
server {
    listen 80;
    listen [::]:80;
    server_name __DOMAIN__;

    client_max_body_size 110m;

    location / {
        proxy_pass http://127.0.0.1:__PORT__;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }
}
EOF
    sed -i "s|__DOMAIN__|$DOMAIN|; s|__PORT__|$PORT|" "$CONF"
    [ -n "$LINK" ] && ln -sf "$CONF" "$LINK"
    c_ok "Configurazione nginx creata ($CONF)"
  else
    c_ok "Configurazione nginx esistente mantenuta"
  fi
  nginx -t -q || die "Errore nella configurazione di nginx (nginx -t)"
  systemctl enable -q nginx
  systemctl reload nginx || systemctl start nginx
else
  CONF=/etc/apache2/sites-available/$SERVICE.conf
  a2enmod -q proxy proxy_http headers >/dev/null
  if [ ! -f "$CONF" ]; then
    cat > "$CONF" <<'EOF'
<VirtualHost *:80>
    ServerName __DOMAIN__
    ProxyPreserveHost On
    ProxyTimeout 300
    RequestHeader set X-Forwarded-Proto expr=%{REQUEST_SCHEME}
    ProxyPass / http://127.0.0.1:__PORT__/
    ProxyPassReverse / http://127.0.0.1:__PORT__/
</VirtualHost>
EOF
    sed -i "s|__DOMAIN__|$DOMAIN|; s|__PORT__|$PORT|g" "$CONF"
    a2ensite -q "$SERVICE" >/dev/null
    c_ok "Configurazione apache creata ($CONF)"
  else
    c_ok "Configurazione apache esistente mantenuta"
  fi
  apache2ctl -t 2>/dev/null || die "Errore nella configurazione di apache (apache2ctl -t)"
  systemctl reload apache2
fi

# --- firewall -------------------------------------------------------------------
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null && ufw allow 443/tcp >/dev/null
  c_ok "Firewall: aperte le porte 80 e 443"
fi

# --- HTTPS ------------------------------------------------------------------------
if [ -d "/etc/letsencrypt/live/$DOMAIN" ]; then
  c_ok "Certificato HTTPS già presente"
elif ! getent hosts "$DOMAIN" >/dev/null; then
  c_warn "Il dominio $DOMAIN non risolve ancora: crea il record DNS A verso l'IP della VPS"
  c_warn "poi attiva l'HTTPS con:  certbot --$WEB -d $DOMAIN --redirect"
else
  read -r -p "Email per gli avvisi di scadenza del certificato HTTPS (Let's Encrypt): " EMAIL
  if certbot --"$WEB" -d "$DOMAIN" --redirect --agree-tos -m "$EMAIL" -n; then
    c_ok "HTTPS attivo"
  else
    c_warn "Certbot non è riuscito. Verifica il DNS e riprova:  certbot --$WEB -d $DOMAIN --redirect"
  fi
fi

echo
c_ok "Fatto!"
echo "   Gestione:  https://$DOMAIN/gestione"
echo "   Audio in:  $AUDIO_DIR"
echo "   Log:       journalctl -u $SERVICE -f"
