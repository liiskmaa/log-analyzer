#!/usr/bin/env bash
# Provision log-analyzer on a single Linux host. Idempotent: safe to re-run.
# Run as root. Assumes PostgreSQL and (optionally) Ollama are already installed.
set -euo pipefail

APP_DIR=/opt/log-analyzer
CONF_DIR=/etc/log-analyzer
LOG_DIR=/var/log/log-analyzer
SERVICE_USER=logan
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo ">> Creating service user '${SERVICE_USER}'"
id -u "${SERVICE_USER}" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"

echo ">> Creating directories"
install -d -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${APP_DIR}" "${LOG_DIR}"
install -d "${CONF_DIR}"

echo ">> Syncing application code to ${APP_DIR}"
cp -r "${REPO_DIR}/src" "${REPO_DIR}/migrations" "${REPO_DIR}/pyproject.toml" "${REPO_DIR}/requirements.txt" "${APP_DIR}/"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_DIR}"

echo ">> Creating virtualenv and installing"
python3 -m venv "${APP_DIR}/.venv"
"${APP_DIR}/.venv/bin/pip" install --upgrade pip >/dev/null
"${APP_DIR}/.venv/bin/pip" install -e "${APP_DIR}" >/dev/null

if [[ ! -f "${CONF_DIR}/config.yml" ]]; then
  echo ">> Installing example config to ${CONF_DIR}/config.yml (EDIT THIS)"
  cp "${REPO_DIR}/config/config.example.yml" "${CONF_DIR}/config.yml"
  chown root:"${SERVICE_USER}" "${CONF_DIR}/config.yml"
  chmod 640 "${CONF_DIR}/config.yml"
else
  echo ">> Keeping existing ${CONF_DIR}/config.yml"
fi

echo ">> Installing Fluent Bit configs to ${CONF_DIR} (EDIT log paths)"
for f in fluent-bit.conf parsers.conf; do
  if [[ ! -f "${CONF_DIR}/${f}" ]]; then
    cp "${REPO_DIR}/deploy/${f}" "${CONF_DIR}/${f}"
  else
    echo "   keeping existing ${CONF_DIR}/${f}"
  fi
done
install -d -m 0750 /var/lib/fluent-bit

echo ">> Installing systemd units"
cp "${REPO_DIR}"/systemd/*.service "${REPO_DIR}"/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload

cat <<EOF

Setup complete. Next steps:
  1. Install Fluent Bit (https://docs.fluentbit.io/manual/installation) if not present.
  2. Edit ${CONF_DIR}/config.yml      (database DSN, Slack webhook, Ollama model).
     Edit ${CONF_DIR}/fluent-bit.conf (log paths, receiver host/port/token).
  3. Create the database + role (see README), then run migrations:
       sudo -u ${SERVICE_USER} ${APP_DIR}/.venv/bin/log-analyzer migrate
  4. Validate config + connectivity:
       sudo -u ${SERVICE_USER} ${APP_DIR}/.venv/bin/log-analyzer check
       /opt/fluent-bit/bin/fluent-bit --dry-run -c ${CONF_DIR}/fluent-bit.conf
  5. Enable services (survive reboot):
       systemctl enable --now log-analyzer-ingest.service   # HTTP receiver
       systemctl enable --now fluent-bit.service            # log shipper
       systemctl enable --now log-analyzer-aggregate.timer
       systemctl enable --now log-analyzer-analyze.timer
EOF
