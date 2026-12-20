"""Regression checks for read-only JUnit comparison and grouped target verification."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from protocol_audit.experience_agent import ExperienceAgent
from protocol_audit.pipeline import write_report
from protocol_audit.project_verification import compare_junit, verify_review
from protocol_audit.review import prepare_submission
from protocol_audit.submission import fingerprint


def suite(path, **statuses):
    root = ET.Element("testsuite")
    for name, status in statuses.items():
        case = ET.SubElement(root, "testcase", classname="Parser", name=name)
        ET.SubElement(ET.SubElement(case, "properties"), "property",
                      name="observed", value="1" if status == "passed" else "0")
        if status != "passed":
            ET.SubElement(case, status, message=name)
    ET.ElementTree(root).write(path, encoding="utf-8")


class MultiTargetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.before = self.root / "baseline.xml"
        self.after = self.root / "candidate.xml"
        self.targets = ["Parser::first", "Parser::second"]
        suite(self.before, first="failure", second="failure", control="passed")
        suite(self.after, first="passed", second="passed", control="passed")

    def compare(self):
        return compare_junit(self.before, self.after, self.targets)

    def test_pure_comparison_has_no_source_claims_or_writes(self):
        result = self.compare()
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["target_tests"], self.targets)
        self.assertEqual(result["target_test"], self.targets[0])
        self.assertTrue(all(row["passed"] for row in result["target_results"]))
        self.assertFalse(any("source" in row["check"] for row in result["checks"]))
        self.assertEqual(result["baseline_junit_sha256"], hashlib.sha256(self.before.read_bytes()).hexdigest())
        self.assertEqual(result["candidate_junit_sha256"], hashlib.sha256(self.after.read_bytes()).hexdigest())
        self.assertEqual(set(self.root.iterdir()), {self.before, self.after})
        self.assertEqual(compare_junit(self.before, self.after, self.targets[0]),
                         compare_junit(self.before, self.after, self.targets[:1]))

    def test_reject_empty_malformed_or_duplicate_target_ids(self):
        for invalid in (" ", [], None, [""], ["Parser::first", 2], ["Parser::first", "Parser::first "]):
            with self.subTest(target=invalid), self.assertRaises(ValueError):
                compare_junit(self.before, self.after, invalid)

    def test_each_target_must_fail_first_then_pass(self):
        for baseline, candidate in (
            ("passed", "passed"), ("skipped", "passed"), ("error", "passed"),
            ("failure", "error"), ("failure", "skipped"), ("failure", "failure"),
        ):
            with self.subTest(baseline=baseline, candidate=candidate):
                suite(self.before, first="failure", second=baseline, control="passed")
                suite(self.after, first="passed", second=candidate, control="passed")
                result = self.compare()
                self.assertEqual(result["status"], "verification_failed")
                self.assertEqual(result["target_results"][1], {
                    "test_id": "Parser::second", "baseline": baseline, "candidate": candidate, "passed": False,
                })

    def test_target_absent_in_both_reports_does_not_count_as_covered(self):
        self.targets.append("Parser::third")
        result = self.compare()
        self.assertEqual(result["status"], "verification_failed")
        self.assertEqual(result["target_results"][-1]["baseline"], "missing")
        self.assertEqual(result["target_results"][-1]["candidate"], "missing")

    def test_unrelated_baseline_error_blocks_the_group(self):
        suite(self.before, first="failure", second="failure", control="passed", setup="error")
        suite(self.after, first="passed", second="passed", control="passed", setup="passed")
        result = self.compare()
        self.assertEqual(result["status"], "verification_failed")
        failed, = [row for row in result["checks"] if not row["passed"]]
        self.assertEqual(failed["errors"], ["Parser::setup"])
        for path, state in ((self.before, "aborted"), (self.after, "failure")):
            with self.subTest(state=state):
                document = ET.parse(path)
                document.getroot().set("status", state)
                document.write(path)
                with self.assertRaisesRegex(ValueError, "Suite"):
                    self.compare()
                del document.getroot().attrib["status"]
                document.write(path)

    def test_group_archived_once_after_all_targets_pass(self):
        source = self.root / "parser.c"
        source.write_bytes(b"int value = 0;\n")
        spec = self.root / "rfc99999.txt"
        spec.write_text("1.2 Range\nPositive values only.", encoding="utf-8")
        run, rfc, sources, windows = prepare_submission(source, spec, "1.2", "Test", self.root)
        candidate = run / "candidate" / source.name
        candidate.parent.mkdir()
        candidate.write_bytes(b"int value = 1;\n")
        scope = {"protocol": "Test", "rule_id": rfc.rule_id, "problem_type": "other",
                 "model_version": fingerprint(rfc.text)}
        write_report(run / "audit_report.json", {
            "case_id": "pair", "protocol": "Test", "rule_id": rfc.rule_id,
            "rfc_section_sha256": scope["model_version"],
            "findings": [{"status": "potential_deviation", "file": source.name, "problem_type": "other",
                          "first_line": "1", "last_line": "1", "window": windows[0].summary(),
                          "rfc_quote": "Positive values only."}],
        })
        write_report(run / "repair_report.json", {
            "case_id": "pair", "scope": scope, "file": source.name, "status": "pending_verification",
            "finding_index": 1, "line_start": 1, "line_end": 1, "candidate_path": "candidate/parser.c",
            "source_sha256": fingerprint(sources[source.name]),
            "candidate_sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
        })
        args = self.root, run, candidate, self.before, self.after
        suite(self.before, first="failure", second="passed", control="passed")
        self.assertFalse(verify_review(*args, self.targets)["archived"])
        library = self.root / "experience.sqlite3"
        self.assertEqual(ExperienceAgent(library, read_only=True).count(), 0)
        suite(self.before, first="failure", second="failure", control="passed")
        path = self.root / "criteria.json"
        for targets in (self.targets[:1], self.targets):
            write_report(path, {"rule_id": rfc.rule_id, "rfc_quote": "Positive values only.",
                                "targets": {t: {"op": "gt", "value": 0} for t in targets}})
            result = verify_review(*args, self.targets, criteria=path)
            self.assertEqual(result["status"], "verified" if len(targets) == 2 else "inconclusive")
            self.assertEqual(result["archived"], len(targets) == 2)
        self.assertFalse(verify_review(*args, self.targets, criteria=path)["archived"])
        self.assertEqual(ExperienceAgent(library, read_only=True).count(), 1)
        saved = json.loads((run / "verification_report.json").read_bytes())
        self.assertEqual(saved["target_tests"], self.targets)
        with self.assertRaisesRegex(ValueError, "already has a verified archive"):
            verify_review(*args, self.targets[0])
