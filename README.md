# k8s-resilops

[![CI](https://github.com/Ssaiyajin/k8s-resilops/actions/workflows/pipeline.yml/badge.svg?branch=main)](https://github.com/Ssaiyajin/k8s-resilops/actions/workflows/pipeline.yml)

ResilOps is a Kubernetes controller that watches opted-in pods and restarts their owning Deployment after repeated crash loops. It exports Prometheus metrics and includes a Grafana dashboard. Unit tests run without a cluster.

## How it works

For each Pod watch event, the controller evaluates the namespace, opt-in annotations, container state, restart history, and ownership. The `decide()` function applies the restart policy without making Kubernetes API calls; the event handler performs the resulting action and records metrics.

```mermaid
flowchart LR
    API[Kubernetes API] -->|pod events| H[watch_pods handler]
    H --> D{decide}
    D -->|restart| X[patch Deployment template]
    D -->|report| E[PodStuck Event]
    D -->|skip / ignore| L[log reason]
    X --> C[(ConfigMap: cooldown and restart history)]
    X --> V[DeploymentRestarted Event]
    H --> M["/metrics on port 8000"]
    M --> P[Prometheus] --> G[Grafana dashboard]
```

The policy returns one of four actions:

- **ignore**: the pod is outside the configured scope, is not opted in, or has not met the restart threshold.
- **skip**: the pod has no valid owning Deployment. The reason is logged.
- **report**: the pod is stuck on an image or configuration problem. An Event explains it, and the pod is left alone.
- **restart**: the owning Deployment's pod template is patched, the cooldown is saved in a ConfigMap, and an Event is recorded.

A qualifying restart is deferred while its Deployment is in cooldown.

## What it does

A Deployment is restarted only when all of these are true:

- the pod is in a configured target namespace (`default` by default, excluding `kube-system` and `local-path-storage`)
- the pod template has the annotation `resilops.io/enabled: "true"`
- a container is in `CrashLoopBackOff`
- at least 5 restart-count increases have been observed within 10 minutes
- the pod is owned by a current ReplicaSet which is owned by an opted-in Deployment
- the Deployment has not been restarted in the last 5 minutes (cooldown)
- the pod is not already terminating

The controller patches `resilops.io/restarted-at` on the Deployment's pod template, triggering a normal Kubernetes rollout. Both the pod and Deployment template must have the opt-in annotation.

Restart counts are cumulative, not timestamped. On first seeing a pod, the controller records its current count as a baseline and counts subsequent increases; persisted observations survive controller restarts. This avoids treating old restarts as recent, but a pod already crash-looping before its first observation must accrue the configured number of additional observed restarts before it qualifies.

When the controller restarts a Deployment, it records a Warning Event with the reason `DeploymentRestarted`:

```
kubectl get events -A --field-selector reason=DeploymentRestarted
```

Pods stuck on an image or configuration problem (`ImagePullBackOff`, `ErrImagePull`, `InvalidImageName`, `CreateContainerConfigError`) are not restarted, because a rollout would fail the same way. The controller records a Warning Event with the reason `PodStuck`, once per pod:

```
kubectl get events -A --field-selector reason=PodStuck
```

Cooldown timestamps and restart observations are stored in a ConfigMap (`resilops-state` in the controller's namespace), so they survive controller restarts. If the initial ConfigMap read fails, the controller logs the failure and retries on a later pod event without taking action.

The controller runs as a non-root user with a read-only filesystem, no extra Linux capabilities, resource requests and a memory limit, and a liveness probe on `/healthz`. Kopf has read-only cluster discovery permissions for namespaces and CustomResourceDefinitions. Workload permissions remain namespace-scoped: it can watch pods and read ReplicaSets only in `default`, and can patch Deployments only in that namespace. The controller metrics port accepts traffic only from Prometheus in the `monitoring` namespace; the health endpoint is separate.

## Metrics

The controller serves Prometheus metrics on port 8000 at `/metrics`. Dry-run actions are not counted as Deployment restarts.

| Metric | Type | Meaning |
| --- | --- | --- |
| `resilops_deployments_restarted_total{namespace}` | counter | Deployment rollout restarts triggered |
| `resilops_rule_evaluations_total{result}` | counter | Rule evaluations by outcome |
| `resilops_errors_total{operation}` | counter | Failed controller operations |
| `resilops_pods_stuck_reported_total{reason}` | counter | Pods reported as stuck, once per pod |
| `resilops_cooldown_owners` | gauge | Owners currently in cooldown |

## Monitoring

`deploy/monitoring.yaml` deploys Prometheus and Grafana into a `monitoring` namespace. Prometheus scrapes the controller every 15 seconds through the `resilops-controller-metrics` Service. Grafana provisions the Prometheus datasource and the "ResilOps | Recovery Overview" dashboard. The dashboard shows controller availability, restart/error/cooldown totals, and recent recovery activity. Both services have namespace-scoped ingress policies; use a CNI plugin that enforces Kubernetes NetworkPolicies.

Metric label series are initialized at zero, and dashboard time-series panels fall back to zero when there have not been any events yet. The following commands intentionally create unhealthy demo workloads; run them only in a development cluster:

```
kubectl apply -f examples\crasher.yaml
kubectl delete pod -n default -l app=crasher
kubectl apply -f examples\bad-image.yaml
kubectl delete pod -n default -l app=badimage
```

The controller error panels should remain at zero in a healthy setup; they become non-zero only when a controller operation actually fails.

```
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
kubectl -n monitoring create secret generic grafana-admin --from-literal=password='<generate-a-unique-password>'
kubectl apply -f deploy/monitoring.yaml
kubectl -n monitoring rollout status deployment/grafana --timeout=120s
kubectl -n monitoring port-forward svc/grafana 3000:3000
```

Open http://localhost:3000 and sign in as `resilops-admin`. The password is supplied through the `grafana-admin` Secret and is never stored in the repository. In PowerShell, retrieve it with:

```powershell
$encoded = kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.password}'
[System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded))
```

On Linux or macOS, use `kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.password}' | base64 -d`. Anonymous access is disabled.

![ResilOps Grafana dashboard showing one deployment restart, one active cooldown, zero controller errors, and one stuck-pod report](docs/dashboard.png)

This setup is intended for demos and development. Both Prometheus and Grafana keep their data in an `emptyDir`, so history is lost when their pods restart. For production, provision durable storage, backups, secret rotation, external TLS/authentication, and alerting. NetworkPolicy enforcement and node access for health probes depend on the cluster's CNI.

## Configuration

Settings are environment variables, set in `deploy/manager.yaml`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `RESILOPS_TARGET_NAMESPACES` | `default` | Namespaces that the controller is configured to act in; its watched namespaces and RoleBindings must match |
| `RESILOPS_RESTART_THRESHOLD` | `5` | Minimum restart-count increases required within the observation window |
| `RESILOPS_RESTART_WINDOW_SECONDS` | `600` | Rolling restart observation window |
| `RESILOPS_COOLDOWN_SECONDS` | `300` | Minimum time between restarts of the same Deployment |
| `RESILOPS_IGNORED_NAMESPACES` | `kube-system,local-path-storage` | Comma-separated namespaces to skip |
| `RESILOPS_DRY_RUN` | `false` | If `true`, log instead of patching a Deployment |
| `RESILOPS_METRICS_PORT` | `8000` | Port for the metrics endpoint |

## Project layout

```
src/resilops/handlers.py   controller logic and metrics
tests/test_handlers.py     tests for the decision logic and the cooldown
tests/test_api.py          tests for the Kubernetes API code and the metrics, using a fake client
tests/test_manifests.py    tests that the manifests and the dashboard agree with each other
deploy/manager.yaml        namespace, RBAC, controller Deployment and metrics Service
deploy/monitoring.yaml     Prometheus, Grafana and the dashboard
examples/                  a crash-looping app and a bad-image app to test against
docs/                      dashboard screenshot used in this README
Dockerfile                 controller image
.github/workflows/         CI pipeline
```

## Run the tests

```
pip install --require-hashes -r requirements-dev.lock
python -m pytest -v
```

## Try it on a local cluster

You need Docker and [kind](https://kind.sigs.k8s.io/).

```
kind create cluster --name resilops
docker build -t resilops:dev .
kind load docker-image resilops:dev --name resilops
kubectl apply -f deploy/manager.yaml
kubectl -n resilops-system rollout status deployment/resilops-controller
kubectl apply -f examples/crasher.yaml
kubectl -n resilops-system logs deployment/resilops-controller -f
```

After the crash-looping pod records at least five restarts within ten minutes, the log shows `restarted Deployment crasher` and Kubernetes starts a new rollout. To see a pod that is reported but not restarted, apply `examples/bad-image.yaml` and look for the `PodStuck` Event.

To add the metrics dashboard, first create a unique Grafana password Secret as shown above:

```
kubectl apply -f deploy/monitoring.yaml
kubectl -n monitoring rollout restart deployment/grafana
kubectl -n monitoring rollout status deployment/grafana --timeout=120s
kubectl -n monitoring port-forward svc/grafana 3000:3000
```

For local development, the controller watches only `default`. Supporting another workload namespace requires a namespaced Role and RoleBinding granting pod watch, ReplicaSet read, and Deployment patch access, adding another `--namespace <name>` argument to the controller command, and adding the namespace to `RESILOPS_TARGET_NAMESPACES`. Do not grant cluster-wide write access.

To use the published image instead of building it yourself, select the image digest produced by the publish workflow and set the Deployment image to `ghcr.io/ssaiyajin/k8s-resilops@sha256:<digest>` after applying the manifest. The workflow publishes a build provenance attestation; verify it with GitHub CLI before deploying.

Replace `<digest>` below with the digest shown in the workflow summary.

```
gh attestation verify oci://ghcr.io/Ssaiyajin/k8s-resilops@sha256:<digest> --repo Ssaiyajin/k8s-resilops --signer-workflow Ssaiyajin/k8s-resilops/.github/workflows/pipeline.yml
kubectl -n resilops-system set image deployment/resilops-controller controller=ghcr.io/ssaiyajin/k8s-resilops@sha256:<digest>
```

The pod shows an image error until this runs, because the manifest names the local `resilops:dev` image used by CI.

Clean up with:

```
kubectl delete -f examples/crasher.yaml
kubectl delete -f examples/bad-image.yaml --ignore-not-found
kubectl delete -f deploy/monitoring.yaml --ignore-not-found
kubectl delete -f deploy/manager.yaml
kind delete cluster --name resilops
```

## CI

The GitHub Actions pipeline has four jobs:

1. `test` runs the unit tests.
2. `e2e` creates a kind cluster, builds and loads the image, deploys the controller, and starts an opted-in crash-looping workload. It checks that the Deployment template changes, a new ReplicaSet pod is created, the Event is recorded, and the metrics endpoint reports the restart. It then deploys Prometheus and Grafana, and checks that Prometheus scraped the counter and that Grafana loaded the datasource and dashboard. Finally it checks that cooldown state loads after a controller restart and that a pod with a bad image is reported but left alone.
3. `scan` runs after `e2e`. It builds the image and scans it with Trivy, failing on LOW, MEDIUM, HIGH, and CRITICAL findings when a fix is available. Unfixed findings are reported but do not fail the job.
4. `publish` pushes the controller image to GitHub Container Registry after the other jobs pass. Each image is tagged with the full source commit SHA and has a GitHub build provenance attestation. Workflow actions are pinned to commit SHAs, runtime images are pinned by digest, and Python dependencies are hash-locked. The runtime lock excludes test-only dependencies.

## Limitations

- Only `CrashLoopBackOff` is handled. Other failures, such as `OOMKilled`, are not handled, and the list of stuck reasons covers only common image and configuration errors.
- Restarting a Deployment can help with transient problems, but cannot fix a workload that crashes because of its command or configuration. The cooldown limits repeated rollouts.
- Kubernetes exposes cumulative restart counts, not timestamps for each crash. The controller timestamps observed increases when they arrive, so missed updates can make the 10-minute window approximate. Existing counts are treated as a baseline on first observation.
- Run a single replica, because two replicas would not coordinate. The set of pods already reported as stuck is kept in memory, so a restart can report a pod again.
- The monitoring setup is demo-grade, as described above. The published image is amd64 only.