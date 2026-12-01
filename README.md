# k8s-resilops

[![CI](https://github.com/Ssaiyajin/k8s-resilops/actions/workflows/pipeline.yml/badge.svg?branch=main)](https://github.com/Ssaiyajin/k8s-resilops/actions/workflows/pipeline.yml)

Kubernetes controller that heals crash-looping pods by deleting them so their owner recreates them, with Prometheus metrics and a Grafana dashboard. Python and kopf, with unit tests that run without a cluster.

## How it works

Kubernetes announces every change to every pod. The controller listens to those announcements and, for each one, asks a pure function `decide()` what to do. The function only reads the pod's data and never talks to the cluster, so the tests can check every rule without one.

```mermaid
flowchart LR
    API[Kubernetes API] -->|pod events| H[watch_pods handler]
    H --> D{decide}
    D -->|delete| X[delete pod]
    D -->|report| E[PodStuck Event]
    D -->|skip / ignore| L[log reason]
    X --> C[(ConfigMap: cooldown)]
    X --> V[CrashLoopHealing Event]
    H --> M["/metrics on port 8000"]
    M --> P[Prometheus] --> G[Grafana dashboard]
```

The verdict is one of four:

- **ignore**: nothing to do.
- **skip**: crash-looping, but acting would be wrong right now (no owner, or the owner is in cooldown). The reason is logged.
- **report**: the pod is stuck on an image or configuration problem. An Event explains it, and the pod is left alone.
- **delete**: the pod is deleted, the time is saved in a ConfigMap, and an Event is recorded.

## What it does

A pod is deleted only when all of these are true:

- the pod is not in an ignored namespace (`kube-system` and `local-path-storage` by default)
- a container is in `CrashLoopBackOff`
- the container has restarted at least 3 times
- the pod has an owner (for example a ReplicaSet), so something will recreate it
- the owner has not had a pod deleted in the last 5 minutes (cooldown)
- the pod is not already terminating

Pods without an owner are left alone, because deleting them would destroy them for good.

When the controller deletes a pod, it records a Warning Event with the reason `CrashLoopHealing`:

```
kubectl get events -A --field-selector reason=CrashLoopHealing
```

Pods stuck on an image or configuration problem (`ImagePullBackOff`, `ErrImagePull`, `InvalidImageName`, `CreateContainerConfigError`) are never deleted, because the replacement would fail the same way. The controller records a Warning Event with the reason `PodStuck`, once per pod:

```
kubectl get events -A --field-selector reason=PodStuck
```

The cooldown timestamps are stored in a ConfigMap (`resilops-state` in the controller's namespace), so they survive controller restarts.

The controller runs as a non-root user with a read-only filesystem, no extra Linux capabilities, resource requests and a memory limit, and a liveness probe on `/healthz`.

## Metrics

The controller serves Prometheus metrics on port 8000 at `/metrics`. Dry-run decisions are not counted.

| Metric | Type | Meaning |
| --- | --- | --- |
| `resilops_pods_healed_total{namespace}` | counter | Pods deleted by the controller |
| `resilops_delete_errors_total` | counter | Pod deletions that failed with an API error |
| `resilops_pods_stuck_reported_total{reason}` | counter | Pods reported as stuck, once per pod |
| `resilops_cooldown_owners` | gauge | Owners currently in cooldown |

## Monitoring

`deploy/monitoring.yaml` deploys Prometheus and Grafana into a `monitoring` namespace. Prometheus scrapes the controller every 5 seconds through the `resilops-controller-metrics` Service. Grafana loads a Prometheus datasource and a dashboard called "resilops controller" on startup, with no clicks needed.

```
kubectl apply -f deploy/monitoring.yaml
kubectl -n monitoring port-forward svc/grafana 3000:3000
```

Open http://localhost:3000 and look for the dashboard "resilops controller". Anyone can view it without logging in. The admin login is the Grafana default (`admin` / `admin`).

![The resilops controller dashboard in Grafana after two heals: two pods healed, no failed deletes, one owner in cooldown, no stuck pods reported](docs/dashboard.png)

The screenshot was taken after the crash-looping example app was healed twice. The stuck pods panel is empty because `examples/bad-image.yaml` was not applied.

This setup is meant for demos and development. Anonymous viewing and the default admin login are fine behind `kubectl port-forward`, but do not expose Grafana to the internet like this. Both Prometheus and Grafana keep their data in an `emptyDir`, so history is lost when their pods restart.

## Configuration

Settings are environment variables, set in `deploy/manager.yaml`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `RESILOPS_RESTART_THRESHOLD` | `3` | Restarts before a pod is deleted |
| `RESILOPS_COOLDOWN_SECONDS` | `300` | Minimum time between deletes for the same owner |
| `RESILOPS_IGNORED_NAMESPACES` | `kube-system,local-path-storage` | Comma-separated namespaces to skip |
| `RESILOPS_DRY_RUN` | `false` | If `true`, only log what would be deleted |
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

After one to two minutes the log shows `deleted pod`, and the Deployment creates a replacement. To see a pod that is reported but not deleted, apply `examples/bad-image.yaml` and look for the `PodStuck` Event.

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
2. `e2e` creates a kind cluster, builds and loads the image, deploys the controller, and starts a crash-looping workload. It checks that the controller deletes the pod, that the Deployment replaces it, that the Event is recorded, and that the metrics endpoint shows the heal. It then deploys Prometheus and Grafana, and checks that Prometheus scraped the counter and that Grafana loaded the datasource and the dashboard. Finally it checks that the cooldown survives a controller restart, and that a pod with a bad image is reported but left alone.
3. `scan` runs after `e2e`. It builds the image and scans it with Trivy, and fails on fixable HIGH or CRITICAL vulnerabilities.
4. `publish` pushes the controller image to GitHub Container Registry, after the other three jobs pass. Pushes to `main` publish the `latest` tag, and pushes to `Dev` publish the `dev` tag. Every push also gets a tag with the commit hash.

## Limitations

- Only `CrashLoopBackOff` is healed. Other failures, such as `OOMKilled`, are not handled, and the list of stuck reasons covers only the common image and configuration errors.
- Deleting a pod fixes transient problems such as a stuck process or a bad node. It cannot fix a pod that crashes because of its own command or configuration. The cooldown keeps the controller from deleting such pods in a loop.
- Run a single replica, because two replicas would not coordinate. The set of pods already reported as stuck is kept in memory, so a restart can report a pod again.
- The monitoring setup is demo-grade, as described above. The published image is amd64 only.