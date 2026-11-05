#!/usr/bin/with-contenv bashio
export FINANZ_DB=/data/finanzen.db
export FINANZ_HOST=0.0.0.0
export FINANZ_PORT=5055
export FINANZ_UPDATE_DIR=/data/code
# Per Upload eingespielte Version (/data/code) nutzen, solange sie nicht älter ist als die mitgelieferte
BUNDLED=$(cat /app/VERSION 2>/dev/null || echo 0)
OVER=$(cat /data/code/VERSION 2>/dev/null || echo 0)
if [ -f /data/code/app.py ] && [ "$(printf '%s\n%s\n' "$BUNDLED" "$OVER" | sort -V | tail -1)" = "$OVER" ]; then
  bashio::log.info "Finanz-App ${OVER} (per Upload) startet auf Port 5055"
  exec python3 /data/code/app.py
fi
bashio::log.info "Finanz-App ${BUNDLED} startet auf Port 5055"
exec python3 /app/app.py
