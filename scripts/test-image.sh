#!/usr/bin/env bash
# Smoke test of the service image (docs/spec.md 16.6).
#
#   scripts/test-image.sh <image>
#
# Needs PGR_TEST_DSN (scripts/test-db.sh start). Runs the image as OpenShift would: an
# arbitrary UID in group 0, a read-only root filesystem, the host network.
set -euo pipefail

IMAGE=${1:?usage: $0 <image>}
ENGINE=${CONTAINER_ENGINE:-$(command -v podman || command -v docker)}
PORT=${PGR_TEST_IMAGE_PORT:-18080}
NAME=pgr-test-image-$$
: "${PGR_TEST_DSN:?PGR_TEST_DSN is not set; run scripts/test-db.sh start}"

fail() {
    echo "FAIL: $*" >&2
    "$ENGINE" logs "$NAME" 2>&1 | tail -40 >&2 || true
    "$ENGINE" rm -f "$NAME" >/dev/null 2>&1 || true
    exit 1
}

# the libpq variables from the DSN (key=value pairs)
PGENV=()
for pair in $PGR_TEST_DSN; do
    key=${pair%%=*} value=${pair#*=}
    case $key in
    host) PGENV+=(-e "PGHOST=$value") ;;
    port) PGENV+=(-e "PGPORT=$value") ;;
    user) PGENV+=(-e "PGUSER=$value") ;;
    password) PGENV+=(-e "PGPASSWORD=$value") ;;
    dbname) PGENV+=(-e "PGDATABASE=$value") ;;
    sslmode) PGENV+=(-e "PGSSLMODE=$value") ;;
    esac
done

# rootless podman on a host that maps one UID (lxplus) can only run as the caller's
# own UID: map it onto the UID the container uses
OWN=() UID_ARGS=(--user 12345:0)
if [[ $(basename "$ENGINE") == podman ]] && [[ $(id -u) != 0 ]]; then
    OWN=(--userns=keep-id:uid=10001,gid=0)
    UID_ARGS=(--userns=keep-id:uid=12345,gid=0 --user 12345:0)
fi

echo "1. the CLI runs"
"$ENGINE" run --rm "${OWN[@]}" "$IMAGE" --help >/dev/null || fail "pg-retrieve --help"

echo "2. the default user is not root"
uid=$("$ENGINE" run --rm "${OWN[@]}" --entrypoint id "$IMAGE" -u)
[[ $uid != 0 ]] || fail "runs as root"

echo "3. SSL_CERT_FILE names a file"
"$ENGINE" run --rm "${OWN[@]}" --entrypoint sh "$IMAGE" -c 'test -s "$SSL_CERT_FILE"' ||
    fail "SSL_CERT_FILE is missing"

echo "4. the service starts under UID 12345, read-only, and gets ready"
"$ENGINE" run -d --name "$NAME" --network host --read-only "${UID_ARGS[@]}" \
    "${PGENV[@]}" \
    -e PGR_SERVER__PORT="$PORT" \
    -e PGR_DATABASE__SCHEMA="smoke_$$" \
    "$IMAGE" >/dev/null || fail "container did not start"
url=http://127.0.0.1:$PORT
for _ in $(seq 1 60); do
    if curl -fsS "$url/health" >/dev/null 2>&1; then break; fi
    sleep 1
done
curl -fsS "$url/health" >/dev/null || fail "/health"
for _ in $(seq 1 30); do
    if curl -fsS "$url/ready" >/dev/null 2>&1; then break; fi
    sleep 1
done
curl -fsS "$url/ready" >/dev/null || fail "/ready: $(curl -sS "$url/ready" || true)"
curl -fsS "$url/v1/openapi.json" | grep -q '"/v1/search"' || fail "/v1/openapi.json"

"$ENGINE" rm -f "$NAME" >/dev/null
echo "image $IMAGE passed"
