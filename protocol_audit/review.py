"""Coordinate review, independent repairs and evidence-based retries."""

import json
import tempfile
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from .detection_agent import inspect_window
from .confidence import digest, review_confidence
from .patch_review import review_patch
from .experience_agent import ExperienceAgent
from .index_agent import select_window
from .model_agents import ModelAgents, STRING
from .model_client import ModelError
from .pipeline import DEFAULT_EXPERIENCE_LIMIT, write_report
from .project_verification import check_review_files
from .repair_agent import draft_repair, select_finding
from .submission import (
    RfcSection, SourceWindow, build_review_index, fingerprint, indexed_source,
    read_section, read_sources, resolve_review,
)


def prepare_submission(
    source_path: Path, rfc_path: Path, section: str, protocol: str, workspace: Path,
) -> tuple[Path, RfcSection, dict[str, str], list[SourceWindow]]:
    # index 和 review 共用这一步，先加载输入并生成按相关性排序的源码片段。
    rfc = read_section(rfc_path, section)
    sources = read_sources(source_path)
    index, windows = build_review_index(sources, rfc, protocol)
    if not windows:
        raise ValueError("The submitted source does not contain any reviewable lines.")
    runs = workspace / "reviews"
    runs.mkdir(parents=True, exist_ok=True)
    # 为本次运行创建独立目录，保存索引和输入信息，供复核和重试读取。
    run_path = Path(tempfile.mkdtemp(prefix=f"rfc{rfc.number}-", dir=runs))
    write_report(run_path / "source_index.json", index)
    write_report(run_path / "submission.json", {
        "protocol": protocol,
        "source_path": str(source_path.resolve()),
        "rfc_path": str(rfc_path.resolve()),
        "rfc": asdict(rfc),
        "source_files": len(sources),
        "indexed_windows": len(windows),
    })
    return run_path, rfc, sources, windows


@contextmanager
def _trace(agents: ModelAgents, run: Path):
    agents.start_case()
    try:
        yield
    except ModelError as error:
        raise ModelError(f"{error} Review directory: {run}") from error
    finally:
        write_report(run / "agent_trace.json", agents.report())


def _summarize_detection_history(agents: ModelAgents, protocol: str, rfc: RfcSection,
                                 history: list[dict]) -> str:
    context = {"protocol": protocol, "rfc": rfc.model_context(), "historical_defects": history}
    reply = agents.decide(
        "detection",
        "Summarize the supplied confirmed historical defects from the same RFC scope into brief audit leads "
        "for the current review. Identify recurring defect types, relevant clauses and behaviours, and note "
        "their limits. Use only the supplied history; do not claim the current code has any of these defects, "
        "do not propose a patch or a verification verdict, and do not copy the records verbatim. Respond in "
        "Chinese and keep the summary concise.",
        context, "summarize_detection_history", {"summary": STRING},
    )
    summary = reply["summary"].strip()
    if not summary:
        raise ModelError("Empty detection history summary.")
    return summary


def _repair(
    workspace: Path, run: Path, audit: dict, number: int, source: str, rfc: RfcSection,
    agents: ModelAgents, top_k: int, previous: dict | None = None,
) -> dict:
    finding = audit["findings"][number - 1]
    repair = draft_repair(workspace, run, audit["protocol"], rfc, finding, source,
                          number, agents, top_k, previous_attempt=previous)
    extra = {}
    if repair["status"] == "pending_verification":
        review = review_patch(run, agents, repair, finding, source, rfc)
        repair["patch_review_sha256"] = digest(review)
        repair["confidence"] = review_confidence(review)
        extra["patch_review"] = review
    write_report(run / "audit_report.json", {**audit, "case_id": repair["case_id"],
                                             "patch_review_required": bool(extra)})
    write_report(run / "repair_report.json", repair)
    return {"repair_status": repair["status"], "finding_index": number, "reason": repair["reason"],
            "confidence": repair["confidence"], **extra}


def review_submission(
    workspace: Path, source: Path, rfc_file: Path, section: str, protocol: str,
    agents: ModelAgents, *, window_limit: int = 3, top_k: int = DEFAULT_EXPERIENCE_LIMIT,
    audit_only: bool = False,
) -> dict:
    run, rfc, sources, pending = prepare_submission(source, rfc_file, section, protocol, workspace)
    findings = []
    total = len(pending)
    library = workspace / "experience.sqlite3"
    history = []
    if top_k and library.is_file():
        history = ExperienceAgent(library, read_only=True).detection_history(
            protocol, rfc.rule_id, fingerprint(rfc.text), {fingerprint(s) for s in sources.values()}, top_k)
    with _trace(agents, run):
        summary = _summarize_detection_history(agents, protocol, rfc, history) if history else ""
        for _ in range(min(total, window_limit)):
            window = select_window(agents, rfc, pending)
            pending.remove(window)
            findings.append(inspect_window(agents, rfc, window, sources[window.file], detection_memory=summary))

        audit = {
            "protocol": protocol, "rule_id": rfc.rule_id, "rfc_heading": rfc.heading,
            "rfc_source_line": rfc.line, "rfc_section_sha256": fingerprint(rfc.text),
            "coverage": {"indexed_windows": total, "reviewed_windows": len(findings)},
            "findings": findings,
            "detection_memory": summary,
            "detection_history": history,
        }
        # 先落盘审计证据，修复模型调用中断后可以从当前目录恢复。
        write_report(run / "audit_report.json", audit)
        numbers = [i for i, row in enumerate(findings, 1) if row["status"] == "potential_deviation"]
        result = {
            "path": str(run), "coverage": audit["coverage"], "model": agents.client.model,
            "potential_deviations": len(numbers), "finding_indices": numbers,
            "repair_status": "not_requested" if audit_only else "no_candidate",
        }
        number = select_finding(findings)
        if number and not audit_only:
            original = sources[findings[number - 1]["file"]]
            result.update(_repair(workspace, run, audit, number, original, rfc, agents, top_k))
        return result


def _failed_attempt(prior: Path, rejected: dict) -> dict:
    evidence = json.loads((prior / "verification_report.json").read_bytes())
    if (rejected["status"] not in ("verification_failed", "rejected") or evidence["status"] != rejected["status"]
            or evidence["case_id"] != rejected["case_id"]
            or evidence.get("source_sha256", rejected["source_sha256"]) != rejected["source_sha256"]
            or evidence["candidate_sha256"] != rejected["candidate_sha256"]):
        raise ValueError("A retry requires a candidate with failed regression evidence.")

    checks = []
    for row in evidence["checks"]:
        if not row["passed"]:
            checks.append({k: [str(x)[:160] for x in v[:5]] if isinstance(v, list) else v
                           for k, v in row.items()})
    if not checks:
        raise ValueError("Missing failed regression checks.")
    return {
        "candidate_sha256": rejected["candidate_sha256"],
        "rejected_candidates": rejected.get("rejected_candidates", []),
        "reason": rejected["reason"], "target_test": evidence["target_test"],
        "target_tests": evidence.get("target_tests", [evidence["target_test"]])[:10],
        "patch": (prior / "candidate.patch").read_text(encoding="utf-8")[:8192],
        "failed_checks": checks, "candidate_failures": evidence.get("candidate_failures", [])[:3],
    }


def repair_review(
    workspace: Path, prior: Path, agents: ModelAgents, top_k: int = DEFAULT_EXPERIENCE_LIMIT,
    *, finding_index: int | None = None, retry: bool = False,
) -> dict:
    prior = resolve_review(workspace, prior)
    submission = json.loads((prior / "submission.json").read_bytes())
    audit = json.loads((prior / "audit_report.json").read_bytes())
    index = json.loads((prior / "source_index.json").read_bytes())
    rfc = RfcSection(**submission["rfc"])
    if (audit["rule_id"] != rfc.rule_id or audit["protocol"] != submission["protocol"]
            or audit["rfc_section_sha256"] != fingerprint(rfc.text)):
        raise ValueError("The audit does not match the submitted RFC section or protocol.")

    previous = None
    if retry:
        rejected = json.loads((prior / "repair_report.json").read_bytes())
        source = check_review_files(prior, audit, rejected)
        previous = _failed_attempt(prior, rejected)
        finding_index = rejected.get("finding_index")
        if finding_index is None:
            # 旧报告未写入序号，按文件和行号找回当时修复的同一条发现。
            finding_index = next((
                i for i, row in enumerate(audit["findings"], 1)
                if row["status"] == "potential_deviation" and row["file"] == rejected["file"]
                and int(row["first_line"]) == rejected["line_start"]
                and int(row["last_line"]) == rejected["line_end"]
            ), 0)
    number = select_finding(audit["findings"], finding_index)
    if not number:
        raise ValueError("The audit has no grounded finding to repair.")
    if not retry:
        source = indexed_source(submission, index, audit["findings"][number - 1]["file"])

    run = Path(tempfile.mkdtemp(prefix=f"rfc{rfc.number}-", dir=prior.parent))
    write_report(run / "submission.json", {**submission, "previous_review": str(prior)})
    write_report(run / "source_index.json", index)
    audit.pop("case_id", None)
    write_report(run / "audit_report.json", audit)
    with _trace(agents, run):
        result = _repair(workspace, run, audit, number, source, rfc, agents, top_k, previous)
        return {"path": str(run), "previous_review": str(prior), **result}


def revise_review(
    workspace: Path, prior: Path, agents: ModelAgents, top_k: int = DEFAULT_EXPERIENCE_LIMIT,
) -> dict:
    return repair_review(workspace, prior, agents, top_k, retry=True)
