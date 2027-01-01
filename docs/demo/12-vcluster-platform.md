# Demo 12: Self-service: an environment deleted and reprovisioned from the platform template

Video: [12-vcluster-platform.mp4](12-vcluster-platform.mp4). Recorded 2027-01-01 by scripts/demo/record_vcluster.py against the kind host (context kind-oid) and the live evaluation environments; every command shown was run during the recording. Synthetic data only; no paid model credential exists in any environment.

## Captions

- **0:00** Provisioning an environment was a script. With vCluster Platform it is a template: the same charts wrapped as platform Apps, parameters for the rest - on the free tier.
- **0:09** Environments are disposable, so prove it: delete the platform environment entirely - control plane, databases, object store, dataset - and reprovision it from the template.
- **0:40** Gone. Now one command: create from the template, let the platform converge the four Apps, then bind the dataset and run the smoke checks.
- **2:02** A complete environment - virtual cluster, three application releases, generated credentials, bound dataset, smoke-tested - in 77 seconds.
- **2:10** The platform's view of the same thing - the template, its parameters, and the environment it produced.
- **2:21** eval-c, running, in project default - created from the oid-eval-env template. The form asks for an environment name and ports; the Apps do what the runbook used to.
- **2:29** Templates, Apps and reconciliation on the free tier; day-1 operations stay with the same deploy.sh as every other path. Phase 2 complete - evidence in phase2-acceptance.md.

## Facts read during the recording

- `vcluster platform list vclusters` exit 0: [0;1;37m07:33:54 [0m[0;1;36minfo [0mIf you want to see them, run: 'vcluster list --driver helm' or 'vcluster use driver helm' to change the default
- `scripts/k8s/platform.sh cleanup --context kind-oid --env eval-c` exit 0: ==> environment eval-c removed (platform, apps, template and other environments untouched)
- `scripts/k8s/platform.sh provision --context kind-oid --env eval-c` exit 0: ==> provision complete in 77s
- platform.sh provision wall time: 77.5s
- `helm --kubeconfig .vcluster/eval-c.kubeconfig list -n orders` exit 0: orders         	orders   	1       	2027-01-01 12:35:31.120132384 +0000 UTC	deployed	order-intake-desk-0.1.0	2026.12    
