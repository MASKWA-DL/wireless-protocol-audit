"""Advisory LLM review of evidence completeness, separate from independent verification."""

import hashlib
import json
from contextlib import closing
from pathlib import Path

from .experience_agent import ExperienceAgent
from .memory_views import read_review_memory
from .model_agents import ModelAgents, STRING, choice
from .model_client import ModelClient, ModelError
from .pipeline import write_report
from .submission import resolve_review


def _inventory(report: dict) -> dict:
    """Send field availability only. Do not expose measurements, labels or failure logs."""
    spec = report["specification"]
    observations = {row["test_id"]: row for row in spec["results"]}
    controls = next((row for row in report["checks"] if row["check"] == "baseline_controls_preserved"), {})
    targets = []
    for name in report["target_tests"]:
        row = observations.get(name, {})
        targets.append({"test_id": name, "baseline": "baseline" in row, "candidate": "candidate" in row})
    return {
        "rfc_quote": bool(spec.get("rfc_quote") and spec.get("aligned")),
        "baseline_report": bool(report.get("baseline_junit_sha256")),
        "candidate_report": bool(report.get("candidate_junit_sha256")),
        "control": bool(controls.get("baseline_passing")),
        "targets": targets,
    }


def review_evidence(workspace: Path, run: Path) -> dict:
    """Read the existing review view and archived evidence. Never feed this reply into verify."""
    run = resolve_review(workspace, run)
    repair = json.loads((run / "repair_report.json").read_bytes())
    report = json.loads((run / "verification_report.json").read_bytes())
    if any(repair[k] != report[k] for k in ("case_id", "source_sha256", "candidate_sha256", "status")):
        raise ValueError("Evidence and repair reports do not belong to the same verification.")
    payload = json.dumps(report, sort_keys=True, ensure_ascii=False)
    evidence_id = hashlib.sha256(payload.encode()).hexdigest()
    store = ExperienceAgent(workspace / "experience.sqlite3", read_only=True)
    with closing(store.connect()) as db:
        if not db.execute("SELECT 1 FROM decisions WHERE evidence_id=?", (evidence_id,)).fetchone():
            raise ValueError("No matching verification record in this workspace.")
        memory = read_review_memory(db, repair)

    context = {"review_memory": memory, "current_evidence": _inventory(report)}
    result = {"case_id": repair["case_id"], "evidence_id": evidence_id,
              "advisory_only": True, **context}
    agents = None
    try:
        agents = ModelAgents(ModelClient.from_env())
        result["opinion"] = agents.decide(
            "review",
            "Review evidence completeness only. Booleans indicate availability, never test success. "
            "Check the aligned quote, both reports, paired observations for each current target and a control. "
            "Use review_memory as optional context. Historical test names are not mandatory. "
            "Cite one relevant memory ID if used, otherwise an empty string. "
            "Explain missing evidence in Chinese. Never judge the code, suggest a change or approve archival.",
            context, "review_evidence_completeness",
            {"completeness": choice(["complete", "incomplete", "uncertain"]),
             "memory_id": choice([""] + [entry["id"] for entry in memory]), "reason": STRING},
        )
        result["status"] = "completed"
    except ModelError as error:
        result.update(status="unavailable", error=str(error))
    if agents:
        result["trace"] = agents.report()
    path = run / "review_agent_report.json"
    write_report(path, result)
    return {"path": str(path), "memory_count": len(memory), "status": result["status"],
            **{key: result[key] for key in ("opinion", "error") if key in result}}
