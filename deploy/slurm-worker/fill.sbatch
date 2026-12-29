#!/bin/bash
# Rebuild and embed collections in one batch job, then exit (README.md, docs/spec.md 10.4).
#   sbatch -p <gpu queue> fill.sbatch test/gpu-trial [more collections]
#SBATCH --job-name=pgr-fill
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=16G
#SBATCH --time=04:00:00
#SBATCH --output=pgr-fill-%j.log
set -euo pipefail
umask 077

[ $# -gt 0 ] || { echo "usage: sbatch fill.sbatch COLLECTION..." >&2; exit 2; }
: "${PGR_DIR:?the directory prepared in README.md}"
source "$PGR_DIR/worker.env"  # PG_RETRIEVE_URL, PG_RETRIEVE_TOKEN, MODEL, REVISION, SERVED_NAME
export PG_RETRIEVE_URL PG_RETRIEVE_TOKEN
CONTAINER=${CONTAINER:-singularity}
# The host's paths may not exist in the containers, which have certificates of their own.
unset SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE
export VLLM_NO_USAGE_STATS=1 DO_NOT_TRACK=1  # vLLM reports usage to its makers by default

work=$(mktemp -d)
server=
cleanup() {  # on every way out: no server is left on the GPU
  if [ -n "$server" ]; then kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true; fi
  rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 143' TERM INT

# Other jobs may share the node: a port of our own, local only, with a key.
port=$((20000 + ${SLURM_JOB_ID:-$$} % 20000))
key=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
export PG_RETRIEVE_EMBED_URL="http://127.0.0.1:$port/v1" PG_RETRIEVE_EMBED_KEY="$key"

VLLM_API_KEY="$key" HF_HOME=/cache/huggingface HF_HUB_OFFLINE=1 "$CONTAINER" exec --nv \
  --home "$work:/work" --bind "$PGR_DIR/cache:/cache" "$PGR_DIR/vllm.sif" \
  vllm serve "$MODEL" --revision "$REVISION" --served-model-name "$SERVED_NAME" \
  --runner pooling --dtype float32 --max-model-len "${MAX_TOKENS:-2048}" \
  --host 127.0.0.1 --port "$port" &
server=$!

for ((i = 0; ; i++)); do
  curl -fsS -m 5 -o /dev/null "http://127.0.0.1:$port/health" 2>/dev/null && break
  kill -0 "$server" 2>/dev/null || { echo "the model server stopped" >&2; exit 1; }
  [ "$i" -lt "${START_TRIES:-120}" ] || { echo "the model server did not start" >&2; exit 1; }
  sleep 5
done

pgr() { "$CONTAINER" exec --home "$work:/work" "$PGR_DIR/pg-retrieve.sif" pg-retrieve "$@"; }

for collection in "$@"; do
  echo "== $collection"
  pgr embed-check "$collection"  # vectors must match the service's before anything changes
  # Removes only what the new settings invalidate; does nothing when it is up to date, so
  # a resubmitted job goes on with the documents that are left.
  printf 'header = "Authorization: Bearer %s"\n' "$PG_RETRIEVE_TOKEN" |
    curl -fsS -m 300 -K - -H 'Content-Type: application/json' -d '{"fill": "none"}' \
      "${PG_RETRIEVE_URL%/}/v1/collections/$collection/index:rebuild"
  echo
  pgr fill "$collection" --jobs "${JOBS:-8}" --concurrency "${CONCURRENCY:-16}"
done
echo "all collections done"
