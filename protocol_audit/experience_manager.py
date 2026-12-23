"""Generate reusable lessons and propose cross-case integer rules after admission."""

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from . import memory_rules, memory_views
from .confidence import digest
from .evidence import OPS
from .experience_agent import ExperienceScope, PROJECT_STRATEGY
from .model_agents import ModelAgents, choice
from .model_client import ModelClient, ModelError
from .pipeline import make_experience_agent, write_report
from .replacement import admit
from .submission import resolve_review


def _text(length):
    return {"type": "string", "maxLength": length}


class ExperienceManager:
    """A model role with two tools. The store remains the authority on admissibility."""

    def __init__(self, store):
        self.store = store
        self.agents = None

    def _ask(self, task, context, tool, fields):
        if self.agents is None:
            self.agents = ModelAgents(ModelClient.from_env())
        answer = self.agents.decide("experience", task, context, tool, fields)
        if any(not value.strip() for key, value in answer.items() if key != "reference"):
            raise ValueError("The experience agent returned an empty field.")
        return answer

    def _generate(self, repair, evidence_id):
        case = repair["case_id"]
        with closing(self.store.connect()) as db:
            saved = db.execute("SELECT content FROM agent_lessons WHERE case_id=?", (case,)).fetchone()
            if saved:
                return json.loads(saved[0])
        card = repair["experience_card"]
        observations = [{k: row[k] for k in ("test_id", "baseline", "candidate")}
                        for row in card["observations"]]
        context = {"protocol": card["protocol"], "section": card["rule_id"], "problem_type": card["problem_type"],
                   "quote": card["rfc_quote"], "measurements": observations,
                   "candidate_reason": repair.get("reason", "")[:600],
                   "controls_preserved": True, "evidence_source": card["source"],
                   "controls": next(check.get("baseline_passing") for check in repair["verification"]["checks"]
                                    if check["check"] == "baseline_controls_preserved")}
        lesson = self._ask(
            "Write one reusable experience from this admitted test. Describe what changed and why, "
            "how to check it, and a limitation. Treat the candidate reason as a hypothesis. "
            "Stay within observed behavior. Never present one output as the only valid solution.",
            context, "generate_experience",
            {"lesson": _text(140), "validation": _text(120), "limitation": _text(80)})
        # Never modify the stored repair, human decision or verification snapshots.
        with closing(self.store.connect()) as db, db:
            added = db.execute("INSERT OR IGNORE INTO agent_lessons VALUES (?,?,?,?)",
                               (case, evidence_id, self.agents.client.model, json.dumps(lesson, ensure_ascii=False)))
            if not added.rowcount:
                return json.loads(db.execute("SELECT content FROM agent_lessons WHERE case_id=?", (case,)).fetchone()[0])
            memory_views.index_card(db, case, ExperienceScope(**repair["scope"]), repair, lesson)
            admit(db, "experience", case)
        return lesson

    def _extract(self, rule):
        with closing(self.store.connect()) as db:
            seeds = memory_rules.training_examples(db, rule)
        if len(seeds) < memory_rules.MIN_TRAIN:
            return {"status": "collecting", "sources": len(seeds)}
        if any("experience" not in sample for _, sample in seeds):
            return {"status": "missing_lessons",
                    "missing_evidence_ids": [key for key, sample in seeds if "experience" not in sample]}
        protocol, section, problem, _ = json.loads(rule["scope"])
        proposal = self._ask(
            "Induce a single reusable integer condition for the named target from the three independent "
            "experiences. Each baseline violates the condition and each candidate satisfies it. "
            "Use eq, gt, ge, lt or le and a decimal integer string. Explain the common evidence and limits. "
            "When no justified common boundary exists choose defer with an empty reference. "
            "Do not prescribe a patch or decide whether a rule is active.",
            {"protocol": protocol, "section": section, "problem_type": problem,
             "target": rule["target"], "quote": rule["quote"], "examples": [sample for _, sample in seeds]},
            "extract_experience_rule",
            {"op": choice([*OPS, "defer"]), "reference": _text(32), "reason": _text(240)})
        if proposal["op"] == "defer":
            return {"status": "deferred", "reason": proposal["reason"]}
        if not re.fullmatch(r"-?(?:0|[1-9][0-9]*)", proposal["reference"]):
            raise ValueError("Rule reference must be an integer.")
        with closing(self.store.connect()) as db, db:
            status = memory_rules.accept_proposal(db, rule["id"], seeds, proposal, self.agents.client.model)
        return {"status": status, "proposal": proposal, "training_evidence": [key for key, _ in seeds]}

    def learn(self, verification):
        case = verification["case_id"]
        with closing(self.store.connect()) as db:
            saved = db.execute("SELECT repair_report FROM experiences WHERE case_id=? AND strategy=?",
                               (case, PROJECT_STRATEGY)).fetchone()
            if not saved or verification["status"] != "verified":
                raise ValueError("Learning requires an admitted, verified experience.")
            repair = json.loads(saved[0])
            evidence_id = digest(verification)
            if digest(repair["verification"]) != evidence_id:
                raise ValueError("This verification does not match the archived experience.")
        result = {"case_id": case, "evidence_id": evidence_id, "status": "completed", "rules": []}
        try:
            result["experience"] = self._generate(repair, evidence_id)
            with closing(self.store.connect()) as db:
                pending = db.execute("""SELECT r.* FROM rules r JOIN rule_experiences l ON r.id=l.rule_id
                                        WHERE l.evidence_id=? AND r.basis='awaiting_agent'
                                        ORDER BY r.target""", (evidence_id,)).fetchall()
            for rule in pending:
                try:
                    outcome = self._extract(rule)
                except ValueError as error:
                    outcome = {"status": "invalid", "reason": str(error)}
                if outcome["status"] in ("deferred", "invalid", "missing_lessons"):
                    result["status"] = "incomplete"
                result["rules"].append({"id": rule["id"], "target": rule["target"], **outcome})
        except (ModelError, ValueError) as error:
            result.update(status="unavailable", error=str(error))
        result["trace"] = self.agents.report() if self.agents else {"calls": []}
        return result


def learn_experience(workspace: Path, run: Path) -> dict:
    run = resolve_review(workspace, run)
    report = json.loads((run / "verification_report.json").read_bytes())
    result = ExperienceManager(make_experience_agent(workspace)).learn(report)
    path = run / "experience_agent_report.json"
    # Preserve the generation call when a retry only extracts a rule.
    if path.exists():
        prior = json.loads(path.read_bytes())
        if prior.get("evidence_id") == result["evidence_id"]:
            if not result["trace"]["calls"] and result["status"] == "completed" and not result["rules"]:
                result["rules"] = [r for r in prior["rules"] if "proposal" in r]
            result["trace"]["calls"] = prior["trace"]["calls"] + result["trace"]["calls"]
            if "model" not in result["trace"] and "model" in prior["trace"]:
                result["trace"]["model"] = prior["trace"]["model"]
    write_report(path, result)
    return {"path": str(path), **{k: v for k, v in result.items() if k != "trace"}}


def after_admission(workspace, run, repair, archived):
    if not archived or repair.get("experience_mode") != "agent":
        return {}
    try:
        return {"experience_agent": learn_experience(workspace, run)}
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as error:
        # The verification and review were already committed before the model was called.
        return {"experience_agent": {"status": "unavailable", "error": str(error)}}
