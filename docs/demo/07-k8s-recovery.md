# Demo 7: A worker killed after the ERP commits: the lease expires, a lookup confirms, one order

Video: [07-k8s-recovery.mp4](07-k8s-recovery.mp4). Recorded 2026-12-22 by scripts/demo/record_k8s.py against a kind cluster (context kind-oid, namespaces demo-k8s and demo-k8s-b); every command shown was run during the recording. Synthetic data only; no paid model or Datadog credential exists in these namespaces.

## Captions

- **0:00** The hard case: the ERP commits the order and the reply never arrives, because the worker dies at that exact moment. The sandbox can arm that fault deterministically.
- **0:09** Approved. The worker claims the submission, sends the create - and the sandbox holds the reply.
- **0:13** The sandbox's ground truth says the order EXISTS - and the worker just died holding the reply. No grace period, no goodbye.
- **0:19** The job is still leased to the dead worker. Nobody shortens a lease by hand - the runbook forbids it - so the replacement must wait the full two minutes out. Meanwhile, the evidence so far:
- **0:28** One attempt, no outcome: Harbor knows it sent something and never learned what happened. It will not guess, and it will not resend blindly.
- **0:35** The destination already has the order. Resending would duplicate it; doing nothing would lose the confirmation. The protocol does neither: it waits, then looks.
- **2:12** 119 seconds after the kill: the lease expired, a replacement worker reclaimed the SAME job with a higher fencing token, and confirmed by LOOKUP - it asked the ERP what happened instead of resending.
- **2:21** One order, one create request, one confirmed intent - in THIS recorded scenario. That is the claim: fenced at-least-once work with verified-once evidence, not "exactly-once".

## Facts read during the recording

- Armed drop_response_after_commit fault 1 for HOS-A39F5E8F3222EC3BFC5162FF754F8FC5
- Approved via the forwarded API
- Fault event ground truth: order_created=True order_id=SO-10002
- `kubectl --context kind-oid -n demo-k8s delete pod orders-order-intake-desk-worker-5d6ffd8496-rvrrr --grace-period=0 --force --wait=false` exit 0: pod "orders-order-intake-desk-worker-5d6ffd8496-rvrrr" force deleted from demo-k8s namespace
- SELECT state, attempts, (lease_until > now()) AS lease_live FROM jobs WHERE kind='submit' AND case_id=... (`psql` in demo-k8s):

```
+---------+----------+------------+
|  state  | attempts | lease_live |
+---------+----------+------------+
| running |        1 | t          |
+---------+----------+------------+
(1 row)
```

- attempt 1 and its (missing) outcome for this case (`psql` in demo-k8s):

```
+------------+---------------+----------------+
| attempt_no | fencing_token | classification |
+------------+---------------+----------------+
|          1 |             1 |                |
+------------+---------------+----------------+
(1 row)
```

- the destination's truth: the order this reply would have confirmed (`psql` in demo-k8s):

```
+--------------------------------------+----------+
|             external_ref             |    id    |
+--------------------------------------+----------+
| HOS-A39F5E8F3222EC3BFC5162FF754F8FC5 | SO-10002 |
+--------------------------------------+----------+
(1 row)
```

- Kill to confirmed: 119.2s (submission lease 120s, unshortened)
- the lookup that confirmed it: FOUND, verified, the order id (`psql` in demo-k8s):

```
+---------------+----------------+----------+----------+
| fencing_token | classification | verified | order_id |
+---------------+----------------+----------+----------+
|             2 | FOUND          | t        | SO-10002 |
+---------------+----------------+----------+----------+
(1 row)
```

- orders and create requests at the destination for this reference (`psql` in demo-k8s):

```
+--------+-----------------+
| orders | create_requests |
+--------+-----------------+
|      1 |               1 |
+--------+-----------------+
(1 row)
```

