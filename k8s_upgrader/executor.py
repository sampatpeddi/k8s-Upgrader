"""Runs an approved plan step by step, checking application health between steps."""
import json
import time
from datetime import datetime, timezone

from . import analysis as A


class Audit:
    """Append-only JSONL log of everything the tool does."""

    def __init__(self, path):
        self.path = path

    def log(self, event, **details):
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **details}
        with open(self.path, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        return rec


class GateFailed(RuntimeError):
    pass


def current_baseline(kube):
    return A.workload_baseline(kube.items("deployments"), kube.items("statefulsets"))


def health_gate(kube, baseline, audit, label, wait_min=10, log=print):
    """Wait until every workload is as ready as before the upgrade, else stop."""
    deadline = time.time() + wait_min * 60
    bad = []
    while time.time() < deadline:
        nodes = kube.items("nodes", namespaced=False)
        not_ready = [n["metadata"]["name"] for n in nodes if not A.node_ready(n)]
        bad = A.regressions(baseline, current_baseline(kube)) + \
            [f"node {n} not Ready" for n in not_ready]
        if not bad:
            audit.log("gate_passed", after=label)
            log(f"    health gate OK after {label}")
            return
        log(f"    waiting for health ({len(bad)} issue(s)), e.g. {bad[0]}")
        time.sleep(30)
    audit.log("gate_failed", after=label, issues=bad[:20])
    raise GateFailed(f"Health gate failed after {label}: {bad[:5]}")


def run(plan, provider, kube, audit, confirm, log=print):
    """Execute plan steps. `confirm(text) -> bool` is asked before each step."""
    target = plan["to_version"]
    for step in plan["steps"]:
        label = f"{step['type']}:{step['name']}"
        if provider.step_done(step, target):
            log(f"- {label}: already at {target}, skipping")
            continue
        if not confirm(f"{label}  {step['from']} -> {step['to']}"):
            audit.log("declined", step=label)
            raise SystemExit(f"Stopped: {label} was not approved.")

        audit.log("update_started", step=label, **{k: step[k] for k in ("from", "to")})
        log(f"- {label}: {step['from']} -> {step['to']}")
        try:
            provider.run_step(step, target, log=log)
        except Exception as e:
            audit.log("update_failed", step=label, error=str(e))
            raise
        audit.log("update_finished", step=label)
        health_gate(kube, plan["baseline"], audit, label, log=log)
    audit.log("completed", version=target)
