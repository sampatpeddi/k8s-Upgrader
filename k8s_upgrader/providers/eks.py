"""Amazon EKS adapter. Customer access = cross-account IAM role + ExternalId."""
import os
import subprocess
import time

import boto3
from botocore.credentials import RefreshableCredentials
from botocore.session import get_session

from .. import analysis as A
from .base import Provider


class AwsContext:
    def __init__(self, region, role_arn=None, external_id=None, profile=None):
        self.region = region
        base = boto3.Session(profile_name=profile, region_name=region)
        if not role_arn:
            self.session = base
            return
        sts = base.client("sts")

        def refresh():
            kw = {"RoleArn": role_arn, "RoleSessionName": "k8s-upgrader", "DurationSeconds": 3600}
            if external_id:
                kw["ExternalId"] = external_id
            c = sts.assume_role(**kw)["Credentials"]
            return {"access_key": c["AccessKeyId"], "secret_key": c["SecretAccessKey"],
                    "token": c["SessionToken"], "expiry_time": c["Expiration"].isoformat()}

        creds = RefreshableCredentials.create_from_metadata(
            metadata=refresh(), refresh_using=refresh, method="sts-assume-role")
        bs = get_session()
        bs._credentials = creds
        bs.set_config_variable("region", region)
        self.session = boto3.Session(botocore_session=bs, region_name=region)

    def client(self, name):
        return self.session.client(name, region_name=self.region)

    def env(self):
        c = self.session.get_credentials().get_frozen_credentials()
        env = dict(os.environ)
        env.update(AWS_ACCESS_KEY_ID=c.access_key, AWS_SECRET_ACCESS_KEY=c.secret_key,
                   AWS_DEFAULT_REGION=self.region)
        if c.token:
            env["AWS_SESSION_TOKEN"] = c.token
        else:
            env.pop("AWS_SESSION_TOKEN", None)
        env.pop("AWS_PROFILE", None)
        return env


def _context(account, region):
    ext = account.get("external_id") or os.environ.get(account.get("external_id_env", ""), None)
    return AwsContext(region, account.get("role_arn"), ext, account.get("profile"))


def list_clusters(account):
    out = []
    for region in account["regions"]:
        ctx = _context(account, region)
        eks = ctx.client("eks")
        for name in eks.list_clusters()["clusters"]:
            v = eks.describe_cluster(name=name)["cluster"]["version"]
            out.append({"name": name, "location": region, "version": v})
    return out


class EksProvider(Provider):
    cloud, label = "eks", "Amazon EKS"

    def __init__(self, account, ref):
        self.name, self.region = ref["name"], ref["location"]
        self.ctx = _context(account, self.region)
        self.api = self.ctx.client("eks")
        self._cfg = None

    # -- basics
    def identity(self):
        return self.ctx.client("sts").get_caller_identity()["Arn"]

    def _cluster(self):
        return self.api.describe_cluster(name=self.name)["cluster"]

    def describe(self):
        c = self._cluster()
        return {"name": c["name"], "version": c["version"], "ok": c["status"] == "ACTIVE",
                "status": c["status"], "raw": c}

    def target_versions(self):
        try:
            res = self.api.describe_cluster_versions()["clusterVersions"]
            return [v["clusterVersion"] for v in res
                    if v.get("status") in ("STANDARD_SUPPORT", "EXTENDED_SUPPORT")]
        except Exception:
            return None

    def resolve_target(self, minor_version):
        return A.minor_str(minor_version)

    # -- cloud-specific checks and steps
    def _nodegroups(self):
        out = []
        for n in self.api.list_nodegroups(clusterName=self.name)["nodegroups"]:
            d = self.api.describe_nodegroup(clusterName=self.name, nodegroupName=n)["nodegroup"]
            out.append({"name": n, "version": d.get("version"), "amiType": d.get("amiType"),
                        "health": d.get("health", {}).get("issues", [])})
        return out

    def _addons(self):
        out = []
        for n in self.api.list_addons(clusterName=self.name)["addons"]:
            a = self.api.describe_addon(clusterName=self.name, addonName=n)["addon"]
            out.append({"name": n, "version": a["addonVersion"]})
        return out

    def checks(self, target, resolved):
        f, steps = [], []
        cluster = self._cluster()

        try:
            items = self.api.list_insights(clusterName=self.name,
                                           filter={"categories": ["UPGRADE_READINESS"]}).get("insights", [])
            for i in items:
                st = i["insightStatus"]["status"]
                if st in ("ERROR", "WARNING"):
                    d = self.api.describe_insight(clusterName=self.name, id=i["id"])["insight"]
                    f.append(A.finding(A.BLOCKER if st == "ERROR" else A.WARN,
                                       f"INSIGHT_{st}", d.get("recommendation") or "See EKS insights.",
                                       i["name"]))
        except Exception:
            f.append(A.finding(A.WARN, "INSIGHTS_UNAVAILABLE",
                               "Could not read EKS upgrade insights (missing permission?)."))

        try:
            subnets = cluster["resourcesVpcConfig"]["subnetIds"]
            for s in self.ctx.client("ec2").describe_subnets(SubnetIds=subnets)["Subnets"]:
                if s["AvailableIpAddressCount"] < 5:
                    f.append(A.finding(A.BLOCKER, "LOW_SUBNET_IPS",
                                       f"Only {s['AvailableIpAddressCount']} free IPs; EKS needs 5.",
                                       s["SubnetId"]))
        except Exception as e:
            f.append(A.finding(A.WARN, "SUBNET_CHECK_SKIPPED", str(e)[:200]))

        ngs = self._nodegroups()
        f += A.check_pool_skew([{"name": n["name"], "version": n["version"]} for n in ngs],
                               target, max_gap=3)
        for n in ngs:
            if n["health"]:
                f.append(A.finding(A.BLOCKER, "NODEGROUP_UNHEALTHY", f"Issues: {n['health']}", n["name"]))
            if n["amiType"] == "CUSTOM":
                f.append(A.finding(A.WARN, "CUSTOM_AMI",
                                   "Custom AMI nodegroup: roll it manually with a new launch template.",
                                   n["name"]))
        if self.api.list_fargate_profiles(clusterName=self.name).get("fargateProfileNames"):
            f.append(A.finding(A.INFO, "FARGATE", "Fargate pods restart to pick up the new version."))

        for a in self._addons():
            res = self.api.describe_addon_versions(addonName=a["name"], kubernetesVersion=target)["addons"]
            compat = res[0]["addonVersions"] if res else []
            if not compat:
                f.append(A.finding(A.WARN, "ADDON_NO_TARGET_VERSION",
                                   "No version listed for target; check manually.", a["name"]))
            elif A.addon_needs_update(a["version"], compat):
                steps.append({"type": "addon", "name": a["name"], "from": a["version"],
                              "to": A.pick_addon_version(compat, target)})
        for n in ngs:
            if n["version"] != target and n["amiType"] != "CUSTOM":
                steps.append({"type": "nodegroup", "name": n["name"], "from": n["version"], "to": target})
        return f, steps

    # -- execution
    def step_done(self, step, target):
        t = step["type"]
        if t == "control_plane":
            return self._cluster()["version"] == target
        if t == "nodegroup":
            return next(n for n in self._nodegroups() if n["name"] == step["name"])["version"] == target
        if t == "addon":
            return any(a["name"] == step["name"] and a["version"] == step["to"] for a in self._addons())
        return False

    def run_step(self, step, target, log=print):
        t = step["type"]
        if t == "control_plane":
            u = self.api.update_cluster_version(name=self.name, version=target)["update"]["id"]
            self._wait(u, log=log)
        elif t == "addon":
            u = self.api.update_addon(clusterName=self.name, addonName=step["name"],
                                      addonVersion=step["to"], resolveConflicts="PRESERVE")["update"]["id"]
            self._wait(u, addon=step["name"], log=log)
        elif t == "nodegroup":
            # Managed rolling update: respects PodDisruptionBudgets, never forced.
            u = self.api.update_nodegroup_version(clusterName=self.name,
                                                  nodegroupName=step["name"])["update"]["id"]
            self._wait(u, nodegroup=step["name"], timeout_min=180, log=log)

    def _wait(self, update_id, nodegroup=None, addon=None, timeout_min=90, log=print):
        deadline = time.time() + timeout_min * 60
        while time.time() < deadline:
            kw = {"name": self.name, "updateId": update_id}
            if nodegroup:
                kw["nodegroupName"] = nodegroup
            if addon:
                kw["addonName"] = addon
            u = self.api.describe_update(**kw)["update"]
            if u["status"] == "Successful":
                return
            if u["status"] in ("Failed", "Cancelled"):
                raise RuntimeError(f"EKS update {u['status']}: {u.get('errors')}")
            log(f"    ... {u['status']}")
            time.sleep(30)
        raise TimeoutError(f"EKS update {update_id} did not finish in {timeout_min} min")

    def kube_access(self, workdir):
        cfg = os.path.join(workdir, "kubeconfig")
        if not os.path.exists(cfg):
            p = subprocess.run(["aws", "eks", "update-kubeconfig", "--name", self.name,
                                "--region", self.region, "--kubeconfig", cfg],
                               env=self.ctx.env(), capture_output=True, text=True, timeout=120)
            if p.returncode:
                raise RuntimeError(f"update-kubeconfig failed: {p.stderr.strip()[-300:]}")
        return ["--kubeconfig", cfg], self.ctx.env()
