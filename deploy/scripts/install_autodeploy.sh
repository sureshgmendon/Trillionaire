#!/usr/bin/env bash
# ==============================================================================
# Idempotent installer for trillionaire-autodeploy.service on AWS Ubuntu VPS
# Usage: sudo bash deploy/scripts/install_autodeploy.sh
# ==============================================================================
set -euo pipefail

REPO_DIR="${TRILLIONAIRE_REPO_DIR:-/home/ubuntu/Trillionaire}"
SERVICE_SRC="${REPO_DIR}/deploy/trillionaire-autodeploy.service"
SERVICE_DST="/etc/systemd/system/trillionaire-autodeploy.service"

if [[ ! -f "$SERVICE_SRC" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
  SERVICE_SRC="${REPO_DIR}/deploy/trillionaire-autodeploy.service"
fi

chmod +x "${REPO_DIR}/scripts/auto_deploy_watcher.sh"
cp "$SERVICE_SRC" "$SERVICE_DST"
sed -i "s|/home/ubuntu/Trillionaire|${REPO_DIR}|g" "$SERVICE_DST"

systemctl daemon-reload
systemctl enable trillionaire-autodeploy.service
systemctl restart trillionaire-autodeploy.service
systemctl status trillionaire-autodeploy.service --no-pager || true
