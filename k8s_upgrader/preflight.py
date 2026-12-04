"""Builds the upgrade plan: shared application-safety checks + cloud-specific checks."""
from . import analysis as A


def build_plan(provider, kube, target, strict=False):
    cluster = provider.describe()
    current = cluster["version"]
    findings = []

    if not cluster["ok"]:
        findings.append(A.finding(A.BLOCKER, "CLUSTER_NOT_READY",
                                  f"Cluster state is {cluster['status']}."))

    findings += A.check_version_step(current, target, provider.target_versions())
    resolved = provider.resolve_target(target)
    if resolved is None and not any(f["code"] in ("TARGET_UNAVAILABLE", "BAD_VERSION") for f in findings):
        findings.append(A.finding(A.BLOCKER, "TARGET_UNRESOLVED",
                                  f"Could not find a concrete version for {target}."))

    pf, cloud_steps = ([], [])
    if resolved is not None:
        pf, cloud_steps = provider.checks(A.minor_str(target), resolved)
    findings += pf

    # Application checks that work the same on every cloud
    snap = kube.snapshot()
    findings += A.analyze_workloads(snap["nodes"], snap["deployments"], snap["statefulsets"],
                                    snap["pdbs"], snap["pods"], strict=strict)
    try:
        findings += A.removed_apis_in_use(kube.raw("/metrics"), target)
    except Exception:
        findings.append(A.finding(A.INFO, "DEPRECATED_API_CHECK_SKIPPED",
                                  "Could not read API server metrics to look for removed APIs; "
                                  "rely on the cloud's own checks."))
    if any(p["metadata"]["namespace"] == "karpenter" for p in snap["pods"]):
        findings.append(A.finding(A.WARN, "KARPENTER",
                                  "Karpenter detected: its nodes are not upgraded by this tool."))

    steps = []
    if resolved is not None:
        steps.append({"type": "control_plane", "name": cluster["name"], "from": current, "to": resolved})
    steps += cloud_steps

    return {
        "from_version": current,
        "to_version": A.minor_str(target),
        "resolved_version": resolved,
        "findings": findings,
        "steps": steps,
        "baseline": A.workload_baseline(snap["deployments"], snap["statefulsets"]),
    }
