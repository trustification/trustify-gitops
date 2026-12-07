# Trustify dump generation

See the [dump dashboard](dashboard/README.md) for generator status, failures, and artifact downloads.


Manifests are managed with [Kustomize](https://kustomize.io/) (built into `kubectl` and `oc`)
and deployed by the [Argo CD application](../../argocd/dumps/application.yaml).

```text
deploy/dumps/
  base/                 # CronJob template
  common/               # shared import ConfigMap
  overlays/
    all/                # all dump resources, synced by Argo CD
    default/            # default dataset
    ds4/                # ds4 dataset
    small/              # small dataset
```

Commands below run from the repository root.

### Secrets

Secrets are **not** stored in this (public) repository. The CronJobs expect a Secret named
`aws-secret` (keys `access_key_id`, `secret_access_key`) in the `trustify-dumps` namespace,
created out-of-band:

```bash
oc create secret generic aws-secret -n trustify-dumps \
  --from-literal=access_key_id=... --from-literal=secret_access_key=...
```

### Render manifests locally

```bash
kubectl kustomize deploy/dumps/overlays/all
kubectl kustomize infra/autoscaling
oc apply --dry-run=server -k deploy/dumps/overlays/all
oc apply --dry-run=server -k infra/autoscaling
```

### One-time ArgoCD setup

Deployment uses a [namespace-scoped Argo CD instance](../../argocd/instance.yaml).
The [AppProject](../../argocd/dumps/project.yaml) defines its allowed source,
destination, and resource kinds. A cluster admin applies the bootstrap resources:

```bash
oc apply -f argocd/instance.yaml       # namespace + ArgoCD instance
oc label namespace trustify-dumps argocd.argoproj.io/managed-by=trustify-gitops
oc apply -f argocd/dumps/project.yaml -f argocd/dumps/application.yaml
```

UI: <https://trustify-gitops-server-trustify-gitops.apps.cluster.trustification.rocks/>

The application syncs changes automatically from its configured Git revision.

### Job configuration

The [base CronJob](base/CronJob.yaml) defines the schedule, resource requests,
storage, and PostgreSQL settings. The [small overlay](overlays/small/kustomization.yaml)
overrides the settings for the small dataset. Use the render command above to see
the effective settings for each CronJob. Edits to the job template apply to newly
created Jobs.

### Operational notes

PostgreSQL uses `/dev/shm` for dynamic shared memory. A memory-backed mount
consumes RAM as PostgreSQL writes to it. Correlation `work_mem` applies per sort
or hash operation, and WAL can exceed the `max_wal_size` checkpoint target.

Successful Jobs are cleaned up immediately. The latest failed Job is retained
for up to one hour so the dashboard can record its failure. After cleanup,
its ephemeral volume claim and backing EBS volume are released. Uploaded dump
artifacts and failure logs remain in S3.

Job deadlines cover scheduling, execution, and retries. Deadline termination,
node failure, and forced deletion can bypass the final S3 failure-log upload.

See [the autoscaling runbook](../../infra/autoscaling/README.md) for infrastructure
ownership, preflight checks, staged activation, and rollback.
