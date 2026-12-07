# Dump dashboard

The dashboard runs in `trustify-dumps` at the host reported by
`oc get route dump-dashboard -n trustify-dumps`. OpenShift sign-in checks that
the signed-in user can read the dashboard Service in that namespace.

Flask reads CronJob status and the S3 catalog when a page is requested. Kubernetes
watches record terminal Job failures and CronJob creation failures in the
`dump-dashboard-history` ConfigMap. Watches reconnect from their last resource
version and relist when Kubernetes has expired that version. The CronJobs keep
at most one failed Job each for up to an hour. This gives the watcher a chance
to recover the failure after an interruption and bounds the lifetime of the
associated ephemeral volume. Historical S3 failure logs can also appear on
the dashboard. A failure from before the dashboard was installed may have left
neither a Job nor a log.

Downloads use 15-minute signed URLs and go straight to S3. The dashboard lists
timestamped directories once the SQL dump and its checksum are present.

## Cluster setup

The Argo CD application tracks the Helm chart at `deploy/dumps/dashboard` on
`main`. Register the application and its project from the repository root.

```sh
oc apply -f argocd/dumps/dashboard.yaml
```

Create these namespace Secrets through the cluster’s normal secret-management
process.

| Secret | Keys | Purpose |
| --- | --- | --- |
| `dump-dashboard-cookie` | `session_secret` | A randomly generated 32-byte value for the OpenShift OAuth session |
| `dump-dashboard-s3` | `access_key_id`, `secret_access_key` | Read-only access to the three dump buckets |

The S3 identity needs `s3:ListBucket` on `trustify-dumps`, `trustify-dumps-ds4`,
and `trustify-dumps-small`, and `s3:GetObject` on their objects. The dashboard
shows cluster status even while the catalog credentials are unavailable.
Restart the Deployment after creating or rotating this Secret so the process
reads the updated credentials.

A push to `main` changes the desired state in Argo CD. The chart derives the
image tag from the build inputs and target architecture. If that tag is absent, a sync hook starts an
OpenShift binary build using the exact files from the synced revision. Argo CD
waits for the image before applying the Deployment. A failed build blocks the
rollout. An unchanged build can reuse the existing image.

Use a full sync so Argo CD runs the build hook. The existing GitHub push
webhook can notify Argo CD of the revision.

```sh
oc get application dump-dashboard -n trustify-gitops
oc get builds -n trustify-dumps -l buildconfig=dump-dashboard
oc rollout status deployment/dump-dashboard -n trustify-dumps
```

## Local tests

```sh
cd deploy/dumps/dashboard/app
python -m pip install -r requirements.txt
python -m unittest -v
```
