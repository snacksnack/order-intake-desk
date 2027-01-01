# Demo 9: Three complete installations on one host, each behind its own API server

Video: [09-vcluster-environments.mp4](09-vcluster-environments.mp4). Recorded 2027-01-01 by scripts/demo/record_vcluster.py against the kind host (context kind-oid) and the live evaluation environments; every command shown was run during the recording. Synthetic data only; no paid model credential exists in any environment.

## Captions

- **0:00** Phase 1 put Order Intake Desk on Kubernetes. Phase 2 runs complete, disposable copies of it - each evaluation environment a virtual cluster with its own API server on one shared host.
- **0:09** The host sees three environments as namespaces. Two were provisioned by script, one by a platform template - same charts either way.
- **0:15** Each environment answers on its own API server, running its own Kubernetes - one minor version behind the host, which no namespace could do.
- **0:22** Inside every environment: the same namespace, the same three releases, the same Service and Secret names. Nothing is renamed to avoid collisions, because there is nothing to collide with.
- **0:31** And each owns its data: a different dataset identity in every environment, read from each environment's own database.
- **0:38** Three complete installations, one host, zero shared state. Disposable by design - an environment is deleted whole, and the others never notice. That is the Phase 2 boundary.

## Facts read during the recording

- `kubectl get ns | grep -E 'vcluster|loft'` exit 0: vcluster-platform       Active   3d10h
- `kubectl version | tail -1   # host: v1.37.x` exit 0: Server Version: v1.37.0
- `kubectl --kubeconfig .vcluster/eval-a.kubeconfig version | tail -1   # eval-a: virtual v1.36.8` exit 0: Server Version: v1.36.8
- `kubectl --kubeconfig .vcluster/eval-a.kubeconfig -n orders get pods | head -8` exit 0: orders-order-intake-desk-worker-79494f77fd-98svx   1/1     Running   0          8m35s
- `kubectl --kubeconfig .vcluster/eval-b.kubeconfig -n orders get pods | head -8` exit 0: orders-order-intake-desk-worker-5dcbbbb876-s5zqt   1/1     Running   0          37s
- `kubectl --kubeconfig .vcluster/eval-c.kubeconfig -n orders get pods | head -8` exit 0: orders-order-intake-desk-worker-79494f77fd-tbb8z   1/1     Running   0          32h
- eval-a's dataset identity (`psql` in vcluster-eval-a):

```
Defaulted container "postgres" out of: postgres, vcluster-rewrite-hosts (init)
+---------------------------+-------+------+
|          dataset          | epoch | kind |
+---------------------------+-------+------+
| harbor-v1-20261228-0ba5b3 |     1 | bind |
+---------------------------+-------+------+
(1 row)
```

- eval-b's dataset identity (`psql` in vcluster-eval-b):

```
Defaulted container "postgres" out of: postgres, vcluster-rewrite-hosts (init)
+---------------------------+-------+------+
|          dataset          | epoch | kind |
+---------------------------+-------+------+
| harbor-v1-20261223-a84012 |     1 | bind |
+---------------------------+-------+------+
(1 row)
```

- eval-c's dataset identity (`psql` in loft-default-v-eval-c):

```
Defaulted container "postgres" out of: postgres, vcluster-rewrite-hosts (init)
+---------------------------+-------+------+
|          dataset          | epoch | kind |
+---------------------------+-------+------+
| harbor-v1-20261231-8895a6 |     1 | bind |
+---------------------------+-------+------+
(1 row)
```

