# k8s-resilops

Kubernetes controller that heals crash-looping pods by deleting them so their owner recreates them. Python and kopf, with unit tests that run without a cluster.

## What it does

The controller watches pods across the cluster. A pod is deleted only when all of these are true:

- the pod is not in an ignored namespace (`kube-system` and `local-path-storage` by default)
- a container is in `CrashLoopBackOff`
- the container has restarted at least 3 times
- the pod has an owner (for example a ReplicaSet), so something will recreate it
- the owner has not had a pod deleted in the last 5 minutes (cooldown)
- the pod is not already terminating

Pods without an owner are left alone, because deleting them would destroy them for good.

Pods stuck on an image or configuration problem (`ImagePullBackOff`, `ErrImagePull`, `InvalidImageName`, `CreateContainerConfigError`) are never deleted, because the replacement would fail the same way. The controller records a Warning Event with the reason `PodStuck` once per pod:

```
kubectl get events -A --field-selector reason=PodStuck
```


When the controller deletes a pod, it records a Warning Event with the reason `CrashLoopHealing`:

```
kubectl get events -A --field-selector reason=CrashLoopHealing
```
The controller runs as a non-root user with a read-only filesystem, no extra Linux capabilities, resource requests and a memory limit, and a liveness probe on `/healthz`.


## Configuration

Settings are environment variables, set in `deploy/manager.yaml`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `RESILOPS_RESTART_THRESHOLD` | `3` | Restarts before a pod is deleted |
| `RESILOPS_COOLDOWN_SECONDS` | `300` | Minimum time between deletes for the same owner |
| `RESILOPS_IGNORED_NAMESPACES` | `kube-system,local-path-storage` | Comma-separated namespaces to skip |
| `RESILOPS_DRY_RUN` | `false` | If `true`, only log what would be deleted |

## Project layout

```
src/resilops/handlers.py   controller logic
tests/test_handlers.py     unit tests (no cluster needed)
deploy/manager.yaml        namespace, RBAC and Deployment
Dockerfile                 controller image
.github/workflows/         CI pipeline
```

The decision logic lives in a pure function, `decide()`, which never talks to the cluster. That is the part the unit tests cover.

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
kubectl create deployment crasher --image=busybox:1.36 -- /bin/sh -c "exit 1"
kubectl -n resilops-system logs deployment/resilops-controller -f
```
To use the published image instead of building it yourself, skip the `docker build` and `kind load` lines, and point the Deployment at the registry image after applying the manifest:

```
kubectl -n resilops-system set image deployment/resilops-controller controller=ghcr.io/ssaiyajin/k8s-resilops:latest
```

The pod shows an image error for a few seconds until this runs, because the manifest still names the local `resilops:dev` image that CI uses.


After one to two minutes the log shows `deleted pod`, and the Deployment creates a replacement. Clean up with:

```
kubectl delete deployment crasher
kubectl delete -f deploy/manager.yaml
kind delete cluster --name resilops
```

## CI

The GitHub Actions pipeline has two jobs:

1. `test` runs the unit tests.
2. `e2e` creates a kind cluster, builds and loads the image, deploys the controller, and starts a crash-looping workload. It then checks that the controller deletes the pod, that the Deployment replaces it, and that the Event is recorded.

## Limitations

- Deleting a pod fixes transient problems such as a stuck process or a bad node. It cannot fix a pod that crashes because of its own command or configuration. The cooldown keeps the controller from deleting such pods in a loop.
- The cooldown timestamps are stored in a ConfigMap (`resilops-state` in the controller's namespace), so they survive controller restarts. Run a single replica, because two replicas would not coordinate. The set of pods already reported as stuck is still kept in memory, so a restart can report a pod again.
- It heals only `CrashLoopBackOff`. Other failures, such as `OOMKilled`, are not handled, and the list of stuck reasons covers only the common image and configuration errors. The set of reported pods is kept in memory, so a controller restart can report a pod again.