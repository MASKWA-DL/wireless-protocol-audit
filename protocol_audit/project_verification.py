"""Verify a staged source correction using the submitted project's test evidence."""

import hashlib
import json
from collections import Counter
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

from .detection_agent import citation_matches
from .confidence import confidence, review_confidence, review_state
from .evidence import classify, evaluate_criteria, experience_card
from .experience_agent import ExperienceScope
from .experience_manager import after_admission
from .pipeline import make_experience_agent, write_report
from .patch_review import load_patch_review, REPORT
from .submission import RfcSection, fingerprint, indexed_source, resolve_review


def _tag(node: ElementTree.Element) -> str:
    return node.tag.rsplit("}", 1)[-1]


def _case_result(node: ElementTree.Element) -> tuple[str, str]:
    # 一些测试框架把跳过、禁用或失败状态写在属性中，不能一律当作通过。
    markers = {_tag(child): child for child in node}
    flags = {node.get(key, "").strip().lower() for key in ("status", "result")}
    if node.get("disabled", "").lower() in ("true", "1"):
        flags.add("disabled")
    for status, aliases in (
        ("error", {"error", "errored"}),
        ("failure", {"failure", "failed", "fail"}),
        ("skipped", {"skipped", "skip", "notrun", "disabled", "suppressed", "ignored"}),
    ):
        if status in markers or flags & aliases:
            detail = markers.get(status, node)
            message = detail.get("message") or detail.text or detail.get("type") or ""
            return status, " ".join(message[:1000].split())[:240]
    if flags - {"", "run", "completed", "passed", "pass", "success", "successful"}:
        raise ValueError(f"Unknown JUnit status for {node.get('name')}.")
    return "passed", ""


def junit_results(path: Path, *, messages: dict[str, str] | None = None,
                  observations: dict | None = None) -> tuple[dict[str, str], str]:
    data = path.read_bytes()
    root = ElementTree.fromstring(data)
    if _tag(root) not in ("testsuite", "testsuites"):
        raise ValueError(f"Expected a JUnit test suite in {path.name}.")
    results = {}

    def read_suite(suite: ElementTree.Element) -> Counter:
        counts = Counter()
        for node in suite:
            tag = _tag(node)
            if tag in ("testsuite", "testsuites"):
                counts.update(read_suite(node))
            elif tag in ("failure", "error"):
                raise ValueError(f"Suite-level {tag} in {path.name}.")
            elif tag == "testcase":
                name = (node.get("name") or "").strip()
                group = (node.get("classname") or "").strip()
                if not name:
                    raise ValueError(f"A JUnit test case in {path.name} has no name.")
                test_id = f"{group}::{name}" if group else name
                if test_id in results:
                    raise ValueError(f"Duplicate JUnit test ID in {path.name}: {test_id}")
                status, message = _case_result(node)
                if observations is not None and status in ("passed", "failure"):
                    values = [prop.get("value") for group_node in node if _tag(group_node) == "properties"
                              for prop in group_node if _tag(prop) == "property" and prop.get("name") == "observed"]
                    if values:
                        if len(values) != 1 or not (values[0] or "").removeprefix("-").isdecimal():
                            raise ValueError(f"Expected one observed integer for {test_id}.")
                        observations[test_id] = int(values[0])
                results[test_id] = status
                counts[status] += 1
                if messages is not None and status in ("failure", "error"):
                    messages[test_id] = message
        # 汇总数字与用例明细冲突时，拒绝把不完整的报告作为通过证据。
        states = {suite.get(key, "").strip().lower() for key in ("status", "result")}
        if states & {"error", "errored", "aborted", "cancelled", "canceled", "interrupted"}:
            raise ValueError(f"Suite execution did not complete successfully in {path.name}.")
        if states & {"fail", "failed", "failure"} and not (counts["failure"] or counts["error"]):
            raise ValueError(f"Suite failure without matching JUnit test details in {path.name}.")
        for key, count in (("tests", counts.total()), ("failures", counts["failure"]), ("errors", counts["error"])):
            if key in suite.attrib and int(suite.attrib[key]) != count:
                raise ValueError(f"Inconsistent JUnit {key} count in {path.name}.")
        # 部分框架分开统计禁用与跳过的用例，二者在此均不作为通过项。
        for key in ("skipped", "disabled"):
            if key in suite.attrib and not 0 <= int(suite.attrib[key]) <= counts["skipped"]:
                raise ValueError(f"Inconsistent JUnit {key} count in {path.name}.")
        return counts

    read_suite(root)
    if not results:
        raise ValueError(f"No test cases were found in {path.name}.")
    return results, hashlib.sha256(data).hexdigest()


def check_review_files(
    run_path: Path, audit: dict, repair: dict, tested_file: Path | None = None,
) -> str:
    """Validate a resolved review's evidence and return the original source with its line endings."""
    if repair["status"] not in ("pending_verification", "verification_failed", "verified", "rejected", "inconclusive"):
        raise ValueError("This review has no staged candidate.")
    submission = json.loads((run_path / "submission.json").read_bytes())
    rfc = RfcSection(**submission["rfc"])
    scope = repair["scope"]
    if not (audit.get("case_id") == repair["case_id"]
            and scope["protocol"] == audit["protocol"] == submission["protocol"]
            and scope["rule_id"] == audit["rule_id"] == rfc.rule_id
            and scope["model_version"] == audit["rfc_section_sha256"] == fingerprint(rfc.text)):
        raise ValueError("The audit and repair reports belong to different cases or RFC sections.")
    if "finding_index" not in repair:
        raise ValueError("This review lacks a selected RFC finding. Start a new review.")
    position = repair["finding_index"]
    findings = audit.get("findings", [])
    if type(position) is not int or not 1 <= position <= len(findings):
        raise ValueError("Invalid finding index in the repair report.")
    finding = findings[position - 1]
    if (finding.get("status") != "potential_deviation" or finding.get("file") != repair["file"]
            or finding.get("problem_type") != scope["problem_type"] or not citation_matches(finding, rfc)
            or str(finding.get("first_line")) != str(repair["line_start"])
            or str(finding.get("last_line")) != str(repair["line_end"])):
        raise ValueError("The staged correction does not match the selected audit finding.")

    index = json.loads((run_path / "source_index.json").read_bytes())
    name = repair["file"]
    original = indexed_source(submission, index, name)
    if fingerprint(original) != repair["source_sha256"]:
        raise ValueError("The original source changed. Submit a new review.")

    staged = Path(repair["candidate_path"])
    candidate = (run_path / staged).resolve()
    if staged != Path("candidate") / name or not candidate.is_relative_to(run_path / "candidate"):
        raise ValueError("The staged candidate path is outside the review's candidate folder or mismatched.")
    expected = repair["candidate_sha256"]
    if expected == repair["source_sha256"] or hashlib.sha256(candidate.read_bytes()).hexdigest() != expected:
        raise ValueError("The staged candidate changed or is identical to the original. Start a new review.")
    if tested_file is not None and tested_file.resolve(strict=True) != candidate:
        if hashlib.sha256(tested_file.read_bytes()).hexdigest() != expected:
            raise ValueError("The tested source file does not match the staged candidate.")
    if "patch_sha256" in repair:
        if hashlib.sha256((run_path / "candidate.patch").read_bytes()).hexdigest() != repair["patch_sha256"]:
            raise ValueError("The staged patch changed. Start a new review.")
    return original


def compare_junit(baseline_junit: Path, candidate_junit: Path, target: str | list[str], *,
                  observations: tuple[dict, dict] | None = None) -> dict:
    """Compare report contents only. Source binding and archival are handled by verify_review."""
    requested = [target] if isinstance(target, str) else target
    if not isinstance(requested, list) or not requested or any(
        not isinstance(name, str) or not name.strip() for name in requested
    ):
        raise ValueError("Provide one or more non-empty target test IDs.")
    targets = [name.strip() for name in requested]
    target_set = set(targets)
    if len(targets) != len(target_set):
        raise ValueError("Duplicate target test IDs are not allowed.")

    before, baseline_hash = junit_results(baseline_junit, observations=observations[0] if observations else None)
    messages = {}
    after, candidate_hash = junit_results(candidate_junit, messages=messages,
                                         observations=observations[1] if observations else None)
    baseline_errors = sorted(test_id for test_id, status in before.items() if status == "error")
    baseline_misses = [name for name in targets if before.get(name) != "failure"]
    candidate_misses = [name for name in targets if after.get(name) != "passed"]
    # 修复前通过的用例用作正常对照。候选报告里缺失或跳过的对照用例也会被标记。
    controls = sorted(test_id for test_id, status in before.items() if status == "passed")
    regressed = [test_id for test_id in controls if after.get(test_id) != "passed"]
    failures = sorted((test_id for test_id, status in after.items() if status in ("error", "failure")),
                      key=lambda test_id: (test_id not in target_set, test_id))
    newly_skipped = sorted(test_id for test_id, status in after.items()
                           if status == "skipped" and before.get(test_id) != "skipped")
    checks = [
        {"check": "target_fails_on_baseline", "passed": not baseline_misses, "not_failing": baseline_misses},
        {"check": "target_passes_on_candidate", "passed": not candidate_misses, "not_passing": candidate_misses},
        {"check": "baseline_suite_has_no_errors", "passed": not baseline_errors, "errors": baseline_errors},
        {"check": "baseline_controls_preserved", "passed": bool(controls) and not regressed,
         "baseline_passing": len(controls), "regressed_or_missing": regressed},
        {"check": "same_test_suite", "passed": before.keys() == after.keys() and not newly_skipped,
         "missing": sorted(before.keys() - after.keys()), "added": sorted(after.keys() - before.keys()),
         "newly_skipped": newly_skipped},
        {"check": "candidate_suite_has_no_failures", "passed": not failures, "failures": failures},
    ]
    passed = all(check["passed"] for check in checks)
    return {
        "status": "verified" if passed else "verification_failed",
        "target_test": targets[0],
        "target_tests": targets,
        "target_results": [
            {"test_id": name, "baseline": before.get(name, "missing"), "candidate": after.get(name, "missing"),
             "passed": before.get(name) == "failure" and after.get(name) == "passed"}
            for name in targets
        ],
        "baseline_junit_sha256": baseline_hash,
        "candidate_junit_sha256": candidate_hash,
        "candidate_errors": [k for k, v in after.items() if v == "error"],
        "candidate_failures": [
            {"test_id": test_id[:160], "status": after[test_id], "message": messages[test_id]}
            for test_id in failures[:3]
        ],
        "checks": checks,
    }


def verify_review(
    workspace: Path, run_path: Path, tested_file: Path | None = None,
    baseline_junit: Path | None = None, candidate_junit: Path | None = None,
    target: str | list[str] | None = None, *, criteria: Path | dict | None = None,
) -> dict:
    run_path = resolve_review(workspace, run_path)
    audit = json.loads((run_path / "audit_report.json").read_bytes())
    repair = json.loads((run_path / "repair_report.json").read_bytes())
    check_review_files(run_path, audit, repair, tested_file)
    inputs = (tested_file, baseline_junit, candidate_junit, target)
    before, after = {}, {}
    if all(item is None for item in inputs) and criteria is None:
        comparison = {"checks": [{"check": "paired_reports", "passed": False}], "target_tests": []}
    elif (baseline_junit is not None and candidate_junit is None and tested_file is None
          and isinstance(target, list) and target and criteria is None):
        baseline, digest = junit_results(baseline_junit)
        if len(set(target)) != len(target) or any(not t.strip() for t in target):
            raise ValueError("Expected nonempty, unique test IDs.")
        comparison = {
            "target_tests": target, "baseline_junit_sha256": digest,
            "target_results": [{"test_id": t, "baseline": baseline.get(t, "missing")} for t in target],
            "checks": [{"check": "paired_reports", "passed": False}],
        }
    elif any(item is None for item in inputs):
        raise ValueError("Supply tested file, both JUnit reports and target tests together, or only --run.")
    else:
        comparison = compare_junit(baseline_junit, candidate_junit, target, observations=(before, after))
    rfc = json.loads((run_path / "submission.json").read_bytes())["rfc"]
    spec = evaluate_criteria(criteria, rfc, audit["rule_id"], comparison["target_tests"], before, after)
    if criteria is not None:
        finding = audit["findings"][repair["finding_index"] - 1]
        cited = " ".join(finding["rfc_quote"].split())
        required = " ".join(spec["rfc_quote"].split())
        spec["aligned"] = cited in required or required in cited
    confirmed = spec.get("aligned", False) and bool(spec["results"]) and not spec["missing"] and all(
        not row["baseline_met"] and row["candidate_met"] for row in spec["results"])
    verification = {
        **comparison, "specification": spec,
        "case_id": repair["case_id"],
        "source_sha256": repair["source_sha256"],
        "candidate_sha256": repair["candidate_sha256"],
        "checks": [
            {"check": "original_source_matches", "passed": True},
            {"check": "candidate_source_matches", "passed": True},
            *comparison["checks"],
            {"check": "specification_confirmed", "passed": confirmed},
        ],
    }
    verification["status"], verification["reason"] = classify(verification)
    review = load_patch_review(run_path, repair)
    if audit.get("patch_review_required") and review is None:
        raise ValueError("Missing required patch review.")
    if review is not None:
        if repair["confidence"] != review_confidence(review):
            raise ValueError("Patch review score does not match this candidate.")
        verification["patch_review"] = review
    verification["confidence"] = confidence(verification)
    if repair["status"] == "verified":
        prior = json.loads((run_path / "verification_report.json").read_bytes())
        if "confidence" not in prior:
            verification.pop("confidence")  # Preserve immutable pre-scoring archives.
        if verification["status"] != "verified" or prior != verification:
            raise ValueError("This candidate already has a verified archive. Start a separate review for new evidence.")
        with closing(make_experience_agent(workspace).connect()) as db:
            human = review_state(db, prior)
        return {**prior, "human_review": human, "archived": False, "path": str(run_path)}

    repair["status"] = verification["status"]
    repair["confidence"] = verification["confidence"]
    scope = ExperienceScope(**repair["scope"])
    repair["experience_card"] = experience_card(scope, repair, verification)
    store = make_experience_agent(workspace)
    archived = store.archive_project(scope, audit, repair, verification, run_name=run_path.name)
    with closing(store.connect()) as db:
        repair["human_review"] = review_state(db, verification)
    write_report(run_path / "verification_report.json", verification)
    write_report(run_path / "repair_report.json", repair)
    return {**verification, "human_review": repair["human_review"], "archived": archived, "path": str(run_path),
            **after_admission(workspace, run_path, repair, archived)}


def pending_reviews(workspace: Path) -> list[dict]:
    # Allow inspection immediately after a patch is proposed. Only the SQLite
    # queue of independently verified cases accepts archival decisions.
    waiting = []
    for path in sorted((workspace / "reviews").glob("*/" + REPORT)):
        run = path.parent
        if not (run / "repair_report.json").is_file():
            continue
        repair = json.loads((run / "repair_report.json").read_bytes())
        if repair["status"] not in ("pending_verification", "inconclusive"):
            continue
        score = review_confidence(load_patch_review(run, repair))
        if score["requires_human_review"]:
            waiting.append({"path": str(run), "case_id": repair["case_id"], "state": "awaiting_verification",
                            "candidate_sha256": repair["candidate_sha256"], "confidence": score})
    if not (workspace / "experience.sqlite3").is_file():
        return waiting
    with closing(make_experience_agent(workspace).connect()) as db:
        rows = db.execute("""SELECT run_name, created_at, d.case_id, d.candidate_sha256, verification
                             FROM human_reviews h JOIN decisions d USING(evidence_id)
                             WHERE state='pending' ORDER BY h.rowid""")
        return [{"path": str(workspace / "reviews" / row["run_name"]), "case_id": row["case_id"],
                 "candidate_sha256": row["candidate_sha256"], "created_at": row["created_at"],
                 "state": "pending", "confidence": json.loads(row["verification"])["confidence"]}
                for row in rows] + waiting


def human_review(workspace: Path, run: Path, decision: str | None = None,
                 reviewer: str = "", reason: str = "") -> dict:
    run = resolve_review(workspace, run)
    repair = json.loads((run / "repair_report.json").read_bytes())
    audit = json.loads((run / "audit_report.json").read_bytes())
    check_review_files(run, audit, repair)
    review = load_patch_review(run, repair)
    if review and repair["status"] == "pending_verification":
        if decision is not None:
            raise ValueError("Verify the candidate before deciding on admission.")
        return {"path": str(run), "status": repair["status"], "confidence": review_confidence(review),
                "patch_review": review, "patch": str(run / "candidate.patch"),
                "candidate": str(run / repair["candidate_path"]), "archived": False}
    report = json.loads((run / "verification_report.json").read_bytes())
    if review != report.get("patch_review"):
        raise ValueError("The patch review differs from the verified report.")
    if any(report[k] != repair[k] for k in ("case_id", "candidate_sha256", "source_sha256", "status")):
        raise ValueError("The current repair does not match the verification.")
    if (not report.get("confidence") or report["confidence"] != confidence(report)
            or repair.get("confidence") != report["confidence"]):
        raise ValueError("Missing or inconsistent confidence evidence.")
    store = make_experience_agent(workspace)
    archived = False
    if decision is not None:
        archived = store.archive_project(ExperienceScope(**repair["scope"]), audit, repair, report,
                                         run_name=run.name, decision=(decision, reviewer, reason))
    with closing(store.connect()) as db:
        human = review_state(db, report)
    if decision is not None:
        repair["human_review"] = human
        write_report(run / "repair_report.json", repair)
    return {"path": str(run), "file": repair["file"], "candidate_sha256": report["candidate_sha256"],
            "candidate": str(run / repair["candidate_path"]), "patch": str(run / "candidate.patch")
            if repair.get("patch_sha256") else None, "status": report["status"], "confidence": report["confidence"],
            "specification": report["specification"], "human_review": human, "archived": archived,
            "patch_review": review,
            **after_admission(workspace, run, repair, archived)}
