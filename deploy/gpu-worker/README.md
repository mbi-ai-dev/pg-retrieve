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

## What the trial must settle

These are open in `docs/spec.md` 14.9 item 4. The vLLM documentation does not answer
them for this model and GPU (checked 2026-12-06):

1. **Attention backend on Turing.** Does vLLM start on a T4 (compute capability 7.5),
   and which attention backend does it pick? FlashAttention needs 8.0 or newer. Two
   backends have no compute-capability limit in vLLM's table: `TRITON_ATTN` and
   `FLEX_ATTENTION`. If the default fails, set one of them with `--attention-backend`.
2. **float32.** The T4 has no bfloat16, and EmbeddingGemma is documented as unreliable
   in float16. Does it run in float32, and at what throughput?
3. **Sentence Transformers layers.** EmbeddingGemma's Sentence Transformers pipeline is
   mean pooling, two dense projections, then normalisation. vLLM reads pooling and
   normalisation from `modules.json`. Its documentation does not say whether it applies
   the dense layers. If it does not, the compatibility check fails against the gateway.
4. **Prompts.** vLLM's `/v1/embeddings` adds no prompts, and pg-retrieve sends them
   itself. Whether the gateway adds its own is the open question of
   `docs/cern-infrastructure.md`. The compatibility check answers it.

## Steps

1. **Secrets.** EmbeddingGemma is gated on Hugging Face: accept its licence with the
   account whose token you use. The pg-retrieve token is a personal token from the
   service's `/me` page with role `write` on the collection and an expiry of a few days
   (`docs/spec.md` 1.6).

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
     revision is part of the fingerprint. The example configuration says `unverified`
     until a check has matched one (`docs/spec.md` 14.9 item 2).
   - The pg-retrieve image version. Use the service's version: `fill` refuses a client
     whose chunker differs from the service's.

3. **Start the pod and wait for vLLM.**

   ```sh
   kubectl apply -f pod.yaml
   kubectl wait --for=condition=Ready pod/pgr-gpu-worker --timeout=20m
   kubectl logs pgr-gpu-worker -c vllm | grep -i -E "attention|dtype|pool"
   ```

   The log answers questions 1 and 2 above. Record what it says.

4. **Run the compatibility check** against an index whose model the service calls
   through the gateway:

   ```sh
   kubectl exec pgr-gpu-worker -c worker -- \
     pg-retrieve embed-check <collection> <index> --json > check.json
   ```

   A pass means the gateway and this vLLM embed alike, which settles questions 3 and 4.
   The exit code is 0 for a pass and 1 for a failure. If it fails, look at the worst
   inputs and the cosines in the report:
   - Cosines around 0.9 for every input point to a different revision or different
     dense layers.
   - Query and document inputs failing differently point to a prompt the gateway adds
     on its own.

5. **Fill a few documents** into a new index created with `fill: "none"` (`docs/spec.md`
   3.5). It needs `admin` to create and `write` to fill.

   ```sh
   kubectl exec pgr-gpu-worker -c worker -- pg-retrieve fill <collection> <new-index> --limit 20
   ```

   `fill` runs the check again first. Time this run to get the throughput.

6. **Clean up.** Delete the pod with `kubectl delete pod pgr-gpu-worker`. Revoke the
   pg-retrieve token on `/me`, or let it expire.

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
- **Not verified yet:**
  - The exact T4 node label.
  - Whether the cluster pulls from Docker Hub and ghcr.io directly. Otherwise, mirror
    both images to the CERN GitLab registry.
  - Whether a pod can reach the pg-retrieve service on OpenShift PaaS. Kubeflow
    namespaces may inject an Istio sidecar that affects outbound traffic.

  Note what step 3 shows for each.
- **No KServe.** This pod does not use KServe. Serving a model to the service for query
  vectors through KServe is a separate step, with the open question of embedding
  support in its Hugging Face runtime.
