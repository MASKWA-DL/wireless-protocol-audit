"""Check project evidence, retrieval isolation and feedback on reused corrections."""

import json
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from protocol_audit.evidence import REQUIRED, classify, experience_card
from protocol_audit.experience_agent import ExperienceAgent, ExperienceScope


SCOPE = ExperienceScope("TestProtocol", "rfc99999:3.2", "field_handling", sha256(b"Limits").hexdigest())


def reports(case, passed=True, used=None):
    status = "verified" if passed else "rejected"
    revision = {"case_id": case, "status": status, "candidate_sha256": sha256(case.encode()).hexdigest()}
    audit = {"case_id": case, "protocol": SCOPE.protocol, "rule_id": SCOPE.rule_id}
    repair = {**revision, "file": "limits.c", "experience_id": used,
              "experience_summary": {"lesson": "文" * 250}}
    failed = {"target_passes_on_candidate", "candidate_suite_has_no_failures", "specification_confirmed"}
    verification = {**revision, "target_tests": ["limit"],
                    "specification": {"source": "external", "aligned": True, "missing": [],
                                      "rule_id": SCOPE.rule_id, "rfc_quote": "Positive limits",
                                      "sha256": sha256(b"criteria").hexdigest(), "results": [
                        {"test_id": "limit", "baseline_met": False, "candidate_met": passed,
                         "op": "gt", "value": 0, "baseline": 0, "candidate": int(passed)}]},
                    "checks": [{"check": name, "passed": passed or name not in failed} for name in sorted(REQUIRED)]}
    verification["reason"] = classify(verification)[1]
    next(row for row in verification["checks"] if row["check"] == "baseline_controls_preserved")["baseline_passing"] = 2
    repair["experience_card"] = experience_card(SCOPE, repair, verification)
    return audit, repair, verification


class ExperienceAgentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ExperienceAgent(Path(directory.name) / "experience.sqlite3")

    def test_archive_keeps_reports_but_search_returns_only_a_summary(self):
        audit, repair, evidence = reports("a")
        self.assertTrue(self.store.archive_project(SCOPE, audit, repair, evidence))
        self.assertFalse(self.store.archive_project(SCOPE, audit, repair, evidence))
        with closing(self.store.connect()) as db:
            row = db.execute("SELECT audit_report, repair_report FROM experiences").fetchone()
            self.assertEqual(json.loads(row["audit_report"]), audit)
            self.assertEqual(json.loads(row["repair_report"]), {**repair, "verification": evidence})
        reader = ExperienceAgent(self.store.path, read_only=True)
        self.assertEqual(reader.count(), 1)
        self.assertEqual(reader.search("a"), [])
        self.assertEqual(reader.search(scope=replace(SCOPE, model_version="other")), [])
        summary, = reader.search(scope=SCOPE, include_evidence=True)
        self.assertEqual(summary["lesson"], "文" * 240)
        self.assertEqual(summary["passed_checks"], sorted(REQUIRED))
        self.assertNotIn("audit_report", summary)
        self.assertNotIn("repair_report", summary)

    def test_feedback_changes_ranking_without_counting_a_retry_twice(self):
        for case in ("a", "b"):
            self.store.archive_project(SCOPE, *reports(case))
        self.assertFalse(self.store.archive_project(SCOPE, *reports("c", passed=False, used="a")))
        self.assertEqual(self.store.count(), 2)
        self.assertEqual(self.store.search(limit=1)[0]["case_id"], "b")
        self.assertTrue(self.store.archive_project(SCOPE, *reports("c", used="a")))
        best, = self.store.search(limit=1)
        self.assertEqual(best["case_id"], "a")
        self.assertEqual((best["prior_uses"], best["successful_uses"]), (1, 1))
        self.assertAlmostEqual(best["score"], 2 / 3)
        self.assertEqual(len(self.store.history("rejected")), 1)
        self.assertEqual(len(self.store.history("verified")), 3)

    def test_inconclusive_does_not_reward_or_penalize(self):
        self.store.archive_project(SCOPE, *reports("a"))
        audit, repair, verification = reports("b", used="a")
        verification["specification"].update(missing=["limit"], results=[])
        verification["status"], verification["reason"] = classify(verification)
        repair["status"] = "inconclusive"
        for _ in range(2):
            self.assertFalse(self.store.archive_project(SCOPE, audit, repair, verification))
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(len(self.store.history("inconclusive")), 1)
        self.assertEqual(self.store.search()[0]["prior_uses"], 0)

    def test_non_project_rows_remain_in_existing_databases_but_cannot_be_reused(self):
        self.store.archive_project(SCOPE, *reports("a"))
        self.store.archive_project(SCOPE, *reports("b"))
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE experiences SET strategy = 'other', repair_report = '{}' WHERE case_id = 'b'")
        reader = ExperienceAgent(self.store.path, read_only=True)
        self.assertEqual(reader.count(), 1)
        self.assertEqual([row["case_id"] for row in reader.search(include_evidence=True)], ["a"])
        with self.assertRaisesRegex(ValueError, "scope"):
            self.store.archive_project(SCOPE, *reports("c", used="b"))
        with closing(reader.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM experiences").fetchone()[0], 2)

    def test_inconsistent_reports_cannot_affect_the_library(self):
        audit, repair, evidence = reports("a")
        for change in ({"case_id": "b"}, {"candidate_sha256": "mismatch"},
                       {"status": "verification_failed"}, {"checks": []}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.store.archive_project(SCOPE, audit, repair, {**evidence, **change})
        self.assertEqual(self.store.count(), 0)

    def test_archive_rechecks_values_and_excludes_legacy_rows(self):
        audit, repair, evidence = reports("a")
        evidence["specification"]["results"][0]["candidate"] = -1
        with self.assertRaisesRegex(ValueError, "Observed values"):
            self.store.archive_project(SCOPE, audit, repair, evidence)
        self.assertEqual(self.store.history("verified"), [])
        with closing(self.store.connect()) as db, db:
            db.execute("""INSERT INTO experiences
                          (case_id, sample, protocol, rule_id, problem_type, model_version,
                           strategy, audit_report, repair_report)
                          VALUES ('old', 'a.py', 'Test', '1', 'other', 'x', 'source-correction', '{}', '{}')""")
        self.assertEqual(self.store.history("legacy")[0]["case_id"], "old")
        self.assertEqual(self.store.count(), 0)
        self.assertEqual(self.store.search(include_evidence=True), [])
