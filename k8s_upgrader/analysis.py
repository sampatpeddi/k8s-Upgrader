"""Cloud-independent safety analysis (no cloud or kubectl calls, easy to test).

Kubernetes inputs are the `items` lists from `kubectl get ... -o json`.
Every check returns findings: {severity, code, message, subject}.
BLOCKER findings stop the upgrade. WARN findings are shown to the customer.
"""
import re

BLOCKER, WARN, INFO = "BLOCKER", "WARN", "INFO"
BAD_WAITING = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull",
               "CreateContainerConfigError"}


def finding(severity, code, message, subject=""):
    return {"severity": severity, "code": code, "message": message, "subject": subject}


def has_blockers(findings):
    return any(f["severity"] == BLOCKER for f in findings)


# ------------------------------------------------------------------ versions
def minor(version):
    return int(str(version).split(".")[1])


def minor_str(version):
    """'1.33.5-gke.100' -> '1.33'"""
    return ".".join(str(version).split(".")[:2])


def same_minor(a, b):
    return minor_str(a) == minor_str(b)


def version_key(version):
    """Sortable key: '1.33.5-gke.1080000' -> (1, 33, 5, 1080000)."""
    return tuple(int(n) for n in re.findall(r"\d+", str(version)))


def resolve_minor_version(candidates, target_minor):
    """Newest full version in `candidates` that belongs to minor `target_minor`."""
    wanted = minor_str(target_minor)
    matches = [v for v in candidates if minor_str(v) == wanted]
    return max(matches, key=version_key) if matches else None


def check_version_step(current, target, available=None):
    """`available` = list of minor versions the cloud offers (e.g. ['1.33', '1.34'])."""
    try:
        c, t = minor(current), minor(target)
    except (IndexError, ValueError):
        return [finding(BLOCKER, "BAD_VERSION", f"Cannot parse {current!r} -> {target!r}")]
    out = []
    if t <= c:
        out.append(finding(BLOCKER, "TARGET_NOT_NEWER",
                           f"Target {target} is not newer than current {current}."))
    elif t > c + 1:
        out.append(finding(BLOCKER, "MULTI_MINOR",
                           f"Upgrade one minor version at a time. Upgrade to "
                           f"1.{c + 1} first, then continue."))
    if available is not None and minor_str(target) not in available:
        out.append(finding(BLOCKER, "TARGET_UNAVAILABLE",
                           f"Version {target} is not offered by the cloud for this cluster."))
    return out


def check_pool_skew(pools, target, max_gap=3):
    """Node versions may lag the control plane by at most `max_gap` minor versions.
    (EKS 3, GKE 2, AKS 2 used here: conservative, verify against current cloud docs.)"""
    out = []
    try:
        t = minor(target)
    except (IndexError, ValueError):
        return out
    for p in pools:
        v = p.get("version")
        if not v:
            continue
        gap = t - minor(v)
        if gap > max_gap:
            out.append(finding(BLOCKER, "NODEPOOL_TOO_OLD",
                               f"Node pool is {gap} minor versions behind {target}; "
                               "upgrade it first.", p["name"]))
        elif gap == max_gap:
            out.append(finding(WARN, "NODEPOOL_SKEW_LIMIT",
                               "Node pool will sit at the maximum allowed version skew.",
                               p["name"]))
    return out


# --------------------------------------------------------------- kubernetes
def node_ready(node):
    for c in node.get("status", {}).get("conditions", []):
        if c.get("type") == "Ready":
            return c.get("status") == "True"
    return False


def pod_unhealthy(pod):
    st = pod.get("status", {})
    phase = st.get("phase")
    if phase == "Succeeded":
        return False
    if phase in ("Failed", "Unknown", "Pending"):
        return True
    for cs in st.get("containerStatuses", []) or []:
        if cs.get("state", {}).get("waiting", {}).get("reason") in BAD_WAITING:
            return True
        if not cs.get("ready"):
            return True
    return False


def _name(obj):
    m = obj["metadata"]
    return f'{m.get("namespace", "-")}/{m["name"]}'


def _no_readiness_probe(workload):
    containers = workload.get("spec", {}).get("template", {}).get("spec", {}).get(
        "containers", [])
    return [c["name"] for c in containers if not c.get("readinessProbe")]


def analyze_workloads(nodes, deployments, statefulsets, pdbs, pods, strict=False):
    out = []
    single = BLOCKER if strict else WARN

    for n in nodes:
        if not node_ready(n):
            out.append(finding(BLOCKER, "NODE_NOT_READY",
                               "Node is not Ready; fix before upgrading.", n["metadata"]["name"]))

    for p in pdbs:
        st = p.get("status", {})
        if st.get("expectedPods", 0) > 0 and st.get("disruptionsAllowed", 0) == 0:
            out.append(finding(BLOCKER, "PDB_BLOCKS_DRAIN",
                               "PodDisruptionBudget allows 0 disruptions; node drains "
                               "would stall or force-evict.", _name(p)))

    for kind, items in (("Deployment", deployments), ("StatefulSet", statefulsets)):
        for w in items:
            if w.get("spec", {}).get("replicas", 1) == 1:
                out.append(finding(single, "SINGLE_REPLICA",
                                   f"{kind} runs 1 replica; it will have downtime when "
                                   "its node is drained.", _name(w)))
            missing = _no_readiness_probe(w)
            if missing:
                out.append(finding(WARN, "NO_READINESS_PROBE",
                                   f"{kind} containers without readiness probe: "
                                   f"{', '.join(missing)}. Traffic may reach pods "
                                   "before they are ready.", _name(w)))

    for p in pods:
        meta = p["metadata"]
        if not meta.get("ownerReferences") and \
                "kubernetes.io/config.mirror" not in (meta.get("annotations") or {}):
            out.append(finding(BLOCKER, "BARE_POD",
                               "Pod has no controller; it will be deleted when its "
                               "node is drained and not recreated.", _name(p)))
        if pod_unhealthy(p):
            out.append(finding(WARN, "PREEXISTING_UNHEALTHY",
                               "Pod is already unhealthy before the upgrade.", _name(p)))
    return out


def removed_apis_in_use(metrics_text, target):
    """Parse the API server's `apiserver_requested_deprecated_apis` metric.
    Any API removed in `target` (or earlier) that clients still call is a blocker."""
    out, seen = [], set()
    try:
        t = minor(target)
    except (IndexError, ValueError):
        return out
    for line in metrics_text.splitlines():
        if not line.startswith("apiserver_requested_deprecated_apis{"):
            continue
        labels = dict(re.findall(r'(\w+)="([^"]*)"', line))
        rel = labels.get("removed_release", "")
        if not re.match(r"^\d+\.\d+$", rel) or minor(rel) > t:
            continue
        key = (labels.get("group", ""), labels.get("version", ""), labels.get("resource", ""))
        if key in seen:
            continue
        seen.add(key)
        name = "/".join(p for p in key if p)
        out.append(finding(BLOCKER, "REMOVED_API_IN_USE",
                           f"API {name} is removed in {rel} but is still being called. "
                           "Update the manifests/controllers that use it.", name))
    return out


def workload_baseline(deployments, statefulsets):
    base = {}
    for kind, items in (("Deployment", deployments), ("StatefulSet", statefulsets)):
        for w in items:
            spec, st = w.get("spec", {}), w.get("status", {})
            base[f"{kind}/{_name(w)}"] = {
                "desired": spec.get("replicas", 1),
                "ready": st.get("readyReplicas", 0) or 0,
            }
    return base


def regressions(baseline, current):
    """Workloads that are less ready now than they were before the upgrade."""
    out = []
    for key, b in baseline.items():
        want = min(b["desired"], b["ready"])
        cur = current.get(key)
        if cur is None:
            out.append(f"{key} no longer exists")
        elif cur["ready"] < want:
            out.append(f"{key}: ready {cur['ready']} < baseline {want}")
    return out


# ------------------------------------------------------------------ add-ons
def pick_addon_version(compat_versions, target):
    if not compat_versions:
        return None
    for v in compat_versions:
        for c in v.get("compatibilities", []):
            if c.get("clusterVersion") == target and c.get("defaultVersion"):
                return v["addonVersion"]
    return compat_versions[0]["addonVersion"]


def addon_needs_update(installed, compat_versions):
    return installed not in {v["addonVersion"] for v in compat_versions}
