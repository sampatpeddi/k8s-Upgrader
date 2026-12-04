"""Customer-facing markdown report. Optional plain-English summary from Claude."""
import os


def ai_summary(text):
    """Short executive summary via the Anthropic API; None if unavailable."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
        r = anthropic.Anthropic().messages.create(
            model=os.environ.get("AGENT_MODEL", "claude-sonnet-5-5"), max_tokens=500,
            messages=[{"role": "user", "content":
                       "Summarise this Kubernetes upgrade report for a non-technical manager in "
                       "5 sentences or fewer. State the risk plainly, do not invent facts.\n\n" + text}])
        return r.content[0].text
    except Exception:
        return None


def build_report(plan, title, outcome=None, identity=None):
    f = plan["findings"]
    blockers = [x for x in f if x["severity"] == "BLOCKER"]
    warns = [x for x in f if x["severity"] == "WARN"]
    lines = [f"# {title}", "",
             f"- Platform: {plan['cloud'].upper()} (account `{plan['account']}`)",
             f"- Cluster: `{plan['cluster']['name']}` ({plan['cluster']['location']})",
             f"- Upgrade: {plan['from_version']} -> {plan['to_version']}"
             + (f" ({plan['resolved_version']})" if plan.get("resolved_version") else ""),
             f"- Plan created: {plan['created']}"]
    if identity:
        lines.append(f"- Run as: `{identity}`")
    if outcome:
        lines.append(f"- Outcome: **{outcome}**")
    lines += ["", "## Findings", "", f"{len(blockers)} blocker(s), {len(warns)} warning(s)."]
    for x in blockers + warns + [y for y in f if y["severity"] == "INFO"]:
        subj = f" `{x['subject']}`" if x["subject"] else ""
        lines.append(f"- **{x['severity']}** {x['code']}{subj}: {x['message']}")
    lines += ["", "## Steps", ""]
    for i, s in enumerate(plan["steps"], 1):
        lines.append(f"{i}. {s['type']} `{s['name']}`: {s['from']} -> {s['to']}")
    lines += ["", "## Safety measures used", "",
              "- Nodes are replaced by the cloud's rolling upgrade, which respects "
              "PodDisruptionBudgets; nothing is forced.",
              "- Application readiness is compared with a baseline taken before the upgrade; "
              "the run stops if it regresses.",
              "- Every action is recorded in `audit.jsonl`.",
              "- Control plane upgrades generally cannot be rolled back; they only start after "
              "preflight passes and the customer approves."]
    text = "\n".join(lines)
    summary = ai_summary(text)
    if summary:
        text = text.replace("\n- Platform:", f"\n> {summary}\n\n- Platform:", 1)
    return text
