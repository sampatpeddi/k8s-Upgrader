"""Commands:

  python -m k8s_upgrader wizard                      pick cloud -> account -> cluster -> target, then plan
  python -m k8s_upgrader clusters --account NAME     list clusters and versions
  python -m k8s_upgrader plan  --account NAME --cluster C --location L [--resource-group RG] --target 1.34
  python -m k8s_upgrader apply --plan runs/.../plan.json --approval-ref TICKET [--apply]
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

from . import analysis as A
from .accounts import find_account, load_accounts
from .executor import Audit, GateFailed, run
from .kube import Kube
from .preflight import build_plan
from .providers import CLOUDS, get_provider, list_clusters
from .report import build_report


def choose(title, options, label=str):
    print(f"\n{title}")
    for i, o in enumerate(options, 1):
        print(f"  {i}. {label(o)}")
    while True:
        raw = input("Select number: ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1]
        print("Not a valid choice.")


def show(plan):
    c = plan["cluster"]
    print(f"\n{plan['cloud'].upper()} {c['name']} ({c['location']}): "
          f"{plan['from_version']} -> {plan['to_version']}")
    for x in plan["findings"]:
        subj = f" [{x['subject']}]" if x["subject"] else ""
        print(f"  {x['severity']:7} {x['code']}{subj}: {x['message']}")
    print("Steps:")
    for i, s in enumerate(plan["steps"], 1):
        print(f"  {i}. {s['type']} {s['name']}: {s['from']} -> {s['to']}")


def do_plan(account, ref, target, strict, out_dir):
    provider = get_provider(account, ref)
    kube = Kube(provider)
    try:
        ident = provider.identity()
        plan = build_plan(provider, kube, target, strict=strict)
    finally:
        kube.close()
    plan.update(cloud=account["cloud"], account=account["name"], strict=strict,
                cluster={k: ref[k] for k in ("name", "location", "resource_group") if k in ref},
                created=datetime.now(timezone.utc).isoformat())
    out = os.path.join(out_dir, f"{ref['name']}-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "plan.json"), "w") as f:
        json.dump(plan, f, indent=2)
    blocked = A.has_blockers(plan["findings"])
    outcome = "BLOCKED" if blocked else "READY (no changes made yet)"
    with open(os.path.join(out, "report-plan.md"), "w") as f:
        f.write(build_report(plan, "Kubernetes Upgrade Readiness Report", outcome, ident))
    Audit(os.path.join(out, "audit.jsonl")).log("plan_created", identity=ident, outcome=outcome)
    show(plan)
    print(f"\n{outcome}\nSaved to {out}/")
    return plan, out, blocked


def cmd_clusters(a):
    account = find_account(load_accounts(a.accounts), a.account)
    for c in list_clusters(account):
        print(f"{c['name']:30} {c['location']:20} {c['version']}")


def cmd_wizard(a):
    accounts = load_accounts(a.accounts)
    clouds = sorted({x["cloud"] for x in accounts})
    cloud = choose("1) Cloud platform", clouds, lambda c: CLOUDS.get(c, c))
    account = choose("2) Customer account", [x for x in accounts if x["cloud"] == cloud],
                     lambda x: x["name"])
    print("\nFinding clusters...")
    clusters = list_clusters(account)
    if not clusters:
        sys.exit("No clusters found in this account.")
    ref = choose("3) Cluster", clusters, lambda c: f"{c['name']}  ({c['location']})  current {c['version']}")
    provider = get_provider(account, ref)
    current = provider.describe()["version"]
    offered = [v for v in (provider.target_versions() or [])
               if A.minor(v) > A.minor(current)]
    print(f"\nCurrent version: {current}")
    if offered:
        target = choose("4) Upgrade to version", offered)
    else:
        target = input("Target version (e.g. 1.34): ").strip()
    plan, out, blocked = do_plan(account, ref, target, a.strict, a.out_dir)
    if not blocked:
        print(f"\nNext (after the customer approves):\n  python -m k8s_upgrader apply "
              f"--plan {out}/plan.json --approval-ref <ticket>          # dry run\n"
              f"  add --apply to make real changes")


def cmd_plan(a):
    account = find_account(load_accounts(a.accounts), a.account)
    ref = {"name": a.cluster, "location": a.location}
    if a.resource_group:
        ref["resource_group"] = a.resource_group
    _, _, blocked = do_plan(account, ref, a.target, a.strict, a.out_dir)
    sys.exit(2 if blocked else 0)


def cmd_apply(a):
    with open(a.plan) as f:
        plan = json.load(f)
    account = find_account(load_accounts(a.accounts), plan["account"])
    ref = plan["cluster"]
    out = os.path.dirname(os.path.abspath(a.plan))
    audit = Audit(os.path.join(out, "audit.jsonl"))
    provider = get_provider(account, ref)
    kube = Kube(provider)
    outcome, ident = "FAILED", "unknown"
    try:
        ident = provider.identity()
        fresh = build_plan(provider, kube, plan["to_version"], strict=plan.get("strict", False))
        if A.minor_str(fresh["from_version"]) not in (A.minor_str(plan["from_version"]), plan["to_version"]):
            sys.exit("Cluster version changed since the plan. Create a new plan.")
        if A.has_blockers(fresh["findings"]):
            show({**plan, **fresh})
            audit.log("apply_refused", reason="blockers")
            sys.exit("Refused: blockers exist right now. Fix them and re-plan.")
        plan.update(steps=fresh["steps"], baseline=fresh["baseline"],
                    resolved_version=fresh["resolved_version"], findings=fresh["findings"])
        audit.log("apply_started", identity=ident, approval_ref=a.approval_ref, real=a.apply)
        show(plan)
        if not a.apply:
            print("\nDry run only. Add --apply to make changes.")
            return

        def confirm(text):
            return a.yes or input(f"\nApprove {text}? [y/N] ").strip().lower() == "y"

        run(plan, provider, kube, audit, confirm)
        outcome = "SUCCESS"
    except GateFailed as e:
        print(f"\nSTOPPED: {e}\nNothing was forced. Investigate; re-run apply to resume.")
        audit.log("stopped", reason=str(e))
        outcome = "STOPPED (health gate)"
    except SystemExit:
        raise
    except Exception as e:
        audit.log("error", error=str(e))
        print(f"\nERROR: {e}")
        outcome = f"FAILED: {e}"
    finally:
        kube.close()
    with open(os.path.join(out, "report-final.md"), "w") as f:
        f.write(build_report(plan, "Kubernetes Upgrade Completion Report", outcome, ident))
    print(f"\n{outcome}. Report: {out}/report-final.md")


def main():
    p = argparse.ArgumentParser(prog="k8s_upgrader")
    p.add_argument("--accounts", default="accounts.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("wizard")
    w.add_argument("--strict", action="store_true")
    w.add_argument("--out-dir", default="runs")

    c = sub.add_parser("clusters")
    c.add_argument("--account", required=True)

    pl = sub.add_parser("plan")
    pl.add_argument("--account", required=True)
    pl.add_argument("--cluster", required=True)
    pl.add_argument("--location", required=True, help="AWS region / GKE location / Azure region")
    pl.add_argument("--resource-group", help="AKS only")
    pl.add_argument("--target", required=True, help="target minor version, e.g. 1.34")
    pl.add_argument("--strict", action="store_true", help="single-replica workloads become blockers")
    pl.add_argument("--out-dir", default="runs")

    ap = sub.add_parser("apply")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--approval-ref", required=True, help="customer approval ticket/email reference")
    ap.add_argument("--apply", action="store_true", help="make real changes (default is dry run)")
    ap.add_argument("--yes", action="store_true", help="skip per-step prompts (non-production only)")

    a = p.parse_args()
    {"wizard": cmd_wizard, "clusters": cmd_clusters, "plan": cmd_plan, "apply": cmd_apply}[a.cmd](a)
