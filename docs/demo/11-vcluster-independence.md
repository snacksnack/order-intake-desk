# Demo 11: eval-a upgraded through its maintenance window; eval-b byte-identical throughout

Video: [11-vcluster-independence.mp4](11-vcluster-independence.mp4). Recorded 2027-01-01 by scripts/demo/record_vcluster.py against the kind host (context kind-oid) and the live evaluation environments; every command shown was run during the recording. Synthetic data only; no paid model credential exists in any environment.

## Captions

- **0:00** The change-isolation claim: operate on one environment while another is measured. eval-a gets a full maintenance-window upgrade; eval-b is read before and after.
- **0:09** Now the upgrade, through eval-a's own API server: record state, pause dispatch, drain the workers, migrate under the advisory lock, roll out, verify, resume.
- **1:32** The window closed and eval-a verified itself: same dataset, migrations recorded, dispatch resumed.
- **1:39** eval-b never moved: same dataset identity, same counts. An operator mistake in one environment has one environment's blast radius.

## Facts read during the recording

- eval-b's dataset identity, before (`psql` in vcluster-eval-b):

```
Defaulted container "postgres" out of: postgres, vcluster-rewrite-hosts (init)
+---------------------------+-------+------+
|          dataset          | epoch | kind |
+---------------------------+-------+------+
| harbor-v1-20261223-a84012 |     1 | bind |
+---------------------------+-------+------+
(1 row)
```

- eval-b's order and request counts, before (`psql` in vcluster-eval-b):

```
Defaulted container "postgres" out of: postgres, vcluster-rewrite-hosts (init)
+--------+----------+
| orders | received |
+--------+----------+
|      8 |        8 |
+--------+----------+
(1 row)
```

- `KUBECONFIG=.vcluster/eval-a.kubeconfig scripts/k8s/deploy.sh upgrade --context eval-a --namespace orders --app-values ... eval-a-app.yaml` exit 0: >>> upgrade (maintenance): complete - revision 3, dispatch resumed
- deploy.sh upgrade wall time: 75.8s
- eval-a's dataset identity, after its upgrade (`psql` in vcluster-eval-a):

```
Defaulted container "postgres" out of: postgres, vcluster-rewrite-hosts (init)
+---------------------------+-------+------+
|          dataset          | epoch | kind |
+---------------------------+-------+------+
| harbor-v1-20261228-0ba5b3 |     1 | bind |
+---------------------------+-------+------+
(1 row)
```

- eval-b's dataset identity, after (`psql` in vcluster-eval-b):

```
Defaulted container "postgres" out of: postgres, vcluster-rewrite-hosts (init)
+---------------------------+-------+------+
|          dataset          | epoch | kind |
+---------------------------+-------+------+
| harbor-v1-20261223-a84012 |     1 | bind |
+---------------------------+-------+------+
(1 row)
```

- eval-b's order and request counts, after (`psql` in vcluster-eval-b):

```
Defaulted container "postgres" out of: postgres, vcluster-rewrite-hosts (init)
+--------+----------+
| orders | received |
+--------+----------+
|      8 |        8 |
+--------+----------+
(1 row)
```

- eval-b unmoved (dataset identity and counts byte-identical): True
