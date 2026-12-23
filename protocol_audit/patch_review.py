"""One independent model pass over a staged change, before any archival decision."""

import json
from pathlib import Path

from .confidence import AXES, MANUAL_ACTIONS, POLICY, THRESHOLD, VERDICTS, digest
from .model_agents import ModelAgents, STRING, choice
from .model_client import ModelError
from .pipeline import write_report
from .submission import RfcSection

REPORT = "patch_review.json"


def _excerpt(text, first, last):
    """Keep the whole edited span, then expand in both directions up to the source budget."""
    lines = text.splitlines()
    lo, hi = min(first - 1, len(lines)), min(last, len(lines))
    left = 14_000 - sum(len(line) + 1 for line in lines[lo:hi])
    while True:
        before = (lo, hi)
        if lo and len(lines[lo-1]) + 1 <= left:
            lo -= 1
            left -= len(lines[lo]) + 1
        if hi < len(lines) and len(lines[hi]) + 1 <= left:
            left -= len(lines[hi]) + 1
            hi += 1
        if (lo, hi) == before:
            break
    return {"start_line": lo + 1, "total_lines": len(lines), "partial": lo > 0 or hi < len(lines),
            "text": "\n".join(lines[lo:hi])}


def _binding(repair):
    return {k: repair[k] for k in ("case_id", "file", "line_start", "line_end", "source_sha256",
                                   "candidate_sha256", "patch_sha256", "scope")}


def _assess(agents, context):
    fields = {}
    for axis in AXES:
        fields[axis] = choice(list(VERDICTS))
        fields[axis + "_reason"] = STRING
        fields[axis + "_check"] = STRING
    fields.update(score=choice([str(i) for i in range(101)]), explanation=STRING, human_check=STRING)
    reply = agents.decide(
        "patch_review",
        "Independently review only this staged change for functional correctness. Do not propose a patch. "
        "Assess syntax of the resulting code, compliance with the quoted RFC in its section, and impact "
        "on other code (interfaces, existing behavior, callers and state). For each axis return pass, "
        "uncertain or fail and a concrete reason tied to supplied lines or the clause. For any non-pass, "
        "provide an actionable human check stating what to inspect and what would resolve the doubt. "
        "Do not assume unseen dependencies or claim compilation or tests ran. Mark an axis uncertain if "
        "required context is absent. Base the review only on this change and the supplied RFC. Give one overall score "
        "as a decimal string from 0 to 100 for confidence in this modification after all three checks. "
        f"Explain the score. If below {THRESHOLD}, give a specific human_check with a location, question "
        "and expected observation. Use empty strings for unneeded checks.",
        context, "assess_patch", fields)
    score = int(reply["score"])
    if not reply["explanation"].strip() or not all(reply[a + "_reason"].strip() for a in AXES):
        raise ModelError("Missing explanation in patch review.")
    return {"status": "completed", "score": score, "explanation": reply["explanation"].strip(),
            "human_check": reply["human_check"].strip(),
            "checks": {a: {"verdict": reply[a], "reason": reply[a+"_reason"].strip(),
                            "check": reply[a+"_check"].strip()} for a in AXES}}


def review_patch(run: Path, agents: ModelAgents, repair: dict, finding: dict, source: str, rfc: RfcSection):
    candidate = (run / repair["candidate_path"]).read_bytes().decode("utf-8")
    first, last = repair["line_start"], repair["line_end"]
    end = last + len(candidate.splitlines()) - len(source.splitlines())
    location = {"file": repair["file"], "original_lines": [first, last],
                "candidate_lines": [first, end] if end >= first else [], "section": rfc.rule_id,
                "quote": finding["rfc_quote"]}
    context = {"location": location, "rfc": rfc.model_context(), "protocol": repair["scope"]["protocol"],
               "original": _excerpt(source, first, last), "candidate": _excerpt(candidate, first, end),
               "diff": (run / "candidate.patch").read_text(encoding="utf-8")}
    try:
        opinion = _assess(agents, context)
    except ModelError as error:
        opinion = {"status": "unavailable", "score": None, "error": str(error),
                   "explanation": "模型审核未完成，请人工检查三项内容。", "human_check": "",
                   "checks": {axis: {"verdict": "uncertain", "reason": "审核模型未给出有效结论。",
                                     "check": MANUAL_ACTIONS[axis]} for axis in AXES}}
    review = {"model": agents.client.model, "binding": _binding(repair), "location": location,
              "partial_context": context["original"]["partial"] or context["candidate"]["partial"], **opinion}
    write_report(run / REPORT, review)
    return review


def load_patch_review(run, repair):
    path = run / REPORT
    if not path.exists() and "patch_review_sha256" not in repair:
        if (repair.get("confidence") or {}).get("policy") == POLICY:
            raise ValueError("Missing patch review for a model-scored repair.")
        return None  # Existing archives and the offline control predate agent review.
    review = json.loads(path.read_bytes())
    if digest(review) != repair.get("patch_review_sha256") or review["binding"] != _binding(repair):
        raise ValueError("Patch review does not match this candidate.")
    return review
