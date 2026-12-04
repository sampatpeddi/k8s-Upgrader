# K8s Upgrader (EKS, GKE, AKS)

Upgrade a customer's managed Kubernetes cluster from one version to the next, with checks that
protect the applications running on it.

You do: **1) pick the cloud, 2) pick the customer account, 3) pick the cluster and target version.**
The tool discovers the current version, plans, asks for approval, upgrades step by step and writes
a report.

## Install

Python 3.9+, `kubectl`, plus the CLI/SDK for the clouds you serve:
```
pip install boto3                                     # EKS  (also needs AWS CLI v2)
pip install google-cloud-container google-auth        # GKE
pip install azure-identity azure-mgmt-containerservice  # AKS
pip install anthropic                                 # optional: plain-English report summary
```
Copy `accounts.example.json` to `accounts.json` and add one entry per customer account.
Secrets are never stored in it; use `external_id_env` / `client_secret_env` environment variables.

## Customer onboarding (one-time, customer side)

| Cloud | What the customer does | Access model |
| --- | --- | --- |
| EKS | Deploy `onboarding/eks-customer-role.yaml` | Cross-account IAM role + ExternalId |
| GKE | Run the commands in `onboarding/gke-setup.md` | Service account you impersonate, no keys shared |
| AKS | Run the commands in `onboarding/aks-setup.md` | Service principal limited to the resource group |

All three start **read-only**. Upgrade permission is enabled only for the approved window and removed
afterwards.

## Using it

```
python -m k8s_upgrader wizard                 # interactive: cloud -> account -> cluster -> target -> plan
python -m k8s_upgrader clusters --account acme-prod
python -m k8s_upgrader plan --account acme-prod --cluster web --location eu-central-1 --target 1.34
python -m k8s_upgrader apply --plan runs/web-.../plan.json --approval-ref TICKET-1           # dry run
python -m k8s_upgrader apply --plan runs/web-.../plan.json --approval-ref TICKET-1 --apply   # real
```
(`--location` is the AWS region, GKE region/zone, or Azure region; AKS also needs `--resource-group`.)
`plan` never changes anything and exits with code 2 if blockers exist. Send `report-plan.md` to the
customer, get written approval, then `apply`. Send them `report-final.md` and `audit.jsonl` afterwards.

## What protects the applications (same on every cloud)

Stops before starting if: a node is not Ready, a PodDisruptionBudget allows 0 disruptions, bare pods
exist (they would be deleted, not recreated), a removed Kubernetes API is still being called, the
version step is invalid or not offered, or a node pool is unhealthy.
Warns about: single-replica workloads (`--strict` makes them blockers), no readiness probes, already
unhealthy pods, Karpenter, auto-upgrade being on, zonal GKE control planes (API outage during upgrade).

While upgrading: records readiness of every Deployment/StatefulSet beforehand, checks after each step
and stops if it drops; node pools use the cloud's rolling/surge upgrade, which respects PDBs and is
never forced; finished steps are skipped so a stopped run can be resumed; everything goes in the audit log.

## Honest limits

- **Untested against real clouds.** The shared safety logic and the plan/apply flow are covered by
  16 offline tests (`python3 tests/test_analysis.py`). The EKS, GKE and AKS API calls have not been
  run against real clusters. Test each on a throwaway cluster first and expect small fixes.
- **No promise of zero impact.** Control plane upgrades can't be rolled back on any cloud. Apps with one
  replica, no probes, or no PDB can still see downtime; the tool tells the customer before it starts.
- **Rolling upgrades only.** Blue/green node pools are not built yet.
- **Not covered:** EKS self-managed nodes, Karpenter nodes, Helm-installed controllers, Terraform/IaC
  drift (update the IaC afterwards), AKS service-principal clusters, private clusters unless you run
  the tool from inside the network.
- **Check cloud docs for skew limits.** Node-version lag limits used (EKS 3, GKE 2, AKS 2) are
  conservative defaults.
- **AKS control plane step** pins node pools at their current version and updates the cluster object;
  verify this behaviour on a test cluster before selling.
