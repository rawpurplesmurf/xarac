#!/usr/bin/env bash
# Safe image update helper for a PM2-managed XarAC Docker container.
# Verifies the station is DISCONNECTED (not in an active QSO, TX, or ALE scan),
# pulls the target container image, restarts the PM2 process, and verifies health.
set -euo pipefail

PM2_NAME="${PM2_NAME:-xarac}"
CONTAINER_NAME="${CONTAINER_NAME:-${PM2_NAME}}"
XARAC_IMAGE="${XARAC_IMAGE:-xarac:latest}"
WEB_PORT="${WEB_PORT:-8080}"
XARAC_SCHEME="${XARAC_SCHEME:-https}"
XARAC_CA_CERT="${XARAC_CA_CERT:-}"
FORCE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --name)
            PM2_NAME="$2"
            CONTAINER_NAME="$2"
            shift 2
            ;;
        --image)
            XARAC_IMAGE="$2"
            shift 2
            ;;
        --port)
            WEB_PORT="$2"
            shift 2
            ;;
        --scheme)
            XARAC_SCHEME="$2"
            shift 2
            ;;
        --ca-cert)
            XARAC_CA_CERT="$2"
            shift 2
            ;;
        --force)
            FORCE=1
            shift
            ;;
        *)
            echo "Usage: $0 [--name <pm2-name>] [--image <image:tag>] [--port <port>] [--scheme http|https] [--ca-cert <path>] [--force]" >&2
            exit 1
            ;;
    esac
done

check_station_idle() {
    python3 - "${XARAC_SCHEME}" "${WEB_PORT}" "${XARAC_CA_CERT}" <<'PY'
import http.client
import json
import ssl
import sys

scheme, port_str, ca_cert = sys.argv[1], sys.argv[2], sys.argv[3]
port = int(port_str)
conn = None
try:
    if scheme == "https":
        ctx = ssl.create_default_context(cafile=ca_cert if ca_cert else None)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=4, context=ctx)
    else:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    conn.request("GET", "/api/status")
    resp = conn.getresponse()
    if resp.status != 200:
        print(f"WARN: /api/status returned HTTP {resp.status}")
        sys.exit(0)
    data = json.loads(resp.read().decode("utf-8"))
except ssl.SSLCertVerificationError as exc:
    print(
        f"ERROR: TLS certificate verification failed against {scheme}://127.0.0.1:{port}/api/status ({exc}). "
        "Pass --ca-cert <path-to-ca.crt> or verify your local certificate.",
        file=sys.stderr,
    )
    sys.exit(3)
except (ConnectionRefusedError, TimeoutError, OSError) as exc:
    print(f"WARN: Could not reach /api/status ({exc}); assuming service is currently stopped.")
    sys.exit(0)
except Exception as exc:
    print(f"ERROR: Failed to parse /api/status response ({exc}). Re-run with --force to override.", file=sys.stderr)
    sys.exit(3)
finally:
    if conn is not None:
        conn.close()

modem = data.get("modem") or {}
sched = data.get("scheduler") or {}
link_state = str(modem.get("link_state") or "DISCONNECTED").upper()
ptt = bool(modem.get("ptt"))
ale_active = bool(sched.get("ale_active"))

if link_state != "DISCONNECTED" or ptt or ale_active:
    print(
        f"BUSY: Refusing restart while link_state={link_state}, ptt={ptt}, ale_active={ale_active}. "
        "Re-run with --force to override.",
        file=sys.stderr,
    )
    sys.exit(2)

print(f"OK: Station is idle (link_state={link_state}, ptt={ptt}, ale_active={ale_active}).")
PY
}

if [[ "${FORCE}" -eq 0 ]]; then
    check_station_idle
else
    echo "[update-xarac-docker] --force specified; skipping idle QSO check."
fi

OLD_ID="$(docker image inspect --format '{{.Id}}' "${XARAC_IMAGE}" 2>/dev/null || true)"
echo "[update-xarac-docker] Pulling ${XARAC_IMAGE}..."
docker pull "${XARAC_IMAGE}"
NEW_ID="$(docker image inspect --format '{{.Id}}' "${XARAC_IMAGE}" 2>/dev/null || true)"

if [[ -n "${OLD_ID}" && "${OLD_ID}" == "${NEW_ID}" ]]; then
    echo "[update-xarac-docker] Image digest unchanged (${NEW_ID:0:19}); restarting ${PM2_NAME} anyway to apply updates..."
else
    echo "[update-xarac-docker] Updated image digest: ${OLD_ID:0:19} -> ${NEW_ID:0:19}"
fi

if ! pm2 describe "${PM2_NAME}" >/dev/null 2>&1; then
    echo "[update-xarac-docker] ERROR: PM2 process '${PM2_NAME}' does not exist. Start it first with 'pm2 start'." >&2
    exit 1
fi

echo "[update-xarac-docker] Restarting PM2 process '${PM2_NAME}'..."
pm2 restart "${PM2_NAME}"

echo "[update-xarac-docker] Waiting for container '${CONTAINER_NAME}' to pass healthcheck..."
for _ in {1..20}; do
    if docker exec "${CONTAINER_NAME}" python3 -m xarac.healthcheck >/dev/null 2>&1; then
        echo "[update-xarac-docker] SUCCESS: '${CONTAINER_NAME}' is up and healthy."
        exit 0
    fi
    sleep 1
done

echo "[update-xarac-docker] ERROR: '${CONTAINER_NAME}' did not become healthy within 20 s." >&2
docker logs --tail 30 "${CONTAINER_NAME}" >&2 || true
exit 1
