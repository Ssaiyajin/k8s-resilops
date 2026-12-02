# k8s-resilops

[![CI](https://github.com/Ssaiyajin/k8s-resilops/actions/workflows/pipeline.yml/badge.svg?branch=main)](https://github.com/Ssaiyajin/k8s-resilops/actions/workflows/pipeline.yml)

Kubernetes controller that watches opted-in pods and restarts their owning Deployment after repeated crash loops. It exposes Prometheus metrics and includes a Grafana dashboard. Python and Kopf, with unit tests that run without a cluster.

## How it works

Kubernetes announces every change to every pod. The controller listens to those announcements and, for each one, asks a pure function `decide()` what to do. The function only reads the pod's data and never talks to the cluster, so the tests can check every rule without one.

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

The verdict is one of four:

- **ignore**: nothing to do.
- **skip**: crash-looping, but not controlled by a Deployment or the Deployment is in cooldown. The reason is logged.
- **report**: the pod is stuck on an image or configuration problem. An Event explains it, and the pod is left alone.
- **restart**: the owning Deployment's pod template is patched, the cooldown is saved in a ConfigMap, and an Event is recorded.

## What it does

A Deployment is restarted only when all of these are true:

- the pod is in a configured target namespace (`default` by default, excluding `kube-system` and `local-path-storage`)
- the pod template has the annotation `resilops.io/enabled: "true"`
- a container is in `CrashLoopBackOff`
- more than 5 restart-count increases have been observed within 10 minutes
- the pod is owned by a current ReplicaSet which is owned by an opted-in Deployment
- the Deployment has not been restarted in the last 5 minutes (cooldown)
- the pod is not already terminating

The controller patches `resilops.io/restarted-at` on the Deployment's pod template, triggering a normal Kubernetes rollout. It checks the opt-in annotation on both the pod and Deployment template.

Restart counts are cumulative, not timestamped. On first seeing a pod, the controller records its current count as a baseline and counts subsequent increases; persisted observations survive controller restarts. This avoids treating old restarts as recent, but a pod already crash-looping before its first observation must accrue six additional observed restarts before it qualifies.

When the controller restarts a Deployment, it records a Warning Event with the reason `DeploymentRestarted`:

```
kubectl get events -A --field-selector reason=DeploymentRestarted
```

Pods stuck on an image or configuration problem (`ImagePullBackOff`, `ErrImagePull`, `InvalidImageName`, `CreateContainerConfigError`) are not restarted, because a rollout would fail the same way. The controller records a Warning Event with the reason `PodStuck`, once per pod:

```
kubectl get events -A --field-selector reason=PodStuck
```

Cooldown timestamps and restart observations are stored in a ConfigMap (`resilops-state` in the controller's namespace), so they survive controller restarts. If the initial ConfigMap read fails, the controller logs the failure and retries on a later pod event without taking action.

The controller runs as a non-root user with a read-only filesystem, no extra Linux capabilities, resource requests and a memory limit, and a liveness probe on `/healthz`. It reads pods cluster-wide, but by default only has Deployment patch access in the `default` namespace. Add the workload Role and RoleBinding in any additional target namespace and update `RESILOPS_TARGET_NAMESPACES` to extend its write scope.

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

`deploy/monitoring.yaml` deploys Prometheus and Grafana into a `monitoring` namespace. Prometheus scrapes the controller every 5 seconds through the `resilops-controller-metrics` Service. Grafana loads a Prometheus datasource and a dashboard called "resilops controller" on startup, with no clicks needed.

```
kubectl apply -f deploy/monitoring.yaml
kubectl -n monitoring port-forward svc/grafana 3000:3000
```

Open http://localhost:3000 and look for the dashboard "resilops controller". Anyone can view it without logging in. The admin login is the Grafana default (`admin` / `admin`).

![Historical screenshot of the resilops Grafana dashboard from an earlier controller version](docs/dashboard.png)

The screenshot predates the Deployment-restart metrics in this release; the dashboard manifest contains the current panels.

This setup is meant for demos and development. Anonymous viewing and the default admin login are fine behind `kubectl port-forward`, but do not expose Grafana to the internet like this. Both Prometheus and Grafana keep their data in an `emptyDir`, so history is lost when their pods restart.

## Configuration

Settings are environment variables, set in `deploy/manager.yaml`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `RESILOPS_TARGET_NAMESPACES` | `default` | Comma-separated namespaces where opted-in workloads can be restarted |
| `RESILOPS_RESTART_THRESHOLD` | `5` | Restart-count increases required; the rule acts only when the count is greater |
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
pip install -r requirements.txt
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

After the crash-looping pod records more than five restarts within ten minutes, the log shows `restarted Deployment crasher` and Kubernetes starts a new rollout. To see a pod that is reported but not restarted, apply `examples/bad-image.yaml` and look for the `PodStuck` Event.

To add the metrics dashboard:

```
kubectl apply -f deploy/monitoring.yaml
kubectl -n monitoring port-forward svc/grafana 3000:3000
```

To use the published image instead of building it yourself, skip the `docker build` and `kind load` lines, and point the Deployment at the registry image after applying the manifest:

```
kubectl -n resilops-system set image deployment/resilops-controller controller=ghcr.io/ssaiyajin/k8s-resilops:latest
```

The pod shows an image error for a few seconds until this runs, because the manifest names the local `resilops:dev` image that CI uses.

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
3. `scan` runs after `e2e`. It builds the image and scans it with Trivy, and fails on fixable HIGH or CRITICAL vulnerabilities.
4. `publish` pushes the controller image to GitHub Container Registry after the other jobs pass. Pushes to `main` publish `latest`; pushes to `Dev` publish `dev`; version tags publish the matching version tag. Every publish also gets a tag with the commit hash.

## Limitations

- Only `CrashLoopBackOff` is handled. Other failures, such as `OOMKilled`, are not handled, and the list of stuck reasons covers only common image and configuration errors.
- Restarting a Deployment can help with transient problems, but cannot fix a workload that crashes because of its command or configuration. The cooldown limits repeated rollouts.
- Kubernetes exposes cumulative restart counts, not timestamps for each crash. The controller timestamps observed increases when they arrive, so missed updates can make the 10-minute window approximate. Existing counts are treated as a baseline on first observation.
- Run a single replica, because two replicas would not coordinate. The set of pods already reported as stuck is kept in memory, so a restart can report a pod again.
- The monitoring setup is demo-grade, as described above. The published image is amd64 only.