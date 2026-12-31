# Embedding in a SLURM batch job

`fill.sbatch` rebuilds and embeds collections on a GPU cluster with SLURM and Singularity
(or Apptainer). The job starts vLLM, compares its vectors with the service's, rebuilds and
fills one collection after the other, and exits. An error or the time limit ends it too, and
a resubmitted job goes on with the documents that are left. First used on 2026-12-31 for
83,000 chunks in about 50 minutes on one GPU (`docs/cern-infrastructure.md`).

The job talks to the service over HTTPS only. It sends document text to no one else: vLLM
listens on localhost, with a key made for the job.

## Before

- The service and `pg-retrieve.sif` must have the same version.
- Compute nodes must reach the service. If it is limited to some networks, add the address
  the compute nodes use, which may differ from the login node's.
- The token needs `admin` on the collections, for the rebuild. Limit it to them, let it
  expire after a few days, and revoke it after the run.

## Prepare

Copy `prepare.sbatch` and `fill.sbatch` to a directory on the cluster's storage, private to
you, with about 20 GB of space:

```sh
export PGR_DIR=/path/to/storage/pg-retrieve
mkdir -p "$PGR_DIR" && chmod 700 "$PGR_DIR" && cd "$PGR_DIR"
```

`$PGR_DIR/worker.env`, readable by you only (`chmod 600`):

```sh
PG_RETRIEVE_URL=https://search.example.org    # with the path prefix, without /v1
PG_RETRIEVE_TOKEN=...
MODEL=google/embeddinggemma-300m
REVISION=<`revision` of the index's model entry>
SERVED_NAME=embeddinggemma-300m               # `model` of the index's model entry
```

Optional: `MAX_TOKENS` (2048), `JOBS` (8), `CONCURRENCY` (16), `CONTAINER` (`singularity`, or
`apptainer`).

`prepare.sbatch` then downloads the images and the model once, in a CPU job, so that no GPU
waits for them. EmbeddingGemma is gated: accept its licence on Hugging Face and put a read
token in `hf-token`; the job deletes that file once the model is there.

```sh
(umask 077; read -rs t; printf %s "$t" >hf-token)      # paste the token, then Enter
sbatch -p <cpu queue> --export=ALL,PGR_DIR="$PGR_DIR" prepare.sbatch <service version>
```

An existing `vllm.sif` of the same version can be copied there before. After an upgrade of
the service, run the job again with the new version: only its image is replaced.

## Run

Start with a small test collection.

```sh
sbatch -p <gpu queue> --export=ALL,PGR_DIR="$PGR_DIR" fill.sbatch test/gpu-trial
```

Then give all collections in one job. If it stops early, submit the same command again.

Where the batch queue is slow and the cluster has an interactive one, the same script runs
under `srun`, best inside `tmux`:

```sh
srun -p <gpu queue> --qos=<interactive> --gres=gpu:1 --cpus-per-task=4 --mem=16G \
  --time=01:00:00 --export=ALL,PGR_DIR="$PGR_DIR" \
  bash fill.sbatch test/gpu-trial >>fill.log 2>&1
grep -E '^(==|failed|[0-9]+ filled|all coll)' fill.log
```

`400 Bad Request` lines from vLLM are expected: the input was over the model's limit and is
sent again shortened. `N chunks truncated` counts these; their full text is still stored and
found by the lexical leg.

While a collection is rebuilt, search finds only its documents that are already filled.
