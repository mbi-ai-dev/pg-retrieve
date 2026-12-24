# GPU worker trial

`pod.yaml` runs one pod with one NVIDIA GPU and two containers:

- **vllm** serves an embedding model on `127.0.0.1:8000`, reachable only from inside
  the pod.
- **worker** is the pg-retrieve image. It runs `pg-retrieve embed-check` and
  `pg-retrieve fill` against that model server and the service (`docs/spec.md` 1.6,
  10.4, 14.3).

You drive the trial by hand with `kubectl exec`. A batch Job comes once the trial has
settled the open questions below.

The manifest is written for EmbeddingGemma (`google/embeddinggemma-300m`) on a T4. For
another model, change the vLLM arguments to match the index's model entry.

## What the trial has settled

A run of the vLLM container alone on ml.cern.ch (2026-12-15, vLLM v0.35.0, model commit
`57c266a7`) answered the model questions. Details are in `docs/cern-infrastructure.md`,
"vLLM on a T4".

1. **Attention backend on Turing.** vLLM picks `TRITON_ATTN` on its own; no option needed.
2. **float32.** It runs, at about 6,200 tokens/s.
3. **Sentence Transformers layers.** vLLM applies mean pooling, both dense projections and
   the normalisation.
4. **Prompts.** The gateway's vectors equal this server's for the same input, so the
   gateway adds no prompts of its own.

The full pod against a running service (2026-12-19, pg-retrieve 0.2.1) settled the rest:
`embed-check` passed and `fill` filled an index whose search results equal those of the
gateway's vectors. Details are in `docs/cern-infrastructure.md`, "Compatibility check and
fill". Throughput on real documents is still to be measured with a larger `fill`.

## Steps

1. **Secrets.** EmbeddingGemma is gated on Hugging Face: accept its licence with the
   account whose token you use. The pg-retrieve token is a personal token
   (`POST /me/tokens`, or `pg-retrieve auth token create`) with role `write` on the
   collection and an expiry of a few days (`docs/spec.md` 1.6).

   ```sh
   kubectl create secret generic hf-token --from-literal=HF_TOKEN=hf_...
   kubectl create secret generic pg-retrieve-worker \
     --from-literal=PG_RETRIEVE_URL=https://<service> \
     --from-literal=PG_RETRIEVE_TOKEN=<token>
   ```

2. **Fill in the lines marked CHANGE in `pod.yaml`.**
   - The GPU node label. List it with `kubectl get nodes -L nvidia.com/gpu.product`.
   - A pinned `vllm/vllm-openai` release.
   - The model `revision`. It must be the commit in the index's model entry, because the
     revision is part of the fingerprint. The example configuration has the commit
     `embed-check` matched on 2026-12-19 (`docs/spec.md` 14.9 item 2).
   - The pg-retrieve image version. Use the service's version: `fill` refuses a client
     whose chunker differs from the service's.

3. **Start the pod and wait for vLLM.**

   ```sh
   kubectl apply -f pod.yaml
   kubectl wait --for=condition=Ready pod/pgr-gpu-worker --timeout=20m
   kubectl logs pgr-gpu-worker -c vllm | grep -i -E "attention|dtype|pool"
   ```

   The log answers questions 1 and 2 above. Record what it says.

4. **Run the compatibility check** against a collection whose model the service calls
   through the gateway:

   ```sh
   kubectl exec pgr-gpu-worker -c worker -- \
     pg-retrieve embed-check <collection> --json > check.json
   ```

   A pass means the gateway and this vLLM embed alike, which settles questions 3 and 4.
   The exit code is 0 for a pass and 1 for a failure. If it fails, look at the worst
   inputs and the cosines in the report:
   - Cosines around 0.9 for every input point to a different revision or different
     dense layers.
   - Query and document inputs failing differently point to a prompt the gateway adds
     on its own.

5. **Fill a few documents** of a collection whose index was rebuilt with this model and
   `fill: "none"` (`POST /collections/<collection>/index:rebuild`, `docs/spec.md` 3.5).
   Use a test collection: a rebuild removes the vectors it had. It needs `admin` to
   rebuild and `write` to fill.

   ```sh
   kubectl exec pgr-gpu-worker -c worker -- pg-retrieve fill <collection> --limit 20
   ```

   `fill` runs the check again first. Time this run to get the throughput.

6. **Clean up.** Delete the pod with `kubectl delete pod pgr-gpu-worker`. Revoke the
   pg-retrieve token (`DELETE /me/tokens/{id}`), or let it expire.

7. **Record the results** in `docs/cern-infrastructure.md` with the date:
   - the vLLM version and attention backend;
   - throughput;
   - the check's JSON;
   - the model revision.

   Then enter that revision in the model entry in place of `unverified`.

## On ml.cern.ch

See `docs/cern-infrastructure.md`, section "ml.cern.ch".

- **Namespace and context.** The personal namespace is the CERN username; the kubectl
  context is `ml-prod`.
- **GPU quota.** One NVIDIA GPU per personal namespace, so this pod uses all of it.
- **Node label.** `nvidia.com/gpu.product: Tesla-T4`. Listing nodes is forbidden for users,
  so step 2's `kubectl get nodes` does not work here.
- **CPU and memory.** The cluster rejects pods that set them and assigns its own.
- **Images.** Pull through `registry.cern.ch`, a public cache of Docker Hub and ghcr.io,
  by putting it in front of the image names in `pod.yaml`. No login or mirror is needed:
  - `registry.cern.ch/docker.io/vllm/vllm-openai:<tag>`
  - `registry.cern.ch/ghcr.io/mbi-ai-dev/pg-retrieve:<version>`
- **Not verified yet:**
  - Whether a pod can reach the pg-retrieve service on OpenShift PaaS. Kubeflow
    namespaces may inject an Istio sidecar that affects outbound traffic; in the
    namespace of the trial, injection was disabled.

  Note what step 3 shows for each.
- **No KServe.** This pod does not use KServe. Serving a model to the service for query
  vectors through KServe is a separate step, with the open question of embedding
  support in its Hugging Face runtime.
