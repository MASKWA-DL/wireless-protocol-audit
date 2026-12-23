"""Draft a bounded correction for one grounded finding, without editing the submission."""

import ast
from dataclasses import asdict
from difflib import unified_diff
from pathlib import Path

from .detection_agent import citation_matches
from .experience_agent import PROJECT_STRATEGY, ExperienceAgent, ExperienceScope
from .model_agents import ModelAgents, STRING, choice
from .model_client import ModelError
from .submission import RfcSection, fingerprint

MAX_PATCH_LINES = 12
MAX_REPLACEMENT_CHARS = 4096
MAX_REPLACEMENT_LINES = 24
CONTEXT_LINES = 8


def select_finding(findings: list[dict], number: int | None = None) -> int | None:
    """Use one-based report positions. Prefer a finding that can be patched locally."""
    eligible = [i for i, row in enumerate(findings, 1) if row["status"] == "potential_deviation"]
    if number is not None:
        if number not in eligible:
            raise ValueError("Select a potential_deviation by its 1-based position in audit_report.json.")
        return number
    for i in eligible:
        row = findings[i - 1]
        if 0 <= int(row["last_line"]) - int(row["first_line"]) < MAX_PATCH_LINES:
            return i
    return eligible[0] if eligible else None


def _replacement(text: str, original: str) -> str:
    if "\x00" in text or text.strip().startswith(("```", "~~~")):
        raise ValueError("The replacement must be raw source code.")
    text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    if len(text) > MAX_REPLACEMENT_CHARS or len(text.splitlines()) > MAX_REPLACEMENT_LINES:
        raise ValueError("The proposed change exceeds the local replacement budget.")
    if original.startswith("\ufeff"):
        text = "\ufeff" + text.removeprefix("\ufeff")
    if text and original.endswith(("\n", "\r")):
        text += "\n"
    if "\r\n" in original:
        return text.replace("\n", "\r\n")
    if "\r" in original and "\n" not in original:
        return text.replace("\n", "\r")
    return text


def _stage_candidate(run_path: Path, result: dict, lines: list[str], block: str, text: str) -> dict:
    file = result["file"]
    first, last = result["line_start"], result["line_end"]
    replacement = _replacement(text, block)
    candidate = "".join(lines[:first - 1]) + replacement + "".join(lines[last:])
    digest = fingerprint(candidate)
    if digest == result["source_sha256"] or not candidate.strip():
        raise ValueError("The proposed replacement is identical to the original or empties the file.")
    if digest in result["rejected_candidates"]:
        raise ValueError("The proposal repeats a candidate that failed regression.")
    if Path(file).suffix.lower() == ".py":
        try:
            ast.parse(candidate.removeprefix("\ufeff"), filename=file)
        except SyntaxError as error:
            raise ValueError(f"The candidate was rejected by the Python parser: {error.msg}") from error

    output = run_path / "candidate" / file
    if not output.resolve().is_relative_to(run_path.resolve() / "candidate"):
        raise ValueError("Candidate path is outside the review directory.")
    diff = unified_diff(lines, candidate.splitlines(keepends=True), f"a/{file}", f"b/{file}")
    patch = "".join(s if s.endswith("\n") else s + "\n\\ No newline at end of file\n" for s in diff)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(candidate.encode("utf-8"))
    (run_path / "candidate.patch").write_bytes(patch.encode("utf-8"))
    return {
        "status": "pending_verification", "candidate_path": output.relative_to(run_path).as_posix(),
        "candidate_sha256": digest, "patch_sha256": fingerprint(patch),
    }


def memory_identity(protocol, rfc, finding, source):
    scope = ExperienceScope(protocol, rfc.rule_id, finding["problem_type"], fingerprint(rfc.text))
    digest = fingerprint(source)
    first, last = int(finding["first_line"]), int(finding["last_line"])
    case = fingerprint(f"{PROJECT_STRATEGY}:{scope}:{finding['file']}:{digest}:{first}:{last}")
    return scope, case, digest


def draft_repair(
    workspace: Path, run_path: Path, protocol: str, rfc: RfcSection,
    finding: dict, source: str, finding_index: int, agents: ModelAgents, top_k: int,
    *, previous_attempt: dict | None = None,
) -> dict:
    file = finding["file"]
    first, last = int(finding["first_line"]), int(finding["last_line"])
    lines = source.splitlines(keepends=True)
    if finding["status"] != "potential_deviation" or last > len(lines) or not citation_matches(finding, rfc):
        raise ValueError("Cannot repair a finding without a matching source range and RFC quote.")
    scope, case_id, source_hash = memory_identity(protocol, rfc, finding, source)
    result = {
        "case_id": case_id, "finding_index": finding_index,
        "scope": asdict(scope), "file": file, "line_start": first, "line_end": last,
        "status": "needs_review", "source_sha256": source_hash, "retrieval_limit": top_k,
        "matching_experiences": [], "rejected_candidates": [], "confidence": None,
    }
    if last - first + 1 > MAX_PATCH_LINES:
        return {**result, "reason": "The cited range needs a smaller, reviewed change."}

    library = workspace / "experience.sqlite3"
    result["matching_rules"] = []
    if top_k and library.is_file():
        store = ExperienceAgent(library)
        args = scope, case_id, source_hash, finding["rfc_quote"], top_k
        memories = store.recall("repair", *args)
        result["matching_experiences"] = [m for m in memories if m["layer"] == "experience"]
        result["matching_rules"] = [m for m in memories if m["layer"] == "rule"]
    shortlist = result["matching_experiences"]
    block = "".join(lines[first - 1:last])
    context = {
        "protocol": protocol, "rfc": rfc.model_context(), "finding": finding,
        "before": "".join(lines[max(0, first - 1 - CONTEXT_LINES):first - 1])[-2400:],
        "block": block, "after": "".join(lines[last:last + CONTEXT_LINES])[:2400],
        "shortlist": shortlist, "historical_test_patterns": result["matching_rules"],
    }
    if previous_attempt is not None:
        result["rejected_candidates"] = [
            *previous_attempt.get("rejected_candidates", []), previous_attempt["candidate_sha256"],
        ]
        context["previous_attempt"] = {k: v for k, v in previous_attempt.items() if k != "rejected_candidates"}

    suggestion = agents.decide(
        "repair",
        "Correct only the cited block for this RFC requirement. Return raw replacement source with "
        f"indentation, at most {MAX_REPLACEMENT_LINES} lines. Do not repeat the context or a failed fix. "
        "Use needs_review if the evidence is insufficient. Historical test patterns are observations only, "
        "never requirements. Select one experience or pattern ID only if applied.",
        context, "propose_correction",
        {"decision": choice(["candidate", "needs_review"]),
         "replacement": {"type": "string", "maxLength": MAX_REPLACEMENT_CHARS}, "reason": STRING,
         "experience_id": choice([""] + [item["id"] for item in shortlist + result["matching_rules"]])},
    )
    result["reason"] = suggestion["reason"]
    if suggestion["decision"] == "needs_review":
        return result
    try:
        result.update(_stage_candidate(run_path, result, lines, block, suggestion["replacement"]))
    except ValueError as error:
        return {**result, "reason": str(error)}
    selected = suggestion["experience_id"]
    result["experience_id"] = None
    if selected:
        store.adopt("repair", selected, case_id)
        field = "memory_rule_id" if selected in {r["id"] for r in result["matching_rules"]} else "experience_id"
        result[field] = selected
    try:
        result["experience_summary"] = agents.decide(
            "experience", "Draft a short proposed lesson, conditional on the regression tests passing.",
            {"rule_id": rfc.rule_id, "problem_type": finding["problem_type"], "observed_issue": finding["reason"],
             "candidate_reason": suggestion["reason"]},
            "draft_experience_note", {"lesson": STRING},
        )
    except ModelError as error:
        result["experience_summary_error"] = str(error)
    return result
