# Embedding in a SLURM batch job

`fill.sbatch` rebuilds and embeds collections on a GPU cluster with SLURM and Singularity
(or Apptainer). The job starts vLLM, compares its vectors with the service's, rebuilds and
fills one collection after the other, and exits. An error or the time limit ends it too, and
a resubmitted job goes on with the documents that are left. Not yet run on a real cluster.

The job talks to the service over HTTPS only. It sends document text to no one else: vLLM
listens on localhost, with a key made for the job.

## Before

- The service and `pg-retrieve.sif` must have the same version.
- Compute nodes must reach the service. If it is limited to some networks, add the address
  the compute nodes use, which may differ from the login node's.
- The token needs `admin` on the collections, for the rebuild. Limit it to them, let it
  expire after a few days, and revoke it after the run.

## Prepare, on a login node

The images and the model are downloaded once, so that no GPU waits for them.

```sh
export PGR_DIR=/path/to/storage/pg-retrieve   # about 20 GB
mkdir -p "$PGR_DIR/cache" && cd "$PGR_DIR"
singularity pull vllm.sif docker://vllm/vllm-openai:v0.35.0
singularity pull pg-retrieve.sif docker://ghcr.io/mbi-ai-dev/pg-retrieve:<service version>
read -rs HF_TOKEN; export HF_TOKEN            # the model is gated on Hugging Face
HF_HOME=/cache/huggingface singularity exec --bind "$PGR_DIR/cache:/cache" vllm.sif \
  hf download google/embeddinggemma-300m --revision <revision of the index's model entry>
unset HF_TOKEN
```

`$PGR_DIR/worker.env`, readable by you only (`chmod 600`):

```sh
PG_RETRIEVE_URL=https://search.example.org    # with the path prefix, without /v1
PG_RETRIEVE_TOKEN=...
MODEL=google/embeddinggemma-300m
REVISION=<the same revision>
SERVED_NAME=embeddinggemma-300m               # `model` of the index's model entry
```

Optional: `MAX_TOKENS` (2048), `JOBS` (8), `CONCURRENCY` (16), `CONTAINER` (`singularity`).

## Run

Start with a small test collection.

```sh
sbatch -p <gpu queue> --export=ALL,PGR_DIR="$PGR_DIR" fill.sbatch test/gpu-trial
```

While a collection is rebuilt, search finds only its documents that are already filled.
