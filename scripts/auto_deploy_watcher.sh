#!/usr/bin/env bash
# ==============================================================================
# TRILLIONAIRE ALGO ENGINE - ZERO-SSH INSTANT AUTO-DEPLOY WATCHER
# Polls origin/main every 15s (regardless of market hours — active positions,
# orders, realized PnL & Zerodha tokens persist cleanly across restarts).
# Usage:
#   ./scripts/auto_deploy_watcher.sh            # Continuous 15s daemon loop
#   ./scripts/auto_deploy_watcher.sh --once     # Single check-and-deploy pass
# ==============================================================================

set -euo pipefail

export TZ="Asia/Kolkata"
POLL_INTERVAL="${TRILLIONAIRE_AUTODEPLOY_INTERVAL:-15}"
TARGET_USER="${TRILLIONAIRE_HOST_USER:-ubuntu}"
COMPOSE_FILE="${TRILLIONAIRE_COMPOSE_FILE:-deploy/docker-compose.prod.yml}"
NGINX_CONTAINER="${TRILLIONAIRE_NGINX_CONTAINER:-trillionaire-nginx}"
LOCK_FILE="${TRILLIONAIRE_AUTODEPLOY_LOCK:-/tmp/trillionaire-autodeploy.lock}"
RUN_ONCE=false

if [[ "${1:-}" == "--once" ]]; then
  RUN_ONCE=true
fi

# Resolve repository directory (default ~/Trillionaire, fallback to script parent / /opt/trillionaire)
resolve_repo_dir() {
  if [[ -n "${TRILLIONAIRE_REPO_DIR:-}" && -d "${TRILLIONAIRE_REPO_DIR}/.git" ]]; then
    printf "%s" "$TRILLIONAIRE_REPO_DIR"
    return 0
  fi
  if [[ -d "$HOME/Trillionaire/.git" ]]; then
    printf "%s" "$HOME/Trillionaire"
    return 0
  fi
  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local parent_dir
  parent_dir="$(cd "$script_dir/.." && pwd)"
  if [[ -d "$parent_dir/.git" ]]; then
    printf "%s" "$parent_dir"
    return 0
  fi
  if [[ -d "/opt/trillionaire/.git" ]]; then
    printf "%s" "/opt/trillionaire"
    return 0
  fi
  printf "%s" "$HOME/Trillionaire"
}

REPO_DIR="$(resolve_repo_dir)"
LOG_DIR="${REPO_DIR}/logs"
LOG_FILE="${LOG_DIR}/autodeploy.log"

mkdir -p "$LOG_DIR"
touch "$LOG_FILE" 2>/dev/null || true

log_event() {
  local level="$1"
  shift
  local msg="$*"
  local ts
  ts="$(date '+%Y-%m-%d %H:%M:%S %Z')"
  printf "%s | %-5s | %s\n" "$ts" "$level" "$msg" | tee -a "$LOG_FILE" >/dev/null 2>&1 || \
    printf "%s | %-5s | %s\n" "$ts" "$level" "$msg"
}

# Enforce single-instance lock cleanly when flock is available
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    log_event "WARN" "Another auto_deploy_watcher instance holds lock $LOCK_FILE; exiting."
    exit 0
  fi
fi

fix_host_permissions() {
  mkdir -p "${REPO_DIR}/logs" \
           "${REPO_DIR}/research_lab/artifacts" \
           "${REPO_DIR}/research_lab/data_store" \
           "${REPO_DIR}/research_lab/deep_stock_lab" \
           "${REPO_DIR}/sentinel/artifacts" 2>/dev/null || true

  if id -u "$TARGET_USER" >/dev/null 2>&1; then
    sudo chown -R "${TARGET_USER}:${TARGET_USER}" \
      "${REPO_DIR}/logs" \
      "${REPO_DIR}/research_lab" \
      "${REPO_DIR}/sentinel" 2>/dev/null || \
      chown -R "${TARGET_USER}:${TARGET_USER}" \
        "${REPO_DIR}/logs" \
        "${REPO_DIR}/research_lab" \
        "${REPO_DIR}/sentinel" 2>/dev/null || true
  fi

  sudo chmod -R a+rwX \
    "${REPO_DIR}/logs" \
    "${REPO_DIR}/research_lab" \
    "${REPO_DIR}/sentinel" 2>/dev/null || \
    chmod -R a+rwX \
      "${REPO_DIR}/logs" \
      "${REPO_DIR}/research_lab" \
      "${REPO_DIR}/sentinel" 2>/dev/null || true
}

check_and_deploy_once() {
  if [[ ! -d "${REPO_DIR}/.git" ]]; then
    log_event "ERROR" "Git repository not found at ${REPO_DIR}"
    return 1
  fi

  cd "$REPO_DIR"

  # Ensure runtime directories have clean ownership and reset tracked runtime artifacts before fetch/pull
  fix_host_permissions
  git checkout -- logs/ research_lab/ sentinel/ 2>/dev/null || true

  if ! git fetch origin main --quiet 2>/dev/null; then
    log_event "WARN" "git fetch origin main failed cleanly; retrying next cycle."
    return 0
  fi

  local local_head remote_head
  local_head="$(git rev-parse HEAD 2>/dev/null || echo "")"
  remote_head="$(git rev-parse origin/main 2>/dev/null || echo "")"

  if [[ -z "$local_head" || -z "$remote_head" ]]; then
    log_event "WARN" "Unable to resolve HEAD or origin/main SHA."
    return 0
  fi

  if [[ "$local_head" == "$remote_head" ]]; then
    return 0
  fi

  local local_short remote_short
  local_short="$(git rev-parse --short "$local_head")"
  remote_short="$(git rev-parse --short "$remote_head")"
  log_event "INFO" "New commit detected on origin/main (${local_short} -> ${remote_short}). Starting idempotent auto-deploy..."

  # Fix permissions before resetting local working tree
  fix_host_permissions

  if ! git checkout -- logs/ research_lab/ sentinel/ 2>/dev/null || true; then
    true
  fi
  if ! git checkout -- . ; then
    log_event "ERROR" "git checkout -- . failed during auto-deploy to ${remote_short}"
    return 1
  fi

  if ! git pull --ff-only origin main ; then
    log_event "ERROR" "git pull --ff-only origin main failed during auto-deploy to ${remote_short}"
    return 1
  fi

  # Ensure watcher and deploy scripts remain executable after pull
  chmod +x "${REPO_DIR}/scripts/"*.sh "${REPO_DIR}/deploy/"*.sh "${REPO_DIR}/deploy/scripts/"*.sh 2>/dev/null || true

  local deployed_short
  deployed_short="$(git rev-parse --short HEAD)"
  log_event "INFO" "Pulled commit ${deployed_short}; rebuilding and restarting production Docker containers..."

  local compose_out=""
  if compose_out="$(sudo docker compose -f "${REPO_DIR}/${COMPOSE_FILE}" up -d --build 2>&1)"; then
    if sudo docker restart "${NGINX_CONTAINER}"; then
      fix_host_permissions
      log_event "INFO" "AUTO-DEPLOY SUCCESS | Commit=${deployed_short} | Branch=main | Nginx=${NGINX_CONTAINER}"
    else
      log_event "ERROR" "AUTO-DEPLOY FAILED during nginx restart (${NGINX_CONTAINER}) | Target=${deployed_short}"
      return 1
    fi
  else
    log_event "ERROR" "AUTO-DEPLOY FAILED during docker compose up -d --build | Target=${deployed_short} (last 20 lines below):"
    printf "%s\n" "$compose_out" | tail -n 20 | while IFS= read -r err_line; do
      log_event "ERROR" "  ${err_line}"
    done
    return 1
  fi
}

cleanup() {
  log_event "INFO" "Auto-deploy watcher stopping gracefully."
  exit 0
}

trap cleanup SIGINT SIGTERM

log_event "INFO" "Auto-deploy watcher armed | Repo=${REPO_DIR} | Interval=${POLL_INTERVAL}s | TargetUser=${TARGET_USER}"

if [[ "$RUN_ONCE" == "true" ]]; then
  check_and_deploy_once
  exit $?
fi

while true; do
  check_and_deploy_once || true
  sleep "$POLL_INTERVAL"
done
