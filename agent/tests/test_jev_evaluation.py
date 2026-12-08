import argparse
import json
import unittest

from real_agent.mentions import mentions, strip_quoted_blocks
from tests.evaluate_jev import CASES, compare
from tests.site_fixture import fixture_site, write_profile
from tests.test_task_routing import chat_reply, decision_for, selector_service


class DecisionEvaluationTests(unittest.TestCase):
    def test_offline_and_loopback_runs_use_the_same_cases_and_skip_unmentioned_notes(self):
        args = argparse.Namespace(split="holdout", live_site=None, timeout=4)
        offline = compare(args)
        self.assertEqual(offline["mode"], "offline")
        self.assertNotIn("calls", offline["summary"])

        cases = json.loads(CASES.read_text())["holdout"]
        allowed = {strip_quoted_blocks(body) for body in [case[1] for case in cases["workflow"]]
                   + [case[0] for case in cases["auto"]] if mentions(body, "real-agent")}

        def respond(payload):
            state = json.loads(payload["messages"][1]["content"])["state"]
            self.assertIn(state["comment"], allowed)
            return chat_reply(decision_for())

        with selector_service(respond) as (endpoint, root, calls):
            (root / "task-decision-key").write_text("fixture-classification")
            site = fixture_site()
            site["agent"]["opencode"]["endpoint"] = endpoint
            args.live_site = root / "site.toml"
            write_profile(args.live_site, site)
            result = compare(args)
        self.assertEqual([r["case"] for r in result["cases"]], [r["case"] for r in offline["cases"]])
        self.assertEqual((result["summary"]["calls"], result["summary"]["errors"]), (len(calls), 0))
        self.assertGreater(len(calls), 20)
        self.assertEqual(len(calls), sum(r["accepted"] for r in result["cases"]))

    def test_jev_live_evaluation_skips_legacy_workflow_cases(self):
        def respond(payload):
            self.assertNotIn("action", payload["questions"])
            decision = decision_for()
            return 200, {"answers": {field: {"type": "choice", "choice": decision[field], "confidence": .9}
                                     for field in payload["questions"]}}

        with selector_service(respond) as (endpoint, root, calls):
            (root / "task-decision-key").write_text("fixture-jev")
            site = fixture_site()
            site["agent"]["jev"] = {"endpoint": endpoint, "model": "fixture-jev", "credential": "site-jev"}
            path = root / "site.toml"
            write_profile(path, site)
            result = compare(argparse.Namespace(split="holdout", live_site=path, timeout=4))
        self.assertEqual(set(result["summary"]["cases"]), {"auto"})
        self.assertEqual((result["summary"]["calls"], result["summary"]["errors"]), (len(calls), 0))
        self.assertGreater(len(calls), 0)
