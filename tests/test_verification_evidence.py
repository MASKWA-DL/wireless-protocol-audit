"""Check that only comparable, reproducible regression evidence enters the library."""

from contextlib import redirect_stdout
import io
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from protocol_audit.__main__ import main
from protocol_audit.experience_agent import ExperienceAgent, ExperienceScope
from protocol_audit.pipeline import write_report
from protocol_audit.project_verification import (
    check_review_files, human_review, junit_results, pending_reviews, verify_review,
)
from protocol_audit.review import prepare_submission
from protocol_audit.submission import fingerprint

TARGET = '<testcase name="target"/>'
FAIL = '<testcase name="target"><failure/></testcase>'
CONTROL = '<testcase name="control"/>'


class VerificationEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.workspace = root / "results"
        source_dir = root / "source"
        name = "lib/limits.c"
        self.source = source_dir / name
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"int limit = 0;\r\n")
        spec = root / "rfc99999.txt"
        spec.write_text("1.2 Limits\nThe limit must be positive.", encoding="utf-8")
        self.run_path, rfc, sources, windows = prepare_submission(source_dir, spec, "1.2", "Test", self.workspace)
        scope = ExperienceScope("Test", rfc.rule_id, "other", fingerprint(rfc.text))
        self.candidate = self.run_path / "candidate" / name
        self.candidate.parent.mkdir(parents=True)
        self.candidate.write_bytes(b"int limit = 1;\r\n")
        self.patch = self.run_path / "candidate.patch"
        self.patch.write_bytes(b"-int limit = 0;\r\n+int limit = 1;\r\n")
        write_report(self.run_path / "audit_report.json", {
            "case_id": "example", "rule_id": rfc.rule_id, "protocol": "Test",
            "rfc_section_sha256": scope.model_version,
            "findings": [{"status": "potential_deviation", "file": name, "problem_type": "other",
                          "first_line": "1", "last_line": "1", "window": windows[0].summary(),
                          "rfc_quote": "The limit must be positive."}],
        })
        write_report(self.run_path / "repair_report.json", {
            "case_id": "example", "scope": asdict(scope), "file": name, "status": "pending_verification",
            "finding_index": 1, "line_start": 1, "line_end": 1,
            "candidate_path": "candidate/" + name, "source_sha256": fingerprint(sources[name]),
            "candidate_sha256": fingerprint(self.candidate.read_bytes().decode()),
            "patch_sha256": fingerprint(self.patch.read_bytes().decode()),
        })
        self.before = root / "before.xml"
        self.after = root / "after.xml"

    def verify(self, before=FAIL + CONTROL, after=TARGET + CONTROL, *, criteria=None):
        for path, cases in ((self.before, before), (self.after, after)):
            path.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")
        return verify_review(self.workspace, self.run_path, self.candidate, self.before, self.after,
                             "target", criteria=criteria)

    def measured(self, old=0, new=1, extra="", quote="The limit must be positive."):
        def observed(n):
            return f'<properties><property name="observed" value="{n}"/></properties>'
        path = self.workspace / "criteria.json"
        write_report(path, {"rule_id": "rfc99999:1.2", "rfc_quote": quote,
                            "targets": {"target": {"op": "gt", "value": 0}}})
        return self.verify(FAIL.replace("<failure/>", observed(old) + "<failure/>") + CONTROL + extra,
                           TARGET.replace("/>", ">" + observed(new) + "</testcase>") + CONTROL + extra,
                           criteria=path)

    def test_ungraded_then_rejected_then_verified(self):
        self.assertEqual(verify_review(self.workspace, self.run_path)["status"], "inconclusive")
        self.assertEqual(self.verify()["status"], "inconclusive")
        self.assertEqual(self.measured(old=2)["status"], "inconclusive")
        rejected = self.measured(new=-1)
        self.assertEqual(rejected["status"], "rejected")
        self.assertFalse(rejected["archived"])
        db = ExperienceAgent(self.workspace / "experience.sqlite3", read_only=True)
        self.assertEqual(db.count(), 0)
        self.assertEqual(len(db.history("inconclusive")), 3)
        self.assertEqual(db.history("rejected")[0]["card"]["observations"][0]["candidate"], -1)
        self.assertTrue(self.measured(new=9, extra='<testcase name="second_control"/>')["archived"])
        self.assertEqual(db.count(), 1)
        self.assertEqual(db.search(include_evidence=True)[0]["verified_targets"], ["target"])

    def test_low_confidence_review_defers_all_learning_and_is_idempotent(self):
        result = self.measured()
        self.assertEqual((result["confidence"]["score"], result["human_review"]["state"]), (70, "pending"))
        self.assertFalse(result["archived"])
        self.assertFalse(self.measured()["archived"])
        store = ExperienceAgent(self.workspace / "experience.sqlite3", read_only=True)
        self.assertEqual(store.count(), 0)
        self.assertEqual(store.inspect("rules"), [])
        self.assertEqual(store.history("verified")[0]["human_review"], "pending")
        self.assertEqual(len(pending_reviews(self.workspace)), 1)
        self.assertEqual(human_review(self.workspace, self.run_path)["human_review"]["state"], "pending")
        with self.assertRaises(ValueError):
            human_review(self.workspace, self.run_path, "approved", " ", "checked")
        approved = human_review(self.workspace, self.run_path, "approved", "teacher", "checked")
        self.assertTrue(approved["archived"])
        self.assertEqual(approved["human_review"]["reviewer"], "teacher")
        self.assertEqual(pending_reviews(self.workspace), [])
        self.assertEqual(store.count(), 1)
        self.assertEqual(store.inspect("rules")[0]["support"], 1)
        self.assertEqual(self.measured()["human_review"]["state"], "approved")
        with self.assertRaises(ValueError):
            human_review(self.workspace, self.run_path, "declined", "other", "changed")
        self.assertEqual(store.history("verified")[0]["human_review"], "approved")

    def test_decline_keeps_machine_evidence_and_excludes_memory(self):
        self.measured()
        result = human_review(self.workspace, self.run_path, "declined", "student", "coverage too narrow")
        self.assertEqual(result["human_review"]["state"], "declined")
        self.assertEqual(result["status"], "verified")
        self.assertFalse(result["archived"])
        self.assertEqual(self.measured()["human_review"]["state"], "declined")
        self.assertEqual(pending_reviews(self.workspace), [])
        store = ExperienceAgent(self.workspace / "experience.sqlite3", read_only=True)
        self.assertEqual(store.count(), 0)
        self.assertEqual(store.inspect("rules"), [])

    def test_review_cannot_bypass_failure_or_incomplete_evidence(self):
        for result in (self.verify(), self.measured(new=-1)):
            self.assertIn(result["confidence"]["score"], (None, 0))
            self.assertEqual(result["human_review"]["state"], "blocked")
            with self.assertRaises(ValueError):
                human_review(self.workspace, self.run_path, "approved", "staff", "ok")
        self.assertEqual(pending_reviews(self.workspace), [])

    def test_approval_rechecks_candidate_snapshot_and_score(self):
        self.measured()
        for path in (self.candidate, self.patch, self.source):
            data = path.read_bytes()
            path.write_bytes(data + b" ")
            with self.assertRaisesRegex(ValueError, "changed"):
                human_review(self.workspace, self.run_path, "approved", "staff", "ok")
            path.write_bytes(data)
        for file in ("repair_report.json", "verification_report.json", "audit_report.json"):
            path = self.run_path / file
            data = path.read_bytes()
            changed = json.loads(data)
            if file == "verification_report.json":
                changed["confidence"]["score"] = 100
            else:
                changed["reason"] = "different"
            write_report(path, changed)
            with self.assertRaises(ValueError):
                human_review(self.workspace, self.run_path, "approved", "staff", "ok")
            path.write_bytes(data)
        self.assertEqual(len(pending_reviews(self.workspace)), 1)

    def test_threshold_auto_archive(self):
        result = self.measured(extra='<testcase name="check_type"/>')
        self.assertEqual(result["confidence"]["score"], 80)
        self.assertTrue(result["archived"])
        self.assertEqual(result["human_review"]["state"], "not_required")
        self.assertEqual(pending_reviews(self.workspace), [])

    def test_cli_signals_pending_until_explicit_approval(self):
        def invoke(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["--output", str(self.workspace), *args])
            return code, json.loads(output.getvalue())

        self.measured()
        args = ("verify", "--run", str(self.run_path), "--tested-file", str(self.candidate),
                "--baseline-junit", str(self.before), "--candidate-junit", str(self.after),
                "--target-test", "target", "--criteria", str(self.workspace / "criteria.json"))
        self.assertEqual(invoke(*args)[0], 1)
        code, queue = invoke("human-review")
        self.assertEqual(code, 0)
        self.assertEqual(queue[0]["path"], str(self.run_path))
        code, data = invoke("human-review", "--run", str(self.run_path), "--decision", "approved",
                            "--reviewer", "test", "--reason", "test only")
        self.assertEqual(code, 0)
        self.assertTrue(data["archived"])
        self.assertEqual(invoke(*args)[0], 0)
        self.assertEqual(invoke("human-review"), (0, []))

    def test_invalid_quote_and_measurements_cannot_enter_library(self):
        with self.assertRaisesRegex(ValueError, "quote"):
            self.measured(quote="Unrelated statement")
        with self.assertRaisesRegex(ValueError, "observed"):
            self.measured(new="NaN")
        self.assertFalse((self.workspace / "experience.sqlite3").exists())

    def test_unrelated_quote_from_same_section_is_not_enough(self):
        result = self.measured(quote="1.2 Limits")
        self.assertEqual(result["status"], "inconclusive")
        self.assertFalse(result["specification"]["aligned"])

    def test_baseline_only_does_not_confirm_or_reject(self):
        self.before.write_text(f"<testsuite>{TARGET}{CONTROL}</testsuite>", encoding="utf-8")
        result = verify_review(self.workspace, self.run_path, baseline_junit=self.before, target=["target"])
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["target_results"][0]["baseline"], "passed")
        self.assertFalse(result["archived"])

    def test_rejects_original_candidate_or_patch_drift_before_archiving(self):
        for path in (self.source, self.candidate, self.patch):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                with self.assertRaisesRegex(ValueError, "changed"):
                    self.verify()
                path.write_bytes(original)
        self.assertFalse((self.run_path / "verification_report.json").exists())
        self.assertFalse((self.workspace / "experience.sqlite3").exists())

    def test_checks_selected_finding_and_preserves_original_line_endings(self):
        audit = json.loads((self.run_path / "audit_report.json").read_bytes())
        repair = json.loads((self.run_path / "repair_report.json").read_bytes())
        self.assertEqual(check_review_files(self.run_path, audit, repair), "int limit = 0;\r\n")
        for change in ({"case_id": "different"}, {"finding_index": 0}, {"line_start": 2},
                       {"line_end": 2}, {"file": "other.c"}, {"scope": {**repair["scope"], "problem_type": "timers"}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_review_files(self.run_path, audit, {**repair, **change})

    def test_refuses_changed_rfc_quote_or_source_window(self):
        path = self.run_path / "audit_report.json"
        audit = json.loads(path.read_bytes())
        finding = audit["findings"][0]
        for change in ({"rfc_quote": "Unrelated text."}, {"window": {**finding["window"], "start": 2}}):
            with self.subTest(change=change):
                write_report(path, {**audit, "findings": [{**finding, **change}]})
                with self.assertRaisesRegex(ValueError, "finding"):
                    self.verify()
        self.assertFalse((self.workspace / "experience.sqlite3").exists())

    def test_requires_failing_target_normal_control_and_matching_suite(self):
        other = '<testcase name="other"><failure/></testcase>'
        for before, after, failed_check in (
            (FAIL, TARGET, "baseline_controls_preserved"),
            (FAIL.replace("failure", "error") + CONTROL, TARGET + CONTROL, "target_fails_on_baseline"),
            (FAIL + CONTROL, TARGET + CONTROL.replace("/>", ' status="notrun"/>'), "baseline_controls_preserved"),
            (FAIL + CONTROL, TARGET.replace("/>", ' disabled="true"/>') + CONTROL, "target_passes_on_candidate"),
            (FAIL + CONTROL + other, TARGET + CONTROL, "same_test_suite"),
            (FAIL + CONTROL + other, TARGET + CONTROL + other.replace("failure", "skipped"), "same_test_suite"),
            (FAIL + CONTROL, TARGET + CONTROL + '<testcase name="extra"/>', "same_test_suite"),
        ):
            with self.subTest(before=before, after=after):
                result = self.verify(before, after)
                self.assertEqual(result["status"], "inconclusive")
                self.assertFalse(result["archived"])
                self.assertIn(failed_check, [row["check"] for row in result["checks"] if not row["passed"]])
        self.assertEqual(ExperienceAgent(self.workspace / "experience.sqlite3", read_only=True).count(), 0)

    def test_failure_feedback_is_bounded_and_prioritizes_the_target(self):
        failures = "".join(f'<testcase name="{i}"><error>test {i} failed</error></testcase>' for i in range(4))
        target = FAIL.replace("<failure/>", '<failure message="' + "x" * 500 + '"/>')
        result = self.verify(FAIL + CONTROL + failures, target + CONTROL + failures)
        self.assertEqual(result["status"], "inconclusive")
        details = result["candidate_failures"]
        self.assertEqual(len(details), 3)
        self.assertEqual(details[0], {"test_id": "target", "status": "failure", "message": "x" * 240})
        self.assertEqual(details[1]["message"], "test 0 failed")

    def test_verified_evidence_cannot_be_replaced_even_by_another_pass(self):
        skipped = '<testcase name="optional"><skipped/></testcase><testcase name="second_control"/>'
        self.assertTrue(self.measured(extra=skipped)["archived"])
        saved = self.run_path / "verification_report.json"
        evidence = json.loads(saved.read_bytes())
        self.assertFalse(self.measured(extra=skipped)["archived"])
        with self.assertRaisesRegex(ValueError, "already has a verified archive"):
            self.measured(new=2, extra=skipped)
        for changed in (TARGET + CONTROL, FAIL + CONTROL):
            with self.assertRaisesRegex(ValueError, "already has a verified archive"):
                self.verify(after=changed)
        self.assertEqual(json.loads(saved.read_bytes()), evidence)

    def test_namespaces_nested_suites_and_inconsistent_counts(self):
        suite = ('<testsuites xmlns="urn:tests" tests="2"><testsuite failures="1">'
                 + FAIL + CONTROL + "</testsuite></testsuites>")
        self.before.write_text(suite, encoding="utf-8")
        self.assertEqual(junit_results(self.before)[0], {"target": "failure", "control": "passed"})
        for invalid in (
            suite.replace('tests="2"', 'tests="3"'), suite.replace('failures="1"', 'failures="0"'),
            suite.replace('tests="2"', 'tests="2" skipped="1"'),
            suite.replace(CONTROL, TARGET), suite.replace(CONTROL, "<error/>"),
            suite.replace(CONTROL, '<testcase name="control" status="pending"/>'),
        ):
            with self.subTest(invalid=invalid):
                self.before.write_text(invalid, encoding="utf-8")
                with self.assertRaises(ValueError):
                    junit_results(self.before)
