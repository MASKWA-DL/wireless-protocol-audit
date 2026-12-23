"""DREM walkthrough. The optional --agent flag uses the configured model for memory only."""

import argparse
from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path
import random
import tempfile

from protocol_audit.experience_agent import ExperienceAgent, ExperienceScope
from protocol_audit.pipeline import write_report
from protocol_audit.project_verification import verify_review
from protocol_audit.replacement import Cache, ROLES, fairness
from protocol_audit.review import prepare_submission
from protocol_audit.submission import fingerprint
from tools.evidence_demo import measure, RULE


def walkthrough(root, *, agent=False):
    library = ExperienceAgent(root / "experience.sqlite3")
    library.configure(experiences=3, rules=1)
    spec, criteria = root / "rfc99999.txt", root / "criteria.json"
    spec.write_text("1.2 Limits\n" + RULE, encoding="utf-8")
    write_report(criteria, {"rule_id": "rfc99999:1.2", "rfc_quote": RULE,
                            "targets": {"limit": {"op": "gt", "value": 0}}})
    stages = []
    for i, (old, new) in enumerate([(0, 1), (-1, 3), (-2, 4), (-3, 5), (-4, -1)], 1):
        source = root / f"example{i}.py"
        source.write_bytes(f"({old}, 42)\n".encode())
        run, section, sources, windows = prepare_submission(source, spec, "1.2", "Demo", root)
        scope = ExperienceScope("Demo", section.rule_id, "other", fingerprint(section.text))
        case = f"example-{i}"
        before = fingerprint(sources[source.name])
        candidate = run / "candidate" / source.name
        candidate.parent.mkdir()
        text = f"({new}, 42)\n"
        candidate.write_bytes(text.encode())
        write_report(run / "audit_report.json", {
            "case_id": case, "rule_id": scope.rule_id, "protocol": scope.protocol,
            "rfc_section_sha256": scope.model_version,
            "findings": [{"status": "potential_deviation", "file": source.name, "problem_type": "other",
                          "first_line": "1", "last_line": "1", "window": windows[0].summary(), "rfc_quote": RULE}],
        })
        review = library.recall("review", scope, case, before, RULE)
        repair = library.recall("repair", scope, case, before, RULE)
        chosen = next((r for r in repair if r["layer"] == "rule"), None)
        if chosen:
            library.adopt("repair", chosen["id"], case)
        write_report(run / "repair_report.json", {
            "case_id": case, "scope": asdict(scope), "file": source.name, "status": "pending_verification",
            "finding_index": 1, "line_start": 1, "line_end": 1, "candidate_path": "candidate/" + source.name,
            "source_sha256": before, "candidate_sha256": fingerprint(text),
            **({"experience_mode": "agent"} if agent else
               {"experience_summary": {"lesson": "正数约束允许多个不同输出。"}}),
            "evidence_checklist": review, "memory_rule_id": chosen["id"] if chosen else None,
        })
        baseline, after = run / "baseline.xml", run / "candidate.xml"
        measure(source, baseline, check_type=True)
        measure(candidate, after, check_type=True)
        result = verify_review(root, run, candidate, baseline, after, "limit", criteria=criteria)
        rule, = library.inspect("rules")
        stages.append({"case": case, "status": result["status"], "rule": rule["status"],
                       "support": rule["support"], "resident": library.count(),
                       "review_view": review, "repair_view": repair,
                       "experience_agent": result.get("experience_agent")})
    return {"agent": agent, "stages": stages,
            **{view: library.inspect(view) for view in ("rules", "roles", "stats", "events")}}


def trace(seed, n=3000):
    """Two skewed working sets plus changing locality and one-time scans."""
    rand = random.Random(seed)
    for t in range(n):
        if t % 11 == 0:
            yield "review", ("review", rand.randrange(4))
        elif (t % 150) < 22:
            yield "repair", ("scan", t)
        else:
            yield "repair", ("repair", (t//400) % 3, rand.randrange(12))


def replay(name, capacity, sequence):
    cache = Cache(capacity, protect=name == "DREM")
    records, hits, counts = {}, Counter(), Counter()
    evictions = 0
    for tick, (role, key) in enumerate(sequence):
        counts[role] += 1
        if name in ("two-list", "DREM"):
            hit, victim = cache.access(key, role)
            evictions += int(victim is not None)
        else:
            hit = key in records
            if not hit and len(records) >= capacity:
                del records[min(records, key=records.get)]
                evictions += 1
            if name == "FIFO":
                records.setdefault(key, tick)
            elif name == "LRU":
                records[key] = tick
            elif name == "LFU":
                records[key] = (records.get(key, (0,))[0]+1, tick)
            else:
                raise ValueError("Unknown policy")
        hits[role] += int(hit)
    rates = [hits[r]/counts[r] for r in ROLES]
    return dict(policy=name, capacity=capacity, overall=sum(hits.values())/sum(counts.values()),
                review=rates[0], repair=rates[1], jain=fairness(rates), evictions=evictions)


def experiment():
    sequence = list(trace(2026))
    return [replay(method, size, sequence) for size in (2, 5, 10, 20, 25, 40, 50, 100, 200)
            for method in ("FIFO", "LRU", "LFU", "two-list", "DREM")]


def markdown(report):
    lines = [
        "# 双层经验库" + ("智能体实验" if report["agent"] else "离线实验"), "",
        "样本采用虚构的整数规范，原始值不大于零，正常对照保持 42。脚本读取字面量并生成两版 JUnit，"
        "核验和 SQLite 写入经过项目代码。审计报告、候选值及规则采用行为为模拟数据。", "",
        "## 从样本到规则", "",
        "| 样本 | 候选核验 | 规则状态 | 支持来源数 | 活跃经验数 |",
        "|---|---|---|---:|---:|",
    ]
    for s in report["stages"]:
        lines.append(f'| {s["case"]} | {s["status"]} | {s["rule"]} | {s["support"]} | {s["resident"]} |')
    if report["agent"]:
        for stage in report["stages"]:
            result = stage["experience_agent"]
            if result:
                lines.extend(["", f'{stage["case"]} 经验管理 Agent 状态为 {result["status"]}。'])
    if report["stages"][3]["rule"] == "active":
        lines.extend(["", "第 4 个来源验证了从前三个来源提炼的整数条件 X ≥ 1。"
                      "最后一次输出 −1，测试判定失败，符合规则预测，因此增加一票规则支持，但没有新增正式经验。"])
    lines += ["",
              "## 同一条规则的两种反馈", "",
              "| 角色 | 检索次数 | 采用案例数 | 有明确反馈 | 正向反馈 | 平滑分数 |",
              "|---|---:|---:|---:|---:|---:|"]
    for r in report["roles"]:
        if r["layer"] == "rule":
            lines.append(f'| {r["role"]} | {r["retrieved"]} | {r["adopted"]} | {r["evaluated"]} | '
                         f'{r["successful"]} | {r["score"]:.3f} |')
    lines += ["", "复核指标统计清单是否包含本次实测目标。修复指标统计采用后候选是否通过。样本量有限，不能推断因果。", "",
              "## 有限容量置换", "",
              "使用随机种子 2026 生成 3,000 次访问。每 11 次有一次复核请求，修复请求包含短时扫描和工作集切换。"
              "每个容量下五种策略使用完全相同的顺序，缓存从空开始。two-list 为关闭角色保护的双队列对照。"
              "Jain 指数越接近 1 表示两方命中率越接近，应与总体命中率一起看。", "",
              "| 容量 | 策略 | 总命中 | 复核命中 | 修复命中 | Jain | 换出次数 |",
              "|---:|---|---:|---:|---:|---:|---:|"]
    for row in report["replacement"]:
        lines.append("| {capacity} | {policy} | {overall:.2%} | {review:.2%} | {repair:.2%} | "
                     "{jain:.3f} | {evictions} |".format(**row))
    lines += ["", "该结果只衡量这条合成访问序列。置换实验直接回放请求键，不包含匹配和模型调用。"
              "本次没有测量真实协议的修复准确率或双角色对模型表现的影响。", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", action="store_true", help="generate experiences and extract rules via model calls")
    args = parser.parse_args()
    Path("results").mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="drem-", dir="results"))
    report = walkthrough(folder, agent=args.agent)
    report["workload"] = {"seed": 2026, "requests": 3000}
    report["replacement"] = experiment()
    write_report(folder / "report.json", report)
    (folder / "report.md").write_text(markdown(report), encoding="utf-8")
    for s in report["stages"]:
        print(s["case"], s["status"], s["rule"], "support", s["support"], "resident", s["resident"])
        if s["experience_agent"]:
            print("experience_agent", s["experience_agent"]["status"], s["experience_agent"]["path"])
    for row in report["replacement"]:
        if row["capacity"] == 10:
            print(json.dumps(row))
    print(folder / "report.md")
