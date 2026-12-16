#!/usr/bin/env bash
# Foreground Docker launcher for XarAC designed for PM2 or systemd management.
# Runs `docker run --rm` in the foreground (never `-d`) and traps SIGINT/SIGTERM
# to run `docker stop -t 10`, preventing orphaned containers holding xara sockets.
set -euo pipefail

CONTAINER_NAME="${CONTAINER_NAME:-xarac}"
XARAC_IMAGE="${XARAC_IMAGE:-xarac:latest}"
XARAC_DATA_DIR="${XARAC_DATA_DIR:-${HOME}/xarac/data}"
XARAC_CERTS_DIR="${XARAC_CERTS_DIR:-}"
DOCKER_USER="${DOCKER_USER:-}"
XARAC_DOCKER_NETWORK="${XARAC_DOCKER_NETWORK:-host}"
XARAC_AUTO_PULL="${XARAC_AUTO_PULL:-false}"
XARAC_MEMORY_LIMIT="${XARAC_MEMORY_LIMIT:-512m}"
XARAC_CPU_LIMIT="${XARAC_CPU_LIMIT:-1.0}"
WEB_HOST="${WEB_HOST:-0.0.0.0}"
WEB_PORT="${WEB_PORT:-8080}"

mkdir -p "${XARAC_DATA_DIR}"

if [[ "${XARAC_AUTO_PULL}" == "true" ]]; then
    echo "[run-xarac-docker] Pulling image '${XARAC_IMAGE}'..."
    if ! docker pull "${XARAC_IMAGE}"; then
        echo "[run-xarac-docker] WARNING: docker pull failed; falling back to local cached image." >&2
    fi
fi

# Clear any stale container with the same name before starting
docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true

DOCKER_ARGS=(
    --rm
    --name "${CONTAINER_NAME}"
    --network "${XARAC_DOCKER_NETWORK}"
    --read-only
    --tmpfs "/tmp:rw,noexec,nosuid,size=64m"
    --cap-drop=ALL
    --security-opt=no-new-privileges:true
    --memory "${XARAC_MEMORY_LIMIT}"
    --cpus "${XARAC_CPU_LIMIT}"
    --log-driver json-file
    --log-opt max-size=10m
    --log-opt max-file=3
    -v "${XARAC_DATA_DIR}:/data"
    -e "XARAC_DATA_DIR=/data"
    -e "WEB_HOST=${WEB_HOST}"
    -e "WEB_PORT=${WEB_PORT}"
    -e "HOME=/tmp"
)

if [[ "${XARAC_DOCKER_NETWORK}" != "host" ]]; then
    DOCKER_ARGS+=(
        -p "${WEB_PORT}:${WEB_PORT}"
        --add-host "host.docker.internal:host-gateway"
    )
fi

if [[ -n "${DOCKER_USER}" ]]; then
    DOCKER_ARGS+=(--user "${DOCKER_USER}")
fi

if [[ -n "${XARAC_CERTS_DIR}" && -d "${XARAC_CERTS_DIR}" ]]; then
    DOCKER_ARGS+=(-v "${XARAC_CERTS_DIR}:/certs:ro")
fi

PASSTHROUGH_VARS=(
    XARAC_CALLSIGN
    XARAC_FULL_CALLSIGN
    XARAC_LOCATOR
    XARAC_NAME
    XARAC_QTH
    XARAC_EMAIL
    XARAC_RIG
    XARAC_POWER
    XARAC_ANTENNA
    XARAC_AGE
    XARAC_PROFESSION
    XARAC_HOBBIES
    XARAC_TLS_ENABLED
    XARAC_TLS_CERTFILE
    XARAC_TLS_KEYFILE
    XARAC_HEALTHCHECK_CAFILE
    XARAC_HEALTHCHECK_SCHEME
    RIGCTLD_HOST
    RIGCTLD_PORT
    RIGCTLD_INIT_ON_STARTUP
    RIGCTLD_DEFAULT_MODE
    RIGCTLD_DEFAULT_PASSBAND_HZ
    RIGCTLD_DEFAULT_CF_HZ
    RIGCTLD_PTT_ENABLED
    XARA_HOST
    XARA_CONTROL_PORT
    XARA_DATA_PORT
    XARA_KISS_PORT
    GRID_BUSTER_URL
    GRID_BUSTER_RADIO_PORT
    GRID_BUSTER_LOG_ENABLED
    GRID_BUSTER_AUTO_LOG_ON_DISCONNECT
    GRID_BUSTER_VERIFY_SSL
    GRID_BUSTER_INTERLOCK_ENABLED
    GRID_BUSTER_INTERLOCK_FAIL_CLOSED
    GRID_BUSTER_INTERLOCK_LEASE_TTL_SEC
    EMAIL_GATEWAY_ENABLED
    SMTP_HOST
    SMTP_PORT
    SMTP_FROM
    SMTP_USE_TLS
    AI_GATEWAY_ENABLED
    AI_GATEWAY_URL
    AI_MODEL_NAME
    AI_MAX_RESPONSE_CHARS
    AI_GATEWAY_VERIFY_SSL
    CARTO_API_KEY
    XARAC_DB_BACKEND
    XARAC_DB_CONFIG_OVERRIDE
    XARAC_MYSQL_HOST
    XARAC_MYSQL_PORT
    XARAC_MYSQL_DATABASE
    XARAC_MYSQL_PREFIX
    XARAC_MYSQL_USER
    XARAC_MYSQL_PASSWORD
    XARAC_MYSQL_SSL
)

for var_name in "${PASSTHROUGH_VARS[@]}"; do
    if [[ -n "${!var_name+x}" ]]; then
        DOCKER_ARGS+=(-e "${var_name}=${!var_name}")
    fi
done

CHILD_PID=""
CONTAINER_STARTED=false
STOPPING=0

shutdown_container() {
    if [[ "${STOPPING}" -eq 1 ]]; then
        return
    fi
    STOPPING=1
    echo "[run-xarac-docker] Stop signal received; gracefully stopping '${CONTAINER_NAME}'..."
    if [[ "${CONTAINER_STARTED}" == "true" ]]; then
        # Wait briefly if docker is still registering the container name, then stop cleanly.
        for _ in {1..5}; do
            if docker inspect "${CONTAINER_NAME}" >/dev/null 2>&1; then
                docker stop -t 10 "${CONTAINER_NAME}" >/dev/null 2>&1 || true
                return
            fi
            sleep 0.2
        done
    fi
    if [[ -n "${CHILD_PID}" ]] && kill -0 "${CHILD_PID}" 2>/dev/null; then
        kill -TERM "${CHILD_PID}" 2>/dev/null || true
    fi
}

trap shutdown_container INT TERM

echo "[run-xarac-docker] Starting '${CONTAINER_NAME}' (${XARAC_IMAGE}) on ${WEB_HOST}:${WEB_PORT}..."
docker run "${DOCKER_ARGS[@]}" "${XARAC_IMAGE}" &
CHILD_PID=$!
CONTAINER_STARTED=true

exit_code=0
while kill -0 "${CHILD_PID}" 2>/dev/null; do
    if wait "${CHILD_PID}"; then
        exit_code=0
    else
        exit_code=$?
    fi
    if [[ "${STOPPING}" -eq 1 ]]; then
        wait "${CHILD_PID}" 2>/dev/null || true
        exit 0
    fi
done
exit "${exit_code}"
