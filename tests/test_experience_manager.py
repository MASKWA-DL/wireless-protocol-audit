"""Exercise the two management tools against real verification and SQLite, mocking only transport."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from protocol_audit.__main__ import main
from protocol_audit.experience_agent import ExperienceAgent
from protocol_audit.experience_manager import ExperienceManager, learn_experience
from protocol_audit.model_client import ModelClient, ModelError
from protocol_audit.pipeline import write_report
from tools.memory_demo import walkthrough
from test_experience_agent import SCOPE, reports


class ExperienceManagerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = ExperienceAgent(self.root / "experience.sqlite3")
        self.calls = []
        self.proposal = {"op": "gt", "reference": "0", "reason": "The boundary is between zero and one."}
        self.fail = None
        for p in (patch.object(ModelClient, "from_env", return_value=ModelClient("https://example.test/v1", "test")),
                  patch.object(ModelClient, "send", side_effect=self.respond)):
            p.start()
            self.addCleanup(p.stop)

    def respond(self, request):
        body = json.loads(request.data)
        tool = body["tool_choice"]["function"]["name"]
        ctx = json.loads(body["messages"][-1]["content"])
        self.calls.append((tool, ctx))
        if tool == self.fail:
            raise ModelError("offline")
        if tool == "generate_experience":
            n = ctx["measurements"][0]["candidate"]
            answer = {"lesson": f"Observed {n}", "validation": "Check both versions", "limitation": "Local example"}
        else:
            self.assertEqual(tool, "extract_experience_rule")
            answer = self.proposal
        call = {"name": tool, "arguments": json.dumps(answer)}
        return {"choices": [{"message": {"tool_calls": [{"type": "function", "function": call}]}}]}

    def record(self, case, n, *, origin=None, approved=True):
        audit, repair, v = reports(case)
        repair["experience_mode"] = "agent"
        repair["scope"] = vars(SCOPE)
        v["source_sha256"] = origin or case
        v["specification"]["results"][0]["candidate"] = n
        v["target_results"] = [{"test_id": "limit", "baseline": "failure", "candidate": "passed"}]
        if not approved:
            next(c for c in v["checks"] if c["check"] == "baseline_controls_preserved")["baseline_passing"] = 1
        self.store.archive_project(SCOPE, audit, repair, v, run_name=case)
        return ExperienceManager(self.store).learn(v)

    def test_three_lessons_one_proposal_then_independent_holdout(self):
        with patch("protocol_audit.memory_rules.infer", side_effect=AssertionError("unexpected offline fitting")):
            data = walkthrough(self.root, agent=True)
        self.assertEqual([s["rule"] for s in data["stages"]],
                         ["pending", "pending", "candidate", "active", "active"])
        self.assertEqual([x for x, _ in self.calls], ["generate_experience"] * 3 +
                         ["extract_experience_rule", "generate_experience"])
        examples = self.calls[3][1]["examples"]
        self.assertEqual([e["experience"]["lesson"] for e in examples], ["Observed 1", "Observed 3", "Observed 4"])
        for example in examples:
            self.assertEqual(set(example), {"baseline", "candidate", "experience"})
        rule, = data["rules"]
        self.assertEqual((rule["basis"], rule["op"], rule["reference"], rule["support"]), ("agent", "ge", 1, 5))
        self.assertEqual(len(rule["agent"]["evidence_ids"]), 3)
        stage = data["stages"][-1]
        self.assertIsNone(stage["experience_agent"])
        for row in stage["review_view"]:
            self.assertEqual(set(row), {"layer", "id", "targets", "required_fields"})
        self.assertEqual(next(r for r in stage["repair_view"] if r["layer"] == "rule")["rationale"],
                         self.proposal["reason"])
        self.assertTrue(any("Observed" in r.get("lesson", "") for r in stage["repair_view"]))
        self.assertEqual(len(list(self.root.glob("reviews/*/experience_agent_report.json"))), 4)
        lessons = self.store.inspect("lessons")
        self.assertEqual(len(lessons), 4)
        self.assertEqual(sum(item["resident"] for item in lessons), 3)
        self.assertEqual(lessons[0]["validation"], "Check both versions")

    def test_same_source_does_not_count_twice(self):
        for i in range(3):
            result = self.record(str(i), i+1, origin="same")
        self.assertEqual(result["rules"][0]["sources"], 1)
        self.assertEqual(len(self.calls), 3)

    def test_waiting_for_review_cannot_learn(self):
        with self.assertRaisesRegex(ValueError, "admitted"):
            self.record("pending", 1, approved=False)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.inspect("rules"), [])

    def test_wrong_condition_and_abstention_never_fall_back_to_auto_fitting(self):
        self.record("one", 1)
        self.record("two", 2)
        self.proposal.update(reference="3")
        result = self.record("three", 3)
        self.assertEqual(result["rules"][0]["status"], "invalid")
        self.proposal.update(op="defer", reference="")
        result = self.record("four", 4)
        self.assertEqual(result["rules"][0]["status"], "deferred")
        rule, = self.store.inspect("rules")
        self.assertEqual((rule["basis"], rule["status"], rule["op"]), ("awaiting_agent", "pending", None))
        self.assertFalse(rule["resident"])
        self.assertEqual(self.calls[-1][1]["examples"], self.calls[-3][1]["examples"])

    def test_provider_failure_then_cli_retry_and_replay_are_idempotent(self):
        self.fail = "generate_experience"
        data = walkthrough(self.root, agent=True)
        self.assertEqual(data["stats"]["experience"]["total"], 4)
        self.assertEqual(self.store.count(), 0)
        self.assertEqual(data["rules"][0]["basis"], "awaiting_agent")
        self.assertEqual(data["stages"][0]["experience_agent"]["status"], "unavailable")
        self.fail = None
        run = Path(data["stages"][0]["experience_agent"]["path"]).parent
        args = ["--output", str(self.root), "learn", "--run", str(run)]
        before = (run / "verification_report.json").read_bytes()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(args), 2)  # Two other source lessons still missing.
        self.assertEqual(json.loads(output.getvalue())["rules"][0]["status"], "missing_lessons")
        for stage in data["stages"][1:3]:
            learn_experience(self.root, Path(stage["experience_agent"]["path"]).parent)
        call_count = len(self.calls)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(args), 0)
        self.assertEqual(len(self.calls), call_count)
        self.assertEqual((run / "verification_report.json").read_bytes(), before)
        self.assertEqual(self.store.inspect("rules")[0]["status"], "active")
        self.assertEqual(len(self.store.history("verified")), 4)
        self.assertEqual(self.store.inspect("stats")["experience"]["total"], 4)

    def test_rule_retry_uses_saved_lessons_and_declines_modified_evidence(self):
        self.fail = "extract_experience_rule"
        data = walkthrough(self.root, agent=True)
        run = Path(data["stages"][2]["experience_agent"]["path"]).parent
        self.assertEqual(self.store.inspect("rules")[0]["status"], "pending")
        self.fail = None
        self.calls.clear()
        result = learn_experience(self.root, run)
        self.assertEqual(result["rules"][0]["status"], "active")
        self.assertEqual([name for name, _ in self.calls], ["extract_experience_rule"])
        path = run / "verification_report.json"
        tampered = json.loads(path.read_bytes())
        tampered["source_sha256"] = "changed"
        write_report(path, tampered)
        with self.assertRaisesRegex(ValueError, "does not match"):
            learn_experience(self.root, run)
        self.assertEqual(len(self.calls), 1)

    def test_agent_rule_is_suspended_on_later_conflict(self):
        for i in range(4):
            self.record(str(i), i + 1)
        self.assertEqual(self.store.inspect("rules")[0]["status"], "active")
        audit, repair, v = reports("conflicting")
        v["source_sha256"] = "different-source"
        v["specification"]["results"][0].update(candidate=5, value=3)
        v["target_results"] = [{"test_id": "limit", "baseline": "failure", "candidate": "passed"}]
        self.store.archive_project(SCOPE, audit, repair, v)
        rule, = self.store.inspect("rules")
        self.assertEqual(rule["status"], "suspended")
        self.assertFalse(rule["resident"])
