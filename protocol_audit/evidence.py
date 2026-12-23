"""Evaluate independent, declarative test criteria without executing supplied code."""

import hashlib
import json
import operator
from pathlib import Path

OPS = {"eq": operator.eq, "lt": operator.lt, "le": operator.le, "gt": operator.gt, "ge": operator.ge}
REQUIRED = {
    "original_source_matches", "candidate_source_matches", "target_fails_on_baseline",
    "target_passes_on_candidate", "baseline_suite_has_no_errors", "baseline_controls_preserved",
    "same_test_suite", "candidate_suite_has_no_failures", "specification_confirmed",
}


def evaluate_criteria(criteria: Path | dict | None, rfc: dict, rule_id: str, targets: list[str],
                      before: dict, after: dict) -> dict:
    """Use measured integers from the two reports. Never infer values from pass/fail."""
    if criteria is None:
        return {"source": "missing", "results": [], "missing": targets}
    if isinstance(criteria, Path):
        data = criteria.read_bytes()
        spec = json.loads(data)
        source = "external"
    else:
        spec = criteria
        data = json.dumps(spec, sort_keys=True).encode()
        source = "lwip"
    if not isinstance(spec, dict) or spec.get("rule_id") != rule_id:
        raise ValueError("Criteria must refer to the submitted RFC section.")
    quote = spec.get("rfc_quote")
    if (not isinstance(quote, str) or not quote.strip()
            or " ".join(quote.split()) not in " ".join(rfc["text"].split())):
        raise ValueError("Criteria must quote the submitted RFC section.")
    rules = spec.get("targets")
    if not isinstance(rules, dict):
        raise ValueError("Criteria require a targets object indexed by test ID.")
    rows, missing = [], []
    for name in targets:
        if name not in rules:
            missing.append(name)
            continue
        rule = rules[name]
        if (not isinstance(rule, dict) or set(rule) != {"op", "value"}
                or not isinstance(rule["op"], str) or rule["op"] not in OPS or type(rule["value"]) is not int):
            raise ValueError(f"Invalid integer criterion for {name}.")
        if name not in before or name not in after:
            missing.append(name)
            continue
        compare = OPS[rule["op"]]
        rows.append({"test_id": name, **rule, "baseline": before[name], "candidate": after[name],
                     "baseline_met": compare(before[name], rule["value"]),
                     "candidate_met": compare(after[name], rule["value"])})
    return {"source": source, "rule_id": rule_id, "rfc_quote": quote,
            "sha256": hashlib.sha256(data).hexdigest(), "results": rows, "missing": missing}


def classify(report: dict) -> tuple[str, str]:
    """Only comparable, actually executed assertions can count against a reused lesson."""
    checks = {item["check"]: item["passed"] for item in report["checks"]}
    if not report.get("target_tests") or checks.get("paired_reports") is False:
        return "inconclusive", "缺少可比较的两版测试报告或目标用例。"
    if not all(checks.get(k) for k in ("baseline_suite_has_no_errors", "same_test_suite",
                                      "target_fails_on_baseline")):
        return "inconclusive", "基线未确认全部目标失败，或两版用例不可比。"
    if report.get("candidate_errors"):
        return "inconclusive", "候选测试发生执行错误，需要复核测试环境。"
    if checks.get("candidate_suite_has_no_failures") is False:
        return "rejected", "候选版存在未通过的测试断言。"
    if not checks.get("baseline_controls_preserved"):
        return "inconclusive", "缺少可比的正常对照用例。"
    spec = report["specification"]
    rows = spec["results"]
    if spec["source"] == "missing":
        return "inconclusive", "回归通过，但缺少独立的规范判据。"
    if not spec.get("aligned"):
        return "inconclusive", "判据引文与选定审计引文无法对齐，需要复核。"
    if any(not row["candidate_met"] for row in rows):
        return "rejected", "候选实测值违反指定规范判据。"
    if (spec["missing"] or {r["test_id"] for r in rows} != set(report["target_tests"])
            or any(row["baseline_met"] for row in rows)):
        return "inconclusive", "部分目标缺少判据或实测值，或基线未体现该规范偏差。"
    if not REQUIRED.issubset(checks) or not all(v is True for v in checks.values()):
        return "inconclusive", "核验证据不完整。"
    return "verified", "目标满足规范判据，正常对照保持通过，回归套件无失败。"


def experience_card(scope, repair: dict, verification: dict) -> dict:
    """Summarize the decision after verification, keeping model notes separate from observations."""
    spec = verification["specification"]
    return {
        "protocol": scope.protocol, "rule_id": scope.rule_id, "problem_type": scope.problem_type,
        "status": verification["status"], "reason": verification["reason"],
        "confidence": verification.get("confidence"),
        "source": spec["source"], "rfc_quote": spec.get("rfc_quote"),
        "targets": verification["target_tests"], "observations": spec["results"],
        "missing": spec["missing"],
        "unmet_checks": [row["check"] for row in verification["checks"] if not row["passed"]],
        "model_note": repair.get("experience_summary", {}).get("lesson", "")[:240],
        "scope_limit": "仅覆盖所列用例与判据，未证明整个实现符合规范。",
    }
