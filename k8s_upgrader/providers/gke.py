"""Google GKE adapter. Customer access = service account the provider impersonates (no keys shared)."""
import base64
import os
import re
import time

import google.auth
from google.auth import impersonated_credentials
from google.auth.transport.requests import Request
from google.cloud import container_v1

from .. import analysis as A
from .base import Provider

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


def _credentials(account):
    if account.get("service_account_file"):
        from google.oauth2 import service_account
        base = service_account.Credentials.from_service_account_file(
            account["service_account_file"], scopes=SCOPES)
    else:
        base, _ = google.auth.default(scopes=SCOPES)
    target = account.get("impersonate_service_account")
    if target:
        return impersonated_credentials.Credentials(
            source_credentials=base, target_principal=target, target_scopes=SCOPES, lifetime=3600)
    return base


def list_clusters(account):
    client = container_v1.ClusterManagerClient(credentials=_credentials(account))
    res = client.list_clusters(parent=f"projects/{account['project']}/locations/-")
    return [{"name": c.name, "location": c.location, "version": c.current_master_version}
            for c in res.clusters]


class GkeProvider(Provider):
    cloud, label = "gke", "Google GKE"

    def __init__(self, account, ref):
        self.account = account
        self.project, self.location, self.name = account["project"], ref["location"], ref["name"]
        self.creds = _credentials(account)
        self.client = container_v1.ClusterManagerClient(credentials=self.creds)
        self.path = f"projects/{self.project}/locations/{self.location}/clusters/{self.name}"

    def identity(self):
        return self.account.get("impersonate_service_account") or "application-default-credentials"

    def _cluster(self):
        return self.client.get_cluster(name=self.path)

    def describe(self):
        c = self._cluster()
        return {"name": c.name, "version": c.current_master_version,
                "ok": c.status.name == "RUNNING", "status": c.status.name, "raw": c}

    def _full_versions(self, c=None):
        c = c or self._cluster()
        cfg = self.client.get_server_config(name=f"projects/{self.project}/locations/{self.location}")
        if c.release_channel.channel.value != 0:
            for ch in cfg.channels:
                if ch.channel == c.release_channel.channel:
                    return list(ch.valid_versions)
        return list(cfg.valid_master_versions)

    def target_versions(self):
        try:
            return sorted({A.minor_str(v) for v in self._full_versions()})
        except Exception:
            return None

    def resolve_target(self, minor_version):
        try:
            return A.resolve_minor_version(self._full_versions(), minor_version)
        except Exception:
            return None

    def checks(self, target, resolved):
        f, steps = [], []
        c = self._cluster()
        zonal = re.search(r"-[a-z]$", self.location) is not None
        if zonal:
            f.append(A.finding(A.WARN, "ZONAL_CONTROL_PLANE",
                               "Zonal cluster: the Kubernetes API is unavailable for several minutes "
                               "during the control plane upgrade. Running workloads keep running but "
                               "cannot be changed or scaled. Regional clusters avoid this."))
        if c.autopilot.enabled:
            f.append(A.finding(A.INFO, "AUTOPILOT",
                               "Autopilot cluster: Google upgrades nodes itself after the control plane."))
            return f, steps

        pools = [{"name": p.name, "version": p.version} for p in c.node_pools]
        f += A.check_pool_skew(pools, target, max_gap=2)
        for p in c.node_pools:
            if p.status.name != "RUNNING":
                f.append(A.finding(A.BLOCKER, "NODEPOOL_NOT_RUNNING", f"Status {p.status.name}.", p.name))
            us = p.upgrade_settings
            if us.max_unavailable > 0:
                f.append(A.finding(A.WARN, "NODEPOOL_UNAVAILABLE_ALLOWED",
                                   f"Upgrade may take {us.max_unavailable} node(s) offline at once. "
                                   "Set maxUnavailable=0 and maxSurge=1 for safer surge upgrades.", p.name))
            if not A.same_minor(p.version, target):
                steps.append({"type": "nodegroup", "name": p.name, "from": p.version, "to": resolved})
        if c.release_channel.channel.value != 0:
            f.append(A.finding(A.INFO, "RELEASE_CHANNEL",
                               f"Cluster is on release channel {c.release_channel.channel.name}; "
                               "automatic upgrades may also run. Consider a maintenance exclusion "
                               "during the window."))
        return f, steps

    def step_done(self, step, target):
        c = self._cluster()
        if step["type"] == "control_plane":
            return A.same_minor(c.current_master_version, target)
        return any(p.name == step["name"] and A.same_minor(p.version, target) for p in c.node_pools)

    def run_step(self, step, target, log=print):
        c = self._cluster()
        if step["type"] == "control_plane":
            op = self.client.update_master(request={"name": self.path, "master_version": step["to"]})
        else:
            pool = next(p for p in c.node_pools if p.name == step["name"])
            # Match the control plane's exact version once it has been upgraded.
            version = c.current_master_version if A.same_minor(c.current_master_version, target) \
                else step["to"]
            op = self.client.update_node_pool(request={
                "name": f"{self.path}/nodePools/{pool.name}",
                "node_version": version,
                "image_type": pool.config.image_type or "COS_CONTAINERD"})
        self._wait(op.name, timeout_min=180 if step["type"] == "nodegroup" else 60, log=log)

    def _wait(self, op_id, timeout_min, log=print):
        name = f"projects/{self.project}/locations/{self.location}/operations/{op_id}"
        deadline = time.time() + timeout_min * 60
        while time.time() < deadline:
            o = self.client.get_operation(name=name)
            if o.status.name == "DONE":
                if o.error.code:
                    raise RuntimeError(f"GKE operation failed: {o.error.message}")
                return
            log(f"    ... {o.status.name}")
            time.sleep(30)
        raise TimeoutError(f"GKE operation {op_id} did not finish in {timeout_min} min")

    def kube_access(self, workdir):
        c = self._cluster()
        if not self.creds.valid:
            self.creds.refresh(Request())
        ca = os.path.join(workdir, "ca.crt")
        with open(ca, "wb") as fh:
            fh.write(base64.b64decode(c.master_auth.cluster_ca_certificate))
        return (["--server", f"https://{c.endpoint}", "--certificate-authority", ca,
                 "--token", self.creds.token], dict(os.environ))
