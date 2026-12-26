#!/bin/bash
# Download the images and the model for fill.sbatch in a CPU job (README.md).
#   sbatch -p <cpu queue> --export=ALL,PGR_DIR="$PGR_DIR" prepare.sbatch <service version>
# What is already there is kept, so the same command goes on after an error.
#SBATCH --job-name=pgr-prepare
#SBATCH --cpus-per-task=8
#SBATCH --mem=32G
#SBATCH --time=02:00:00
#SBATCH --output=pgr-prepare-%j.log
set -euo pipefail
umask 077

[ $# -eq 1 ] || { echo "usage: sbatch prepare.sbatch VERSION" >&2; exit 2; }
version=$1
: "${PGR_DIR:?the directory prepared in README.md}"
source "$PGR_DIR/worker.env"  # MODEL, REVISION and CONTAINER
: "${MODEL:?set in worker.env}" "${REVISION:?set in worker.env}"
CONTAINER=${CONTAINER:-singularity}
cd "$PGR_DIR"
mkdir -p cache tmp
export SINGULARITY_TMPDIR="$PGR_DIR/tmp" SINGULARITY_CACHEDIR="$PGR_DIR/tmp"
export APPTAINER_TMPDIR="$PGR_DIR/tmp" APPTAINER_CACHEDIR="$PGR_DIR/tmp"
# The host's paths may not exist in the containers, which have certificates of their own.
unset SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE

pull() {  # under another name first: an interrupted pull leaves no image that looks complete
  rm -f "$1.part"
  "$CONTAINER" pull "$1.part" "docker://$2"
  mv "$1.part" "$1"
}

client_version() {
  "$CONTAINER" exec pg-retrieve.sif \
    python -c 'from importlib.metadata import version; print(version("pg-retrieve"))'
}

echo "== $(date -Is) $(hostname)"
[ -s vllm.sif ] || pull vllm.sif "vllm/vllm-openai:${VLLM_VERSION:-v0.35.0}"
have=''
[ ! -s pg-retrieve.sif ] || have=$(client_version || true)
[ "$have" = "$version" ] || pull pg-retrieve.sif "ghcr.io/mbi-ai-dev/pg-retrieve:$version"
echo "== $(date -Is) images ready"

if [ -s hf-token ]; then  # for a gated model; removed once the model is here
  HF_TOKEN=$(tr -d '[:space:]' <hf-token)
  export HF_TOKEN
fi
HF_HOME=/cache/huggingface "$CONTAINER" exec --bind "$PGR_DIR/cache:/cache" vllm.sif \
  hf download "$MODEL" --revision "$REVISION"
rm -f hf-token
echo "== $(date -Is) model ready"

echo "pg-retrieve $(client_version)"
du -shL vllm.sif pg-retrieve.sif cache
echo "== $(date -Is) done"
