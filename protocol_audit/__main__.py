"""Command-line interface for submitted source and RFC sections."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from xml.etree.ElementTree import ParseError

from .benchmark import benchmark
from .conformance import SAMPLES
from .experience_agent import ExperienceAgent
from .experience_manager import learn_experience
from .lwip_test import DEFAULT_ARCHIVE, SUITES, run_lwip_tests
from .model_agents import ModelAgents
from .model_client import ModelClient, ModelError
from .pipeline import DEFAULT_EXPERIENCE_LIMIT
from .project_verification import human_review, pending_reviews, verify_review
from .review import prepare_submission, repair_review, review_submission, revise_review
from .review_agent import review_evidence


def main(argv: list[str] | None = None) -> int:
    # python -m protocol_audit 从这里进入。--output 指定报告和经验库共用的工作目录。
    parser = argparse.ArgumentParser(description="Review project source against a selected RFC section.")
    parser.add_argument("--output", type=Path, default=Path("results/project"),
                        help="workspace for project reports and verified experience")
    commands = parser.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="index the submitted source and load the RFC section")
    review = commands.add_parser("review", help="review submitted source and draft a local correction")
    # 索引和审计共用同一组输入。用户指定源码范围、要对照的 RFC 小节和协议名。
    for command in (index, review):
        command.add_argument("--source", type=Path, required=True, help="source file or source directory")
        command.add_argument("--rfc", type=Path, required=True, help="RFC text file")
        command.add_argument("--section", required=True, help="numbered section, such as 4.4.5")
        command.add_argument("--protocol", required=True, help="protocol used to match experiences")
    review.add_argument("--windows", type=int, choices=range(1, 9), default=3,
                        help="maximum source windows reviewed")
    review.add_argument("--audit-only", action="store_true", help="save findings without drafting a patch")
    repair = commands.add_parser("repair", help="draft a correction from an existing audit")
    repair.add_argument("--run", type=Path, required=True, help="directory containing the original audit")
    repair.add_argument("--finding", type=int, help="1-based position in audit_report.json findings")
    revise = commands.add_parser("revise", help="propose another correction using failed regression evidence")
    revise.add_argument("--run", type=Path, required=True, help="directory of a review with failed regression evidence")
    for command in (review, repair, revise):
        command.add_argument("--top-k", type=int, choices=range(0, 11), default=DEFAULT_EXPERIENCE_LIMIT,
                             help="maximum combined memories per role, 0 disables retrieval")
    check = commands.add_parser("check", help="check RFC constants and compare known-case regression reports")
    check.add_argument("--protocol", help="Babel, BFD, RIPng, NHRP, DHCPv4 or IGMP. Default: all six")
    check.add_argument("--samples", type=Path, default=SAMPLES, help="RFCAudit sample root")
    check.add_argument("--checkout", type=Path, help="check headers in one local source tree without executing it")
    check.add_argument("--runtime", action="store_true", help="also compile and execute available pinned lwIP tests")
    check.add_argument("--suite", action="append", help="import an external suite, PROTOCOL=junit.xml, repeatable")
    check.add_argument("--evidence", type=Path, help="known-case JSON with baseline and candidate JUnit paths")
    check.add_argument("--require-coverage", action="store_true", help="fail unless all selected cases pass comparison")
    lwip = commands.add_parser("lwip-test", help="compile and run the selected lwIP regression suite")
    lwip.add_argument("--protocol", choices=tuple(SUITES), default="DHCPv4")
    lwip.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE, help="pinned lwIP source ZIP")
    inputs = lwip.add_mutually_exclusive_group()
    inputs.add_argument("--source", type=Path, help="trusted dhcp.c or igmp.c for baseline only")
    inputs.add_argument("--run", type=Path, help="build and execute the reviewed candidate and its baseline")
    lwip.add_argument("--target-test", action="append", help="required with --run, repeat for multiple targets")
    # verify 读取项目测试工具生成的两份 JUnit 报告，并用参测文件与目标用例核对证据。
    verify = commands.add_parser("verify", help="verify a candidate using JUnit reports from project tests")
    verify.add_argument("--run", type=Path, required=True, help="review directory printed by the review command")
    verify.add_argument("--tested-file", type=Path, help="source file from the tested candidate revision")
    verify.add_argument("--baseline-junit", type=Path, help="JUnit XML from the original revision")
    verify.add_argument("--candidate-junit", type=Path, help="JUnit XML from the corrected revision")
    verify.add_argument("--target-test", action="append", help="repeat for each required test, classname::name")
    verify.add_argument("--criteria", type=Path, help="independently defined RFC criteria in JSON")
    for command in (verify, lwip):
        command.add_argument("--review-agent", action="store_true",
                             help="ask the configured model to review evidence completeness after verification")
    advisory = commands.add_parser("review-evidence", help="review an existing verification with the model")
    learn = commands.add_parser("learn", help="generate missing experience and retry rule extraction after admission")
    learn.add_argument("--run", type=Path, required=True, help="directory of an admitted verified case")
    manual = commands.add_parser("human-review", help="list pending repairs, inspect one, or record a human decision")
    manual.add_argument("--run", type=Path, help="run directory to inspect or decide")
    manual.add_argument("--decision", choices=("approved", "declined"))
    manual.add_argument("--reviewer", default="")
    manual.add_argument("--reason", default="")
    advisory.add_argument("--run", type=Path, required=True, help="review directory containing verification_report.json")
    memory = commands.add_parser("memory", help="configure or inspect role-aware memory")
    memory.add_argument("view", choices=("stats", "lessons", "rules", "roles", "events", "configure"),
                        nargs="?", default="stats")
    memory.add_argument("--experiences", type=int, help="resident experience capacity (default 100)")
    memory.add_argument("--rules", type=int, help="resident rule capacity (default 20)")
    library = commands.add_parser("library", help="list resident verified experience records")
    library.add_argument("--status", choices=("verified", "inconclusive", "rejected", "legacy"),
                         help="show historical decisions or old ungraded entries instead of ranked experience")
    library.add_argument("--count", action="store_true", help="count resident cases or historical decisions by status")
    args = parser.parse_args(argv)

    workspace = args.output.resolve()
    try:
        if args.command == "human-review":
            if args.decision and not (args.run and args.reviewer.strip() and args.reason.strip()):
                parser.error("A decision requires --run, --reviewer and --reason")
            if not args.decision and (args.reviewer or args.reason):
                parser.error("Provide --decision to record a human review")
            data = (human_review(workspace, args.run, args.decision, args.reviewer, args.reason)
                    if args.run else pending_reviews(workspace))
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.command == "learn":
            result = learn_experience(workspace, args.run)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "completed" else 2
        if args.command == "review-evidence":
            result = review_evidence(workspace, args.run)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "completed" else 2
        if args.command == "lwip-test" and args.review_agent and not args.run:
            parser.error("--review-agent requires --run for lwip-test")
        if args.command == "memory":
            resizing = args.experiences is not None or args.rules is not None
            if resizing != (args.view == "configure"):
                parser.error("Use memory configure with --experiences and/or --rules.")
            workspace.mkdir(parents=True, exist_ok=True)
            store = ExperienceAgent(workspace / "experience.sqlite3")
            data = (store.configure(experiences=args.experiences, rules=args.rules) if resizing
                    else store.inspect(args.view))
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        if args.command == "library":
            # 以只读方式查询 SQLite。经验库尚未生成时，直接输出 0 或空列表。
            path = workspace / "experience.sqlite3"
            store = ExperienceAgent(path, read_only=True) if path.is_file() else None
            if args.status:
                rows = store.history(args.status) if store else []
                print(len(rows) if args.count else json.dumps(rows, ensure_ascii=False, indent=2))
            elif args.count:
                print(store.count() if store else 0)
            else:
                print(json.dumps(store.search(scope=None) if store else [], ensure_ascii=False, indent=2))
            return 0

        if args.command == "index":
            path, rfc, sources, windows = prepare_submission(args.source, args.rfc, args.section, args.protocol, workspace)
            result = {"path": str(path), "rule_id": rfc.rule_id, "source_files": len(sources), "indexed_windows": len(windows)}
        elif args.command == "review":
            agents = ModelAgents(ModelClient.from_env())
            result = review_submission(workspace, args.source, args.rfc, args.section, args.protocol,
                                       agents, window_limit=args.windows, top_k=args.top_k, audit_only=args.audit_only)
        elif args.command == "repair":
            result = repair_review(workspace, args.run, ModelAgents(ModelClient.from_env()), args.top_k,
                                   finding_index=args.finding)
        elif args.command == "check":
            result = benchmark(workspace, protocol=args.protocol, samples=args.samples, checkout=args.checkout,
                               runtime=args.runtime, evidence=args.evidence, require_coverage=args.require_coverage,
                               suites=args.suite)
        elif args.command == "lwip-test":
            result = run_lwip_tests(workspace, archive=args.archive, source=args.source, run=args.run,
                                    target=args.target_test, protocol=args.protocol)
        elif args.command == "revise":
            result = revise_review(workspace, args.run, ModelAgents(ModelClient.from_env()), args.top_k)
        else:
            result = verify_review(workspace, args.run, args.tested_file, args.baseline_junit,
                                   args.candidate_junit, args.target_test, criteria=args.criteria)
        if getattr(args, "review_agent", False):
            # Model unavailability or missing advisory data cannot undo a completed verification.
            try:
                result["review_agent"] = review_evidence(workspace, args.run)
            except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as error:
                result["review_agent"] = {"status": "unavailable", "error": str(error)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get("human_review", {}).get("state") in ("pending", "declined"):
            return 1
        if result.get("status") == "runtime_error":
            return 2
        # 退出码 1 表示回归验证未通过。输入无效、文件读取或模型调用出错时返回 2。
        return int(result.get("failed", False) or result.get("status") in ("rejected", "inconclusive", "baseline_failed"))
    except (KeyError, TypeError) as error:
        print(f"Error: Invalid project report or missing field: {error}", file=sys.stderr)
        return 2
    except (ModelError, OSError, ParseError, ValueError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
