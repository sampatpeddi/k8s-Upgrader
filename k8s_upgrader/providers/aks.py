"""Azure AKS adapter. Customer access = service principal with a custom role on the cluster's resource group."""
import json
import os
import subprocess
import time

from azure.identity import ClientSecretCredential, DefaultAzureCredential
from azure.mgmt.containerservice import ContainerServiceClient

from .. import analysis as A
from .base import Provider

AKS_AAD_SCOPE = "6dae42f8-4368-4678-94ff-3960e28e3630/.default"  # AKS AAD server app


def _credential(account):
    secret = account.get("client_secret") or os.environ.get(account.get("client_secret_env", ""), None)
    if account.get("client_id") and secret:
        return ClientSecretCredential(account["tenant_id"], account["client_id"], secret)
    return DefaultAzureCredential()


def list_clusters(account):
    client = ContainerServiceClient(_credential(account), account["subscription_id"])
    out = []
    for mc in client.managed_clusters.list():
        rg = mc.id.split("/resourceGroups/")[1].split("/")[0]
        out.append({"name": mc.name, "location": mc.location, "resource_group": rg,
                    "version": mc.current_kubernetes_version or mc.kubernetes_version})
    return out


class AksProvider(Provider):
    cloud, label = "aks", "Azure AKS"

    def __init__(self, account, ref):
        self.account = account
        self.name, self.rg = ref["name"], ref["resource_group"]
        self.cred = _credential(account)
        self.client = ContainerServiceClient(self.cred, account["subscription_id"])

    def identity(self):
        return self.account.get("client_id") or "default-azure-credential"

    def _cluster(self):
        return self.client.managed_clusters.get(self.rg, self.name)

    @staticmethod
    def _version(mc):
        return mc.current_kubernetes_version or mc.kubernetes_version

    def describe(self):
        mc = self._cluster()
        running = (mc.power_state is None) or mc.power_state.code == "Running"
        ok = mc.provisioning_state == "Succeeded" and running
        return {"name": mc.name, "version": self._version(mc), "ok": ok,
                "status": mc.provisioning_state, "raw": mc}

    def _upgrades(self):
        prof = self.client.managed_clusters.get_upgrade_profile(self.rg, self.name)
        return [u.kubernetes_version for u in (prof.control_plane_profile.upgrades or [])
                if not u.is_preview]

    def target_versions(self):
        try:
            return sorted({A.minor_str(v) for v in self._upgrades()})
        except Exception:
            return None

    def resolve_target(self, minor_version):
        try:
            return A.resolve_minor_version(self._upgrades(), minor_version)
        except Exception:
            return None

    def checks(self, target, resolved):
        f, steps = [], []
        mc = self._cluster()
        sp = mc.service_principal_profile
        if sp and sp.client_id and sp.client_id != "msi":
            f.append(A.finding(A.BLOCKER, "SERVICE_PRINCIPAL_CLUSTER",
                               "Cluster uses a service principal; this tool only supports "
                               "managed-identity clusters (updating would need the secret)."))
        if mc.api_server_access_profile and mc.api_server_access_profile.enable_private_cluster:
            f.append(A.finding(A.WARN, "PRIVATE_CLUSTER",
                               "Private cluster: run this tool from inside the VNet, otherwise "
                               "application health checks cannot reach the API."))
        ch = mc.auto_upgrade_profile.upgrade_channel if mc.auto_upgrade_profile else None
        if ch and ch != "none":
            f.append(A.finding(A.WARN, "AUTO_UPGRADE_ON",
                               f"Auto-upgrade channel '{ch}' is enabled and could change versions "
                               "during the run."))

        pools = [{"name": p.name, "version": p.current_orchestrator_version or p.orchestrator_version}
                 for p in mc.agent_pool_profiles]
        f += A.check_pool_skew(pools, target, max_gap=2)
        for p in mc.agent_pool_profiles:
            if p.provisioning_state not in (None, "Succeeded"):
                f.append(A.finding(A.BLOCKER, "NODEPOOL_NOT_READY", f"State {p.provisioning_state}.", p.name))
            if p.mode == "System" and (p.count or 0) < 2:
                f.append(A.finding(A.WARN, "SINGLE_NODE_SYSTEM_POOL",
                                   "System pool has fewer than 2 nodes; system pods will be disrupted.",
                                   p.name))
            surge = p.upgrade_settings.max_surge if p.upgrade_settings else None
            if not surge or surge in ("0", "0%"):
                f.append(A.finding(A.WARN, "NO_SURGE",
                                   "No max surge configured; set e.g. 33% so new nodes are added "
                                   "before old ones are drained.", p.name))
            cur = p.current_orchestrator_version or p.orchestrator_version
            if not A.same_minor(cur, target):
                steps.append({"type": "nodegroup", "name": p.name, "from": cur, "to": resolved})
        return f, steps

    def step_done(self, step, target):
        mc = self._cluster()
        if step["type"] == "control_plane":
            return A.same_minor(self._version(mc), target)
        return any(p.name == step["name"] and
                   A.same_minor(p.current_orchestrator_version or p.orchestrator_version, target)
                   for p in mc.agent_pool_profiles)

    def run_step(self, step, target, log=print):
        if step["type"] == "control_plane":
            mc = self._cluster()
            mc.kubernetes_version = step["to"]
            # Pin node pools at their current version so only the control plane moves.
            for p in mc.agent_pool_profiles:
                p.orchestrator_version = p.current_orchestrator_version or p.orchestrator_version
            poller = self.client.managed_clusters.begin_create_or_update(self.rg, self.name, mc)
        else:
            pool = self.client.agent_pools.get(self.rg, self.name, step["name"])
            cp = self._version(self._cluster())
            pool.orchestrator_version = cp if A.same_minor(cp, target) else step["to"]
            poller = self.client.agent_pools.begin_create_or_update(
                self.rg, self.name, step["name"], pool)
        deadline = time.time() + (180 if step["type"] == "nodegroup" else 90) * 60
        while not poller.done():
            if time.time() > deadline:
                raise TimeoutError("AKS operation did not finish in time")
            log("    ... in progress")
            poller.wait(30)
        poller.result()  # raises if the operation failed

    def kube_access(self, workdir):
        cfg = os.path.join(workdir, "kubeconfig")
        mc = self._cluster()
        if not os.path.exists(cfg):
            kc = self.client.managed_clusters.list_cluster_user_credentials(
                self.rg, self.name).kubeconfigs[0].value
            if isinstance(kc, str):
                kc = kc.encode()
            with open(cfg, "wb") as fh:
                fh.write(kc)
        if not mc.aad_profile:
            return ["--kubeconfig", cfg], dict(os.environ)
        # Azure AD clusters: use our own AAD token instead of the kubelogin plugin.
        p = subprocess.run(["kubectl", "config", "view", "--raw", "-o", "json", "--kubeconfig", cfg],
                           capture_output=True, text=True, timeout=60)
        cl = json.loads(p.stdout)["clusters"][0]["cluster"]
        ca = os.path.join(workdir, "ca.crt")
        if "certificate-authority-data" in cl:
            import base64
            with open(ca, "wb") as fh:
                fh.write(base64.b64decode(cl["certificate-authority-data"]))
        token = self.cred.get_token(AKS_AAD_SCOPE).token
        return (["--server", cl["server"], "--certificate-authority", ca, "--token", token],
                dict(os.environ))
