#!/usr/bin/env bash
# Start local Postgres (if needed) + Investor API (localhost-bound, paper-safe).
set -euo pipefail

umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "${SCRIPT_DIR}/lib.sh"

require_repo
cd "${REPO_ROOT}"

[[ -f "${REPO_ROOT}/.env" ]] || die "missing .env — copy .env.example and configure before starting"
assert_not_live_unless_allowed

runtime="$(env_get LLM_RUNTIME | tr '[:upper:]' '[:lower:]')"
if [[ "${runtime}" == "local" || "${runtime}" == "ollama" || "${runtime}" == "embedded" ]]; then
  if ! curl -fsS -m 1 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    echo "warning: LLM_RUNTIME=${runtime} but Ollama is not reachable on :11434" >&2
    echo "  ./scripts/ensure_local_llm.sh" >&2
  fi
fi

# Only bind loopback by default so the ops API is not exposed on all interfaces.
if [[ "${INVESTOR_HOST}" != "127.0.0.1" && "${INVESTOR_HOST}" != "localhost" && "${INVESTOR_HOST}" != "::1" ]]; then
  if [[ "${INVESTOR_ALLOW_PUBLIC_BIND:-0}" != "1" ]]; then
    die "refusing non-loopback bind (${INVESTOR_HOST}). Set INVESTOR_ALLOW_PUBLIC_BIND=1 to override."
  fi
  echo "warning: binding to ${INVESTOR_HOST} (public bind override enabled)" >&2
fi

mkdir -p "${DATA_DIR}"
chmod 700 "${DATA_DIR}"

existing="$(read_pidfile 2>/dev/null || true)"
if [[ -n "${existing}" ]]; then
  if pid_is_our_uvicorn "${existing}"; then
    die "already running (pid ${existing}). Use scripts/stop.sh first."
  fi
  echo "warning: removing stale pid file (${existing})" >&2
  rm -f "${PID_FILE}"
fi

if lsof -nP -iTCP:"${INVESTOR_PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
  die "port ${INVESTOR_PORT} is already in use"
fi

ensure_local_db

UVICORN="$(venv_uvicorn)"

# Do not `source .env` — the app loads it. Avoid leaking secrets into the shell.
export LOG_FORMAT="${INVESTOR_LOG_FORMAT}"

# Exclusive lock to avoid two starters racing.
set -o noclobber
echo "$$" > "${PID_FILE}.starting" || die "another start is in progress"
set +o noclobber

cleanup_starting() {
  rm -f "${PID_FILE}.starting"
}
trap cleanup_starting EXIT

# Do not append uvicorn stdout to LOG_FILE — that pins an un-rotatable fd.
# The app writes LOG_FILE with RotatingFileHandler. Capture boot/import
# errors (pre-lifespan) in STDIO_LOG instead.
touch "${STDIO_LOG}" "${LOG_FILE}"
chmod 600 "${STDIO_LOG}" "${LOG_FILE}"

# Detach the session as well as stdio: nohup alone leaves the server in
# the starter's process group, which terminal/task cleanup can terminate.
APP_PID="$("${REPO_ROOT}/.venv/bin/python" - "${UVICORN}" "${UVICORN_APP}" \
  "${INVESTOR_HOST}" "${INVESTOR_PORT}" "${INVESTOR_RELOAD}" "${STDIO_LOG}" <<'PYTHON'
import subprocess
import sys

uvicorn, app, host, port, reload, log_path = sys.argv[1:]
command = [uvicorn, app, "--host", host, "--port", port]
if reload == "1":
    command.append("--reload")
with open(log_path, "ab") as log:
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
print(process.pid)
PYTHON
)"

# With --reload, the recorded PID is the reloader; still fine for stop verification.
echo "${APP_PID}" > "${PID_FILE}"
chmod 600 "${PID_FILE}"
rm -f "${PID_FILE}.starting"
trap - EXIT

# Brief readiness wait
for _ in $(seq 1 50); do
  if ! kill -0 "${APP_PID}" 2>/dev/null; then
    die "process exited during startup — see ${STDIO_LOG} and ${LOG_FILE}"
  fi
  if curl -fsS -m 1 "http://${INVESTOR_HOST}:${INVESTOR_PORT}/health" >/dev/null 2>&1; then
    echo "started pid ${APP_PID}"
    echo "  url   http://${INVESTOR_HOST}:${INVESTOR_PORT}/dashboard"
    echo "  log   ${LOG_FILE} (rotating)"
    echo "  stdio ${STDIO_LOG}"
    echo "  pid   ${PID_FILE}"
    if needs_local_db; then
      echo "  db    docker compose service 'db' (managed)"
    fi
    exit 0
  fi
  sleep 0.2
done

echo "warning: process is up but /health not ready yet — check ${STDIO_LOG} and ${LOG_FILE}" >&2
echo "started pid ${APP_PID}"
exit 0
