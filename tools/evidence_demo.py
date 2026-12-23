"""离线教学案例。采用虚构规范与 Python 字面量，模拟已有审计报告和三个候选。"""

import ast
import tempfile
from dataclasses import asdict
from pathlib import Path
from xml.etree import ElementTree as ET

from protocol_audit.experience_agent import ExperienceAgent, ExperienceScope
from protocol_audit.pipeline import write_report
from protocol_audit.project_verification import verify_review
from protocol_audit.review import prepare_submission
from protocol_audit.submission import fingerprint

RULE = "The limit must be positive."


def measure(source: Path, xml: Path, *, check_type=False) -> None:
    limit, control = ast.literal_eval(source.read_text(encoding="utf-8"))
    root = ET.Element("testsuite")
    tests = [("limit", limit, limit > 0), ("control", control, control == 42)]
    if check_type:
        tests.append(("integer_output", int(type(limit) is int), type(limit) is int))
    for name, value, passed in tests:
        case = ET.SubElement(root, "testcase", name=name)
        ET.SubElement(ET.SubElement(case, "properties"), "property", name="observed", value=str(value))
        if not passed:
            ET.SubElement(case, "failure")
    ET.ElementTree(root).write(xml, encoding="utf-8")


def demo(workspace: Path) -> None:
    source, spec, criteria = workspace / "data.py", workspace / "rfc99999.txt", workspace / "criteria.json"
    source.write_bytes(b"(0, 42)\n")
    spec.write_text("1.2 Limits\n" + RULE, encoding="utf-8")
    write_report(criteria, {"rule_id": "rfc99999:1.2", "rfc_quote": RULE,
                            "targets": {"limit": {"op": "gt", "value": 0}}})
    baseline = workspace / "baseline.xml"
    measure(source, baseline)
    for value, use_criteria in ((3, False), (-1, True), (7, True)):
        run, rfc, sources, windows = prepare_submission(source, spec, "1.2", "Demo", workspace)
        scope = ExperienceScope("Demo", rfc.rule_id, "other", fingerprint(rfc.text))
        candidate = run / "candidate" / source.name
        candidate.parent.mkdir()
        text = f"({value}, 42)\n"
        candidate.write_bytes(text.encode())
        write_report(run / "audit_report.json", {
            "case_id": "demo", "rule_id": rfc.rule_id, "protocol": scope.protocol,
            "rfc_section_sha256": scope.model_version,
            "findings": [{"status": "potential_deviation", "file": source.name, "problem_type": "other",
                          "first_line": "1", "last_line": "1", "window": windows[0].summary(), "rfc_quote": RULE}],
        })
        write_report(run / "repair_report.json", {
            "case_id": "demo", "scope": asdict(scope), "file": source.name, "status": "pending_verification",
            "finding_index": 1, "line_start": 1, "line_end": 1, "candidate_path": "candidate/data.py",
            "source_sha256": fingerprint(sources[source.name]), "candidate_sha256": fingerprint(text),
        })
        after = run / "candidate.xml"
        measure(candidate, after)
        result = verify_review(workspace, run, candidate, baseline, after, "limit",
                               criteria=criteria if use_criteria else None)
        count = ExperienceAgent(workspace / "experience.sqlite3", read_only=True).count()
        print(f"0 -> {value:2}  {result['status']:13}  评分 {result['confidence']['score']}  "
              f"审核 {result['human_review']['state']}  正式经验 {count} 条  {result['reason']}")
    print(f'python -m protocol_audit --output "{workspace}" human-review')


if __name__ == "__main__":
    root = Path("results")
    root.mkdir(exist_ok=True)
    demo(Path(tempfile.mkdtemp(prefix="evidence-demo-", dir=root)))
