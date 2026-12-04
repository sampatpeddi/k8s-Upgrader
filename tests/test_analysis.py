import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from k8s_upgrader import analysis as A  # noqa: E402
from k8s_upgrader import executor  # noqa: E402
from k8s_upgrader.preflight import build_plan  # noqa: E402
from k8s_upgrader.providers.base import Provider  # noqa: E402


def meta(name, ns="app", owner=True):
    m = {"name": name, "namespace": ns}
    if owner:
        m["ownerReferences"] = [{"kind": "ReplicaSet"}]
    return m


def deploy(name, replicas, ready=None, probe=True):
    c = {"name": "c"}
    if probe:
        c["readinessProbe"] = {"httpGet": {"path": "/"}}
    return {"metadata": meta(name), "spec": {"replicas": replicas,
            "template": {"spec": {"containers": [c]}}},
            "status": {"readyReplicas": replicas if ready is None else ready}}


def codes(findings):
    return {f["code"] for f in findings}


class VersionTests(unittest.TestCase):
    def test_one_minor_ok(self):
        self.assertEqual(A.check_version_step("1.33", "1.34", ["1.34"]), [])

    def test_skip_downgrade_unavailable(self):
        self.assertIn("MULTI_MINOR", codes(A.check_version_step("1.32", "1.34")))
        self.assertIn("TARGET_NOT_NEWER", codes(A.check_version_step("1.34", "1.33")))
        self.assertIn("TARGET_UNAVAILABLE", codes(A.check_version_step("1.35", "1.36", ["1.35"])))

    def test_cloud_style_versions(self):
        self.assertEqual(A.check_version_step("1.33.5-gke.1080000", "1.34", ["1.34"]), [])
        self.assertTrue(A.same_minor("1.33.5-gke.100", "1.33"))

    def test_resolve_picks_newest_patch(self):
        gke = ["1.34.1-gke.900", "1.33.5-gke.1080000", "1.33.5-gke.200", "1.33.4-gke.9999999"]
        self.assertEqual(A.resolve_minor_version(gke, "1.33"), "1.33.5-gke.1080000")
        self.assertEqual(A.resolve_minor_version(["1.33.9", "1.33.10"], "1.33"), "1.33.10")
        self.assertIsNone(A.resolve_minor_version(["1.33.1"], "1.36"))

    def test_skew(self):
        pools = [{"name": "old", "version": "1.28"}, {"name": "edge", "version": "1.29"}]
        got = {f["subject"]: f["code"] for f in A.check_pool_skew(pools, "1.32", max_gap=3)}
        self.assertEqual(got, {"old": "NODEPOOL_TOO_OLD", "edge": "NODEPOOL_SKEW_LIMIT"})
        self.assertEqual(A.check_pool_skew([{"name": "x", "version": "1.31"}], "garbage"), [])


class WorkloadTests(unittest.TestCase):
    def checks(self, **kw):
        base = dict(nodes=[], deployments=[], statefulsets=[], pdbs=[], pods=[])
        base.update(kw)
        return A.analyze_workloads(**base)

    def test_pdb_blocker(self):
        pdb = {"metadata": meta("p"), "status": {"expectedPods": 2, "disruptionsAllowed": 0}}
        self.assertIn("PDB_BLOCKS_DRAIN", codes(self.checks(pdbs=[pdb])))

    def test_single_replica_warn_then_strict_blocker(self):
        f = self.checks(deployments=[deploy("web", 1)])
        self.assertEqual([x["severity"] for x in f if x["code"] == "SINGLE_REPLICA"], ["WARN"])
        self.assertTrue(A.has_blockers(
            A.analyze_workloads([], [deploy("web", 1)], [], [], [], strict=True)))

    def test_ha_deploy_clean(self):
        self.assertEqual(self.checks(deployments=[deploy("web", 3)]), [])

    def test_missing_probe_and_bare_pod(self):
        f = self.checks(deployments=[deploy("web", 3, probe=False)],
                        pods=[{"metadata": meta("lone", owner=False),
                               "status": {"phase": "Running", "containerStatuses": [{"ready": True}]}}])
        self.assertEqual(codes(f), {"NO_READINESS_PROBE", "BARE_POD"})

    def test_unhealthy_pod_is_warning_only(self):
        p = {"metadata": meta("bad"), "status": {"phase": "Running", "containerStatuses": [
            {"ready": False, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}]}}
        f = self.checks(pods=[p])
        self.assertEqual(codes(f), {"PREEXISTING_UNHEALTHY"})
        self.assertFalse(A.has_blockers(f))

    def test_removed_api_detection(self):
        text = ('apiserver_requested_deprecated_apis{group="policy",removed_release="1.25",'
                'resource="podsecuritypolicies",version="v1beta1"} 1\n'
                'apiserver_requested_deprecated_apis{group="x",removed_release="1.40",'
                'resource="later",version="v1"} 1\n'
                'apiserver_requested_deprecated_apis{group="y",removed_release="",'
                'resource="noinfo",version="v1"} 1\n')
        f = A.removed_apis_in_use(text, "1.34")
        self.assertEqual([x["subject"] for x in f], ["policy/v1beta1/podsecuritypolicies"])


class BaselineTests(unittest.TestCase):
    def test_regression_detection(self):
        base = A.workload_baseline([deploy("web", 3), deploy("broken", 2, ready=0)], [])
        self.assertEqual(A.regressions(base, base), [])
        worse = A.workload_baseline([deploy("web", 3, ready=1), deploy("broken", 2, ready=0)], [])
        self.assertEqual(len(A.regressions(base, worse)), 1)
        gone = A.workload_baseline([deploy("broken", 2, ready=0)], [])
        self.assertIn("no longer exists", A.regressions(base, gone)[0])


# ---------------------------------------------------------------- fakes: full flow
NODE = {"metadata": {"name": "n1"}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}


class FakeKube:
    def __init__(self, deployments, pdbs=(), metrics=""):
        self.data = {"nodes": [NODE], "deployments": list(deployments), "statefulsets": [],
                     "pdb": list(pdbs), "pods": []}
        self.metrics = metrics

    def items(self, resource, namespaced=True):
        return self.data[resource]

    def raw(self, path):
        return self.metrics

    def snapshot(self):
        d = self.data
        return {"nodes": d["nodes"], "deployments": d["deployments"], "statefulsets": [],
                "pdbs": d["pdb"], "pods": []}


class FakeProvider(Provider):
    def __init__(self, kube=None, break_after=None):
        self.versions = {"cp": "1.33", "pool-a": "1.33"}
        self.ran, self.kube, self.break_after = [], kube, break_after

    def describe(self):
        return {"name": "c", "version": self.versions["cp"], "ok": True, "status": "ACTIVE"}

    def target_versions(self):
        return ["1.34"]

    def resolve_target(self, m):
        return m

    def checks(self, target, resolved):
        return [], [{"type": "nodegroup", "name": "pool-a", "from": "1.33", "to": "1.34"}]

    def step_done(self, step, target):
        key = "cp" if step["type"] == "control_plane" else step["name"]
        return self.versions[key] == target

    def run_step(self, step, target, log=print):
        key = "cp" if step["type"] == "control_plane" else step["name"]
        self.versions[key] = target
        self.ran.append(step["type"])
        if self.break_after == step["type"]:
            self.kube.data["deployments"] = [deploy("web", 3, ready=1)]


class FakeClock:
    now = 0

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s


class FlowTests(unittest.TestCase):
    def setUp(self):
        executor.time = FakeClock()
        self.audit = executor.Audit(os.path.join(tempfile.mkdtemp(), "audit.jsonl"))

    def test_clean_plan_and_run(self):
        kube = FakeKube([deploy("web", 3)])
        prov = FakeProvider(kube)
        plan = build_plan(prov, kube, "1.34")
        self.assertFalse(A.has_blockers(plan["findings"]))
        self.assertEqual([s["type"] for s in plan["steps"]], ["control_plane", "nodegroup"])
        executor.run(plan, prov, kube, self.audit, confirm=lambda t: True, log=lambda *a: None)
        self.assertEqual(prov.ran, ["control_plane", "nodegroup"])
        executor.run(plan, prov, kube, self.audit, confirm=lambda t: True, log=lambda *a: None)
        self.assertEqual(prov.ran, ["control_plane", "nodegroup"])  # resumed run does nothing

    def test_blockers_found(self):
        pdb = {"metadata": meta("p"), "status": {"expectedPods": 2, "disruptionsAllowed": 0}}
        metrics = ('apiserver_requested_deprecated_apis{group="g",removed_release="1.34",'
                   'resource="r",version="v1beta1"} 1')
        plan = build_plan(FakeProvider(), FakeKube([deploy("web", 3)], [pdb], metrics), "1.34")
        self.assertEqual(codes(plan["findings"]), {"PDB_BLOCKS_DRAIN", "REMOVED_API_IN_USE"})

    def test_health_regression_stops_run(self):
        kube = FakeKube([deploy("web", 3)])
        prov = FakeProvider(kube, break_after="control_plane")
        plan = build_plan(prov, kube, "1.34")
        with self.assertRaises(executor.GateFailed):
            executor.run(plan, prov, kube, self.audit, confirm=lambda t: True, log=lambda *a: None)
        self.assertEqual(prov.ran, ["control_plane"])  # node pool step never started

    def test_declined_step_stops(self):
        kube = FakeKube([deploy("web", 3)])
        prov = FakeProvider(kube)
        plan = build_plan(prov, kube, "1.34")
        with self.assertRaises(SystemExit):
            executor.run(plan, prov, kube, self.audit, confirm=lambda t: False, log=lambda *a: None)
        self.assertEqual(prov.ran, [])


if __name__ == "__main__":
    unittest.main()
