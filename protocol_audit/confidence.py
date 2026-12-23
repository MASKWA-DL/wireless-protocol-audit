"""Route model-reviewed repairs, preserving legacy evidence scores for old and offline reports."""

import hashlib
import json

from .evidence import classify

THRESHOLD = 80
AXES = {"syntax": "修改后语法", "rfc": "RFC 符合性", "impact": "周边代码与原有行为"}
VERDICTS = ("pass", "uncertain", "fail")
POLICY = "patch-review-v1"
MANUAL_ACTIONS = {
    "syntax": "在项目环境解析或编译候选文件，确认修改处语法有效。",
    "rfc": "对照所引条款，核实修改后的行为和边界值是否满足要求。",
    "impact": "检查调用方和未修改分支，复测原先正常的用例。",
}


def review_confidence(review):
    """Route the model's score verbatim. No point weights or model votes."""
    score = review["score"]
    if review["status"] == "completed":
        if type(score) is not int or not 0 <= score <= 100 or set(review["checks"]) != set(AXES):
            raise ValueError("Invalid patch review score or axes.")
    elif review["status"] != "unavailable" or score is not None:
        raise ValueError("Invalid patch review status.")
    tasks = []
    for axis, title in AXES.items():
        check = review["checks"][axis]
        if check["verdict"] not in VERDICTS:
            raise ValueError("Invalid patch review verdict.")
        if check["verdict"] != "pass" or check["check"]:
            tasks.append({"aspect": title, "reason": check["reason"],
                          "action": check["check"] or MANUAL_ACTIONS[axis]})
    if review["human_check"] or (score is not None and score < THRESHOLD and not tasks):
        tasks.append({"aspect": "综合判断", "reason": review["explanation"],
                      "action": review["human_check"] or "对照所引条款逐行检查补丁，复测目标和正常对照。"})
    return {"policy": POLICY, "score": score, "threshold": THRESHOLD, "reasons": [review["explanation"]],
            "requires_human_review": score is None or score < THRESHOLD or bool(tasks),
            "location": review["location"], "human_checks": tasks}


def digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def confidence(report: dict) -> dict:
    if "patch_review" in report:
        return review_confidence(report["patch_review"])
    status, reason = classify(report)
    result = {"policy": "evidence-v1", "threshold": THRESHOLD, "score": None,
              "points": {}, "reasons": [reason], "requires_human_review": False}
    if status != "verified":
        if status == "rejected":
            result["score"] = 0
        return result

    controls = next(row for row in report["checks"] if row["check"] == "baseline_controls_preserved")
    n_controls = controls.get("baseline_passing", 0)
    n_targets = len(set(report["target_tests"]))
    # classify() already requires every mandatory check. Only breadth/provenance vary.
    points = {"citation": 10, "file_integrity": 10, "specification": 25, "regression": 25,
              "multiple_targets": 10 if n_targets >= 2 else 0,
              "multiple_controls": 10 if n_controls >= 2 else 0,
              "local_execution": 10 if report["specification"]["source"] == "lwip" else 0}
    reasons = []
    if not points["multiple_targets"]:
        reasons.append("只验证了一个目标用例。")
    if not points["multiple_controls"]:
        reasons.append("正常对照不足两个。")
    if not points["local_execution"]:
        reasons.append("使用外部测试报告，框架未直接执行两版测试。")
    score = sum(points.values())
    return {**result, "score": score, "points": points, "reasons": reasons,
            "targets": n_targets, "controls": n_controls, "requires_human_review": score < THRESHOLD}


def snapshot(audit: dict, repair: dict) -> str:
    # Workflow metadata is derived from SQLite. Bind the submitted reports and patch hashes.
    return digest({"audit": audit, "repair": {k: v for k, v in repair.items() if k != "human_review"}})


def review_state(db, verification: dict) -> dict:
    row = db.execute("""SELECT state, reviewer, reason, decided_at, run_name FROM human_reviews
                        WHERE evidence_id=?""", (digest(verification),)).fetchone()
    if row:
        return dict(row)
    if verification["status"] != "verified":
        return {"state": "blocked"}
    if verification.get("confidence", {}).get("requires_human_review"):
        raise ValueError("Missing human review record. Use the original workspace and evidence.")
    return {"state": "not_required"}


def gate(db, audit, repair, verification, run_name, decision):
    """Gate all positive memory side effects within the archive transaction."""
    if audit.get("patch_review_required") and "patch_review" not in verification:
        raise ValueError("Missing required patch review.")
    calculated = confidence(verification)
    if ("patch_review" in verification or "patch_review_sha256" in repair) and (
            digest(verification.get("patch_review")) != repair.get("patch_review_sha256")):
        raise ValueError("Patch review does not match the repair report.")
    if verification.get("confidence", calculated) != calculated:
        raise ValueError("Confidence does not match the verification evidence.")
    if verification["status"] != "verified" or not calculated["requires_human_review"]:
        if decision is not None:
            raise ValueError("Only verified low-confidence repairs are eligible for human review.")
        return True
    if not run_name:
        raise ValueError("A run directory is required for human review.")
    key = digest(verification)
    signature = snapshot(audit, repair)
    if decision is None:
        db.execute("""INSERT INTO human_reviews(evidence_id,run_name,snapshot,state)
                      VALUES (?,?,?,'pending') ON CONFLICT(evidence_id) DO NOTHING""",
                   (key, run_name, signature))
        return False
    state, reviewer, reason = decision
    if state not in ("approved", "declined") or not reviewer.strip() or not reason.strip():
        raise ValueError("Provide a reviewer name, an explicit decision and a reason.")
    changed = db.execute("""UPDATE human_reviews SET state=?, reviewer=?, reason=?, decided_at=CURRENT_TIMESTAMP
                            WHERE evidence_id=? AND run_name=? AND snapshot=? AND state='pending'""",
                         (state, reviewer.strip(), reason.strip(), key, run_name, signature))
    if not changed.rowcount:
        raise ValueError("No matching pending review. Check the run, evidence and report integrity.")
    return state == "approved"
