"""Use real DREM records and intercept model traffic at the transport boundary."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from protocol_audit.__main__ import main
from protocol_audit.experience_agent import ExperienceAgent
from protocol_audit.model_client import ModelClient, ModelError
from protocol_audit.pipeline import write_report
from protocol_audit.review_agent import review_evidence
from tools.memory_demo import walkthrough


class ReviewAgentTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        walkthrough(self.root)
        self.runs = {json.loads(p.read_bytes())["case_id"]: p.parent
                     for p in self.root.glob("reviews/*/repair_report.json")}
        self.run = self.runs["example-5"]
        self.contexts = []
        self.client = ModelClient("https://example.test/v1", "test-model")
        config = patch.object(ModelClient, "from_env", return_value=self.client)
        transport = patch.object(ModelClient, "send", side_effect=self.respond)
        config.start()
        self.send = transport.start()
        self.addCleanup(config.stop)
        self.addCleanup(transport.stop)

    def respond(self, request):
        body = json.loads(request.data)
        context = json.loads(body["messages"][-1]["content"])
        self.contexts.append(context)
        self.assertEqual(body["tool_choice"]["function"]["name"], "review_evidence_completeness")
        memory = context["review_memory"]
        reply = {"completeness": "complete", "memory_id": memory[0]["id"] if memory else "",
                 "reason": "证据字段齐全。"}
        call = {"name": "review_evidence_completeness", "arguments": json.dumps(reply)}
        return {"choices": [{"message": {"tool_calls": [{"type": "function", "function": call}]}}]}

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--output", str(self.root), *args])
        return code, json.loads(output.getvalue())

    def test_replay_reads_both_layers_without_changing_verdict_or_role_scores(self):
        store = ExperienceAgent(self.root / "experience.sqlite3", read_only=True)
        stats = store.inspect("roles")
        saved = (self.run / "verification_report.json").read_bytes()
        self.assertEqual(json.loads(saved)["status"], "rejected")
        code, data = self.invoke("review-evidence", "--run", str(self.run))
        self.assertEqual(code, 0)
        self.assertEqual(data["memory_count"], 2)
        context, = self.contexts
        self.assertEqual(set(context), {"review_memory", "current_evidence"})
        self.assertEqual({e["layer"] for e in context["review_memory"]}, {"rule", "experience"})
        for entry in context["review_memory"]:
            self.assertEqual(set(entry), {"layer", "id", "targets", "required_fields"})
            self.assertEqual(entry["targets"], ["limit"])
        self.assertEqual(context["current_evidence"], {
            "baseline_report": True, "candidate_report": True, "rfc_quote": True, "control": True,
            "targets": [{"test_id": "limit", "baseline": True, "candidate": True}],
        })
        advisory = json.loads(Path(data["path"]).read_bytes())
        self.assertTrue(advisory["advisory_only"])
        self.assertEqual(advisory["trace"]["calls"][0]["role"], "review")
        self.assertEqual(advisory["opinion"]["memory_id"], context["review_memory"][0]["id"])
        self.assertEqual((self.run / "verification_report.json").read_bytes(), saved)
        self.assertEqual(store.inspect("roles"), stats)

    def test_cli_opt_in_and_missing_evidence(self):
        args = ("verify", "--run", str(self.run))
        self.assertEqual(self.invoke(*args)[0], 1)
        self.send.assert_not_called()
        code, data = self.invoke(*args, "--review-agent")
        self.assertEqual(code, 1)
        self.assertEqual(data["status"], "inconclusive")
        self.assertFalse(data["archived"])
        self.assertEqual(data["review_agent"]["status"], "completed")
        self.assertFalse(self.contexts[0]["current_evidence"]["control"])
        self.assertEqual(self.contexts[0]["current_evidence"]["targets"], [])

    def test_empty_memory_and_invalid_model_reference(self):
        review_evidence(self.root, self.runs["example-1"])
        self.assertEqual(self.contexts[0]["review_memory"], [])
        self.send.side_effect = None
        self.send.return_value = {"choices": [{"message": {"tool_calls": [{
            "type": "function", "function": {"name": "review_evidence_completeness",
                "arguments": json.dumps({"completeness": "complete", "memory_id": "foreign", "reason": ""})}
        }]}}]}
        result = review_evidence(self.root, self.run)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("memory_id", result["error"])

    def test_model_failure_does_not_override_verification(self):
        self.send.side_effect = ModelError("offline")
        run = self.runs["example-4"]
        code, data = self.invoke("verify", "--run", str(run), "--review-agent",
                                 "--tested-file", str(run / "candidate" / "example4.py"),
                                 "--baseline-junit", str(run / "baseline.xml"),
                                 "--candidate-junit", str(run / "candidate.xml"),
                                 "--target-test", "limit", "--criteria", str(self.root / "criteria.json"))
        self.assertEqual((code, data["status"]), (0, "verified"))
        self.assertEqual(data["review_agent"]["status"], "unavailable")
        self.assertEqual(self.invoke("review-evidence", "--run", str(run))[0], 2)

    def test_untrusted_checklist_and_modified_report_are_blocked_before_call(self):
        path = self.run / "repair_report.json"
        repair = json.loads(path.read_bytes())
        repair["evidence_checklist"][0]["targets"] = ["wrong"]
        write_report(path, repair)
        with self.assertRaisesRegex(ValueError, "Checklist"):
            review_evidence(self.root, self.run)
        path = self.run / "verification_report.json"
        report = json.loads(path.read_bytes())
        report["target_tests"] = ["different"]
        write_report(path, report)
        with self.assertRaisesRegex(ValueError, "verification record"):
            review_evidence(self.root, self.run)
        self.send.assert_not_called()
