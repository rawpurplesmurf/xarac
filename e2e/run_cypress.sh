#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PORT="${XARAC_E2E_PORT:-8198}"
BASE_URL="http://127.0.0.1:${PORT}"

# Resolve Python interpreter that has xarac dependencies installed
if [ -n "${XARAC_PYTHON:-}" ] && [ -x "${XARAC_PYTHON}" ]; then
    PYTHON_BIN="${XARAC_PYTHON}"
elif [ -x "${REPO_ROOT}/.venv/bin/python" ]; then
    PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
else
    PYTHON_BIN="$(command -v python3)"
fi

# Resolve Cypress binary (local e2e/node_modules, sibling workspace, or npx)
if [ -x "${SCRIPT_DIR}/node_modules/.bin/cypress" ]; then
    CYPRESS_BIN="${SCRIPT_DIR}/node_modules/.bin/cypress"
elif [ -x "${REPO_ROOT}/../grid-buster/services/ui/node_modules/.bin/cypress" ]; then
    CYPRESS_BIN="${REPO_ROOT}/../grid-buster/services/ui/node_modules/.bin/cypress"
elif command -v cypress >/dev/null 2>&1; then
    CYPRESS_BIN="$(command -v cypress)"
else
    echo "ERROR: Cypress binary not found. Install in e2e/ with 'npm --prefix e2e install'." >&2
    exit 1
fi

TMP_DATA_DIR="$(mktemp -d -t xarac-cypress-XXXXXX)"
SERVER_LOG="${TMP_DATA_DIR}/uvicorn.log"
SERVER_PID=""

cleanup() {
    if [ -n "${SERVER_PID}" ] && kill -0 "${SERVER_PID}" 2>/dev/null; then
        kill "${SERVER_PID}" 2>/dev/null || true
        wait "${SERVER_PID}" 2>/dev/null || true
    fi
    rm -rf "${TMP_DATA_DIR}"
}
trap cleanup EXIT

echo "» Starting isolated XarAC demo server on ${BASE_URL} (data: ${TMP_DATA_DIR})..."
PYTHONPATH="${REPO_ROOT}/src" "${PYTHON_BIN}" "${SCRIPT_DIR}/seed_demo_server.py" \
    --host 127.0.0.1 --port "${PORT}" --data-dir "${TMP_DATA_DIR}" >"${SERVER_LOG}" 2>&1 &
SERVER_PID=$!

# Wait for /healthz readiness (max 15s)
for _ in $(seq 1 75); do
    if curl -fsS "${BASE_URL}/healthz" >/dev/null 2>&1; then
        break
    fi
    sleep 0.2
done

if ! curl -fsS "${BASE_URL}/healthz" >/dev/null 2>&1; then
    echo "ERROR: Isolated XarAC server failed to start:" >&2
    cat "${SERVER_LOG}" >&2
    exit 1
fi

echo "» Running Cypress E2E suite with MP4 video recordings enabled..."
cd "${SCRIPT_DIR}"
XARAC_BASE_URL="${BASE_URL}" "${CYPRESS_BIN}" run --config "baseUrl=${BASE_URL},video=true"

echo "» Cypress video recordings written to:"
ls -lh "${SCRIPT_DIR}/cypress/videos/"*.mp4 2>/dev/null || true
