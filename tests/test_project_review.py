"""Regression tests for submitted source, RFC evidence, and project archival."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from protocol_audit.experience_agent import ExperienceAgent
from protocol_audit.model_agents import ModelAgents
from protocol_audit.model_client import ModelClient
from protocol_audit.project_verification import human_review, verify_review
from protocol_audit.review import review_submission, revise_review
from protocol_audit.submission import read_section

RULE = "The limit must be positive."
RFC = (
    "Request for Comments: 99999\n\n  3.2 Limits .... 5\n"
    f"3.2 Limits\n\n   {RULE}\n\n3.3 Next section\n   Other text.\n"
)
SOURCE = "int limit(void) {\n    return 0;\n}\n"


class ProjectReviewTests(unittest.TestCase):
    def test_submitted_source_candidate_and_verified_experience(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "limits.c"
            rfc = root / "rfc99999.txt"
            source.write_text(SOURCE, encoding="utf-8")
            rfc.write_text(RFC, encoding="utf-8")
            section = read_section(rfc, "3.2")
            self.assertIn(RULE, section.text)
            self.assertNotIn("Other text", section.text)

            client = ModelClient("https://example.test/v1", "integration-test")
            review_contexts = []

            def respond(request):
                payload = json.loads(request.data)
                tool = payload["tool_choice"]["function"]["name"]
                context = json.loads(payload["messages"][-1]["content"])
                review_contexts.append((tool, context))
                replies = {
                    "select_review_window": {"id": "w1", "reason": "selected limits function"},
                    "assess_source": {
                        "status": "potential_deviation", "problem_type": "field_handling",
                        "reason": "the function returns zero", "rfc_quote": RULE,
                        "first_line": "2", "last_line": "2",
                    },
                    "summarize_detection_history": {
                        "summary": "同范围历史缺陷摘要：此前确认过返回值不满足规范要求的问题，应重点检查相关边界。"
                    },
                    "propose_correction": {
                        "decision": "candidate", "replacement": "    return 1;",
                        "reason": "satisfy the positive limit", "experience_id": "",
                    },
                    "assess_patch": {
                        "syntax": "pass", "syntax_reason": "Valid return statement.", "syntax_check": "",
                        "rfc": "pass", "rfc_reason": "One is positive.", "rfc_check": "",
                        "impact": "uncertain", "impact_reason": "Caller not shown.",
                        "impact_check": "Check the expected return range at the caller.",
                        "score": "63", "explanation": "Caller not visible.", "human_check": "",
                    },
                    "generate_experience": {"lesson": "Use a positive value.", "validation": "Check limit.",
                                            "limitation": "Applies to this rule only."},
                }
                return {"choices": [{"message": {"tool_calls": [{
                    "type": "function", "function": {"name": tool, "arguments": json.dumps(replies[tool])},
                }]}}]}

            workspace = root / "results"
            with patch.object(ModelClient, "send", side_effect=respond):
                result = review_submission(workspace, source, rfc, "3.2", "TestProtocol", ModelAgents(client))
            path = Path(result["path"])
            self.assertEqual(result["repair_status"], "pending_verification")
            self.assertEqual(source.read_text(encoding="utf-8"), SOURCE)
            self.assertFalse((workspace / "experience.sqlite3").exists())
            self.assertEqual(len(review_contexts), 4)
            self.assertEqual(result["confidence"]["score"], 63)
            self.assertIn(RULE, review_contexts[1][1]["rfc"]["text"])
            self.assertEqual(review_contexts[1][1]["detection_memory"], "")

            candidate = path / "candidate" / source.name
            self.assertEqual(candidate.read_text(encoding="utf-8"), SOURCE.replace("return 0", "return 1"))
            self.assertIn("+    return 1;", (path / "candidate.patch").read_text(encoding="utf-8"))
            before = root / "before.xml"
            after = root / "after.xml"
            before.write_text(
                '<testsuite><testcase classname="Limits" name="positive">'
                '<properties><property name="observed" value="0"/></properties><failure/></testcase>'
                '<testcase classname="Limits" name="control"/></testsuite>', encoding="utf-8",
            )
            after.write_text(
                '<testsuite><testcase classname="Limits" name="positive"/>'
                '<testcase classname="Limits" name="control"><failure/></testcase></testsuite>', encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "does not match"):
                verify_review(workspace, path, source, before, after, "Limits::positive")

            failed = verify_review(workspace, path, candidate, before, after, "Limits::positive")
            self.assertEqual(failed["status"], "rejected")
            self.assertFalse(failed["archived"])

            with patch.object(ModelClient, "send", side_effect=respond):
                repeated = revise_review(workspace, path, ModelAgents(client))
            self.assertEqual(repeated["repair_status"], "needs_review")
            self.assertEqual(review_contexts[-1][1]["previous_attempt"]["failed_checks"][0]["check"],
                             "baseline_controls_preserved")

            after.write_text(
                '<testsuite><testcase classname="Limits" name="positive">'
                '<properties><property name="observed" value="1"/></properties></testcase>'
                '<testcase classname="Limits" name="control"/></testsuite>', encoding="utf-8",
            )
            criteria = root / "criteria.json"
            criteria.write_text(json.dumps({"rule_id": section.rule_id, "rfc_quote": RULE,
                                            "targets": {"Limits::positive": {"op": "gt", "value": 0}}}))
            args = workspace, path, candidate, before, after, "Limits::positive"
            verified = verify_review(*args, criteria=criteria)
            self.assertEqual(verified["status"], "verified")
            self.assertFalse(verified["archived"])
            self.assertEqual(verified["human_review"]["state"], "pending")
            self.assertEqual(verified["confidence"], result["confidence"])
            with patch.object(ModelClient, "from_env", return_value=client), patch.object(
                ModelClient, "send", side_effect=respond
            ) as send:
                approved = human_review(workspace, path, "approved", "test", "已核对本次正数约束和对照。")
                self.assertEqual(approved["experience_agent"]["status"], "completed")
                self.assertEqual(send.call_count, 1)
                self.assertEqual(review_contexts[-1][0], "generate_experience")
            self.assertTrue(approved["archived"])
            self.assertFalse(verify_review(*args, criteria=criteria)["archived"])
            self.assertEqual(ExperienceAgent(workspace / "experience.sqlite3", read_only=True).count(), 1)

            # A new source can see only reporting metadata from the published case.
            source.write_text("/* updated implementation */\n" + SOURCE, encoding="utf-8")
            def next_response(request):
                result = respond(request)
                function = result["choices"][0]["message"]["tool_calls"][0]["function"]
                if function["name"] == "assess_source":
                    evidence = json.loads(function["arguments"])
                    evidence.update({"first_line": "3", "last_line": "3"})
                    function["arguments"] = json.dumps(evidence)
                return result

            with patch.object(ModelClient, "send", side_effect=next_response):
                second = review_submission(workspace, source, rfc, "3.2", "TestProtocol", ModelAgents(client))
            audit = json.loads((Path(second["path"]) / "audit_report.json").read_bytes())
            self.assertNotIn("evidence_checklists", audit)
            second_repair = json.loads((Path(second["path"]) / "repair_report.json").read_bytes())
            self.assertNotIn("evidence_checklist", second_repair)
            summary = "同范围历史缺陷摘要：此前确认过返回值不满足规范要求的问题，应重点检查相关边界。"
            summary_input = [
                context for tool, context in review_contexts if tool == "summarize_detection_history"
            ][-1]
            self.assertEqual(len(summary_input["historical_defects"]), 1)
            self.assertEqual(summary_input["historical_defects"][0]["problem_type"], "field_handling")
            self.assertEqual(summary_input["historical_defects"][0]["rfc_quote"], RULE)
            self.assertEqual(summary_input["historical_defects"][0]["reason"], "the function returns zero")
            self.assertEqual(audit["detection_memory"], summary)
            self.assertEqual(len(audit["detection_history"]), 1)
            self.assertEqual(audit["detection_history"][0]["reason"], "the function returns zero")
            context = [context for tool, context in review_contexts if tool == "assess_source"][-1]
            self.assertNotIn("shortlist", context)
            self.assertEqual(context["detection_memory"], summary)
            self.assertEqual(context["detection_memory"], audit["detection_memory"])
            self.assertNotIn("Use a positive value.", json.dumps(context))
            repair_inputs = [context for tool, context in review_contexts if tool == "propose_correction"]
            self.assertEqual(len(repair_inputs[-1]["shortlist"]), 1)
            self.assertIn("Use a positive value.", repair_inputs[-1]["shortlist"][0]["lesson"])
            self.assertEqual(repair_inputs[-1]["historical_test_patterns"], [])
            self.assertNotIn("detection_memory", json.dumps(repair_inputs[-1]))
            roles = ExperienceAgent(workspace / "experience.sqlite3", read_only=True).inspect("roles")
            self.assertTrue(any(row["role"] == "repair" for row in roles))
            self.assertFalse(any(row["role"] == "review" for row in roles))
            review_inputs = [c for tool, c in review_contexts if tool == "assess_patch"]
            self.assertEqual(set(review_inputs[-1]), {"location", "rfc", "protocol", "original", "candidate", "diff"})
            self.assertNotIn("Limits::positive", json.dumps(review_inputs[-1]))
            self.assertNotIn("Use a positive value.", json.dumps(review_inputs[-1]))
            with patch.object(ModelClient, "send", side_effect=next_response):
                review_submission(workspace, source, rfc, "3.2", "TestProtocol", ModelAgents(client),
                                  audit_only=True, top_k=0)
                self.assertEqual(review_contexts[-1][1]["detection_memory"], "")
                review_submission(workspace, source, rfc, "3.2", "Different", ModelAgents(client), audit_only=True)
                self.assertEqual(review_contexts[-1][1]["detection_memory"], "")
            source.write_text(SOURCE, encoding="utf-8")
            with patch.object(ModelClient, "send", side_effect=respond):
                review_submission(workspace, source, rfc, "3.2", "TestProtocol", ModelAgents(client), audit_only=True)
                self.assertEqual(review_contexts[-1][1]["detection_memory"], "")

    def test_unknown_section_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "rfc99999.txt"
            path.write_text(RFC, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not found"):
                read_section(path, "3.9")
