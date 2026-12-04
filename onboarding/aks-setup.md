# AKS customer onboarding (customer runs these once)

The customer creates a service principal limited to the cluster's resource group, and sends the
provider the tenant ID, app (client) ID and secret through a secure channel. The customer can
delete the service principal at any time.

```bash
SUB=<subscription-id>
RG=<cluster-resource-group>
CLUSTER=<cluster-name>

# 1. Service principal with no roles yet
az ad sp create-for-rbac --name k8s-upgrader --skip-assignment
#   -> note appId (client id), password (client secret), tenant

# 2. Custom read role
cat > read-role.json <<EOF
{
  "Name": "K8s Upgrader Read",
  "Description": "Read AKS clusters for upgrade planning",
  "Actions": [
    "Microsoft.ContainerService/managedClusters/read",
    "Microsoft.ContainerService/managedClusters/agentPools/read",
    "Microsoft.ContainerService/managedClusters/upgradeProfiles/read",
    "Microsoft.ContainerService/managedClusters/listClusterUserCredential/action",
    "Microsoft.ContainerService/locations/operations/read"
  ],
  "AssignableScopes": ["/subscriptions/$SUB/resourceGroups/$RG"]
}
EOF
az role definition create --role-definition read-role.json
az role assignment create --assignee <appId> --role "K8s Upgrader Read" \
  --scope /subscriptions/$SUB/resourceGroups/$RG

# 3. Read access inside Kubernetes (clusters using Azure RBAC for Kubernetes)
az role assignment create --assignee <appId> \
  --role "Azure Kubernetes Service RBAC Reader" \
  --scope $(az aks show -g $RG -n $CLUSTER --query id -o tsv)
#    (clusters not using Azure RBAC: bind the service principal to the 'view' ClusterRole instead)
```

## During the approved upgrade window only

```bash
cat > write-role.json <<EOF
{
  "Name": "K8s Upgrader Write",
  "Description": "Upgrade AKS clusters and node pools",
  "Actions": [
    "Microsoft.ContainerService/managedClusters/write",
    "Microsoft.ContainerService/managedClusters/agentPools/write",
    "Microsoft.ContainerService/locations/operations/read",
    "Microsoft.Resources/subscriptions/operationresults/read"
  ],
  "AssignableScopes": ["/subscriptions/$SUB/resourceGroups/$RG"]
}
EOF
az role definition create --role-definition write-role.json
az role assignment create --assignee <appId> --role "K8s Upgrader Write" \
  --scope /subscriptions/$SUB/resourceGroups/$RG
```

After the upgrade: `az role assignment delete --assignee <appId> --role "K8s Upgrader Write"`.
If an operation fails with an authorization error, the message names the missing action; add it
to the custom role. The cluster must use managed identity (service-principal clusters are refused).
