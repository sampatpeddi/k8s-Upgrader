# GKE customer onboarding (customer runs these once)

You give the provider **no keys**. The provider's service account impersonates a limited service
account in your project, and you can remove access at any time.

Replace `PROJECT`, and `PROVIDER_SA` (given by the provider).

```bash
PROJECT=your-project-id
PROVIDER_SA=provider-upgrader@provider-project.iam.gserviceaccount.com
gcloud services enable container.googleapis.com iamcredentials.googleapis.com --project=$PROJECT

# 1. Limited service account
gcloud iam service-accounts create k8s-upgrader --project=$PROJECT
SA=k8s-upgrader@$PROJECT.iam.gserviceaccount.com

# 2. Read-only: cluster details and Kubernetes objects (no secrets)
gcloud projects add-iam-policy-binding $PROJECT --member=serviceAccount:$SA --role=roles/container.viewer

# 3. Let the provider impersonate it
gcloud iam service-accounts add-iam-policy-binding $SA --project=$PROJECT \
  --member=serviceAccount:$PROVIDER_SA --role=roles/iam.serviceAccountTokenCreator
```

Send the provider: project ID and `k8s-upgrader@PROJECT.iam.gserviceaccount.com`.

## During the approved upgrade window only

```bash
gcloud iam roles create k8sUpgrade --project=$PROJECT \
  --permissions=container.clusters.update,container.operations.get,container.operations.list
gcloud projects add-iam-policy-binding $PROJECT --member=serviceAccount:$SA \
  --role=projects/$PROJECT/roles/k8sUpgrade
```

If a node pool update fails with an `actAs` permission error, also grant
`roles/iam.serviceAccountUser` on the node service account, then remove it afterwards.

## After the upgrade

```bash
gcloud projects remove-iam-policy-binding $PROJECT --member=serviceAccount:$SA \
  --role=projects/$PROJECT/roles/k8sUpgrade
```

The cluster API endpoint must be reachable from where the tool runs (public endpoint, or add the
provider's IP to master authorized networks).
