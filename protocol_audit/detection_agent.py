"""Validate the submitted RFC quotation and cited line range."""

from .model_agents import ModelAgents, STRING, choice
from .submission import RfcSection, SourceWindow

KINDS = ["timers", "states", "field_handling", "response_behavior", "other"]
REVIEW_STATUS = ["potential_deviation", "no_deviation_in_excerpt", "insufficient_evidence"]


def citation_matches(finding: dict, rfc: RfcSection) -> bool:
    """Check provenance both during detection and when reopening a saved report."""
    quote = " ".join(finding["rfc_quote"].split())
    first = int(finding["first_line"] or 0)
    last = int(finding["last_line"] or 0)
    window = finding["window"]
    return (
        finding["file"] == window["file"] and 1 <= window["start"] <= first <= last <= window["end"]
        and bool(quote) and quote in " ".join(rfc.text.split())
    )


def inspect_window(
    agents: ModelAgents, rfc: RfcSection, window: SourceWindow, source: str, *, detection_memory: str,
) -> dict:
    # window 保存索引 Agent 选中的文件和起止行号，source 是该文件的完整文本。
    # 源码行号从 1 开始且包含结束行，所以 Python 切片用 start - 1 到 end。
    lines = source.splitlines()[window.start - 1:window.end]
    # 保留原文件行号，方便在审计报告中定位证据。空字符串表示没有可引用的代码行。
    numbered = {str(i): line for i, line in enumerate(lines, start=window.start)}
    line_options = [""] + list(numbered)

    # 检测 Agent 根据指定 RFC 小节和带行号的代码片段作判断。
    # potential_deviation 表示发现潜在偏差，需给出 RFC 引文、代码行范围和理由。
    # no_deviation_in_excerpt 表示当前片段未发现偏差。
    # insufficient_evidence 表示现有材料不足，例如缺少被调用函数的定义。
    # assess_source 的输出要求限定了状态、问题类型和可引用的代码行号。
    decision = agents.decide(
        "detection",
        "Review only the RFC requirement supplied and the code excerpt. "
        "detection_memory is a summary of confirmed historical defects in the same RFC scope, provided only "
        "as optional audit leads. Do not assume that the current code has those defects, and never cite "
        "historical cases as evidence. "
        "Report a potential deviation only with an exact RFC quote and relevant code line range. "
        "Use insufficient_evidence when definitions or runtime context are missing. "
        "Use empty evidence fields if a finding cannot be grounded. Do not suggest triggering inputs.",
        {"rfc": rfc.model_context(), "file": window.file, "lines": numbered, "detection_memory": detection_memory},
        "assess_source",
        {"status": choice(REVIEW_STATUS), "problem_type": choice(KINDS), "reason": STRING,
         "rfc_quote": STRING, "first_line": choice(line_options), "last_line": choice(line_options)},
    )

    finding = {"file": window.file, "window": window.summary(), **decision}
    if finding["status"] == "potential_deviation" and not citation_matches(finding, rfc):
        finding["status"] = "insufficient_evidence"
        finding["evidence_error"] = "The submission does not substantiate the model's citation."
    return finding
