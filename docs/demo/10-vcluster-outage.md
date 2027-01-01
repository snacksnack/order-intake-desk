# Demo 10: A database taken down inside one environment: readiness names it, nothing restarts

Video: [10-vcluster-outage.mp4](10-vcluster-outage.mp4). Recorded 2027-01-01 by scripts/demo/record_vcluster.py against the kind host (context kind-oid) and the live evaluation environments; every command shown was run during the recording. Synthetic data only; no paid model credential exists in any environment.

## Captions

- **0:00** A dependency fails inside one environment: eval-a's Harbor database goes away. The claim to check is not that nothing breaks - it is that the breakage is named, contained and undone.
- **0:11** Scale the database StatefulSet to zero - through eval-a's own API server. The host cluster is not touched.
- **0:29** Readiness fails and says why. The API Pod itself keeps running: liveness is process-only, so a dependency outage never becomes a restart storm.
- **0:35** Recovery is the reverse, and nothing needed repair in between.
- **0:45** Ready again, restart counts unchanged. The same behavior the Phase 1 acceptance suite pins down - here, inside a virtual cluster.

## Facts read during the recording

- `curl -s localhost:59441/readyz   # eval-a's API, before` exit 0: {"database":true,"object_store":true,"schema":true}
- `kubectl -n orders get pods -o custom-columns=NAME,RESTARTS  # eval-a` exit 0: orders-order-intake-desk-api-77f67fb7bc-94qhx   0
- `kubectl --kubeconfig .vcluster/eval-a.kubeconfig -n orders scale sts/demo-harbor-db --replicas=0` exit 0: statefulset.apps/demo-harbor-db scaled
- `curl -s localhost:59441/readyz   # during the outage` exit 0: {"database":false,"object_store":true,"schema":false}
- `kubectl ... scale sts/demo-harbor-db --replicas=1` exit 0: statefulset.apps/demo-harbor-db scaled
- `kubectl ... rollout status sts/demo-harbor-db` exit 0: partitioned roll out complete: 1 new pods have been updated...
- `curl -s localhost:59441/readyz   # after recovery` exit 0: 200
- `kubectl -n orders get pods -o custom-columns=NAME,RESTARTS  # unchanged` exit 0: orders-order-intake-desk-api-77f67fb7bc-94qhx   0
- API restart counts identical before/after: True
