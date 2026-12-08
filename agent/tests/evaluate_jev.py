"""Evaluate the actual model router with fixed synthetic comments. Offline mode only inventories cases."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import time

from real_agent.mentions import mentions
from real_agent.site_settings import decision_connection, model_profiles, read_profile, validate_agent
from real_agent.task_routing import RouteError, TaskRouter, route_choice


CASES = Path(__file__).with_name("fixtures") / "jev-evaluation.json"


def compare(args):
    router = None
    if args.live_site:
        agent = read_profile(args.live_site)["agent"]
        validate_agent(agent)
        selector, _ = decision_connection(agent)
        backends = {}
        for kind in ("opencode", "claude_code"):
            if kind in agent:
                profiles = model_profiles(agent, kind, args.timeout)
                backend = kind.replace("_", "-")
                backends[backend] = {"model": profiles[agent[kind].get("default_profile", "default")],
                                     "model_profiles": profiles}
        router = TaskRouter({"backend": agent["backend"], "backends": backends, "decision_selector": selector})
    cases = json.loads(CASES.read_text())[args.split]
    rows = []
    for section, examples in cases.items():
        if section == "workflow" and router and router.selector["protocol"] == "jev":
            continue
        for index, example in enumerate(examples, 1):
            if section == "workflow":
                history, body, expected = example
                previous = None
            else:
                body, expected = example
                history = True
                model = router.profiles["opencode"]["default"] if router else None
                previous = route_choice("opencode", "default", model, "high")["public"]
            eligible = mentions(body, "real-agent")
            row = {"case": f"{section}-{index}", "expected": expected, "accepted": eligible}
            if not eligible:
                row["actual"] = "ignored"
            elif router:
                start = time.monotonic()
                try:
                    plan = router.select({}, body, previous, has_history=history, timeout=args.timeout)
                    row["actual"] = plan.action if section == "workflow" else plan.first["public"]["effort"]
                    row["route"] = plan.first["public"]
                except RouteError as error:
                    row["error"] = "decision_unavailable"
                    row["reason"] = str(error)
                row["ms"] = round((time.monotonic() - start) * 1000, 2)
            rows.append(row)
    counts = Counter(row["case"].split("-")[0] for row in rows)
    summary = {"cases": dict(counts), "eligible": sum(r["accepted"] for r in rows)}
    if router:
        latencies = sorted(row["ms"] for row in rows if "ms" in row)
        summary.update(calls=len(latencies), errors=sum("error" in row for row in rows),
                       correct=sum("actual" in row and (row["actual"] in row["expected"] if isinstance(row["expected"], list)
                                                       else row["actual"] == row["expected"]) for row in rows),
                       p95_ms=latencies[math.ceil(.95 * len(latencies)) - 1] if latencies else None)
    return {"split": args.split, "mode": "live" if router else "offline", "summary": summary, "cases": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("calibration", "holdout"), default="holdout")
    parser.add_argument("--live-site", type=Path, help="send only the synthetic samples to the site's decision model")
    parser.add_argument("--timeout", type=float, default=10)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or not .1 <= args.timeout <= 10:
        parser.error("timeout must be between 0.1 and 10 seconds")
    try:
        result = compare(args)
    except (KeyError, ValueError, OSError) as exc:
        parser.exit(2, f"Evaluation configuration rejected ({type(exc).__name__}).\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["summary"].get("errors", 0) > 0)


if __name__ == "__main__":
    raise SystemExit(main())
