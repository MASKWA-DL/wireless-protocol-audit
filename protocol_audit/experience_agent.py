"""SQLite storage and retrieval. Model work lives in experience_manager."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import astuple, dataclass
from pathlib import Path

from . import memory_rules, memory_views
from .confidence import gate, review_state
from .replacement import DEFAULTS, admit, load_cache, log_event, save_cache
from .evidence import OPS, classify, experience_card

# 旧库保留原文供查阅，不将旧版的回归通过视为新版规范核验通过。
PROJECT_STRATEGY = "evidence-v2"
SCOPE_MATCH = "e.protocol = ? AND e.rule_id = ? AND e.problem_type = ? AND e.model_version = ?"

# experiences 用案例 ID 去重并成对保存审计、修复报告。
# feedback 按历史经验和使用它的案例记录回归结果，用于后续检索排序。
SCHEMA = """
CREATE TABLE IF NOT EXISTS experiences (
    case_id TEXT PRIMARY KEY,
    sample TEXT NOT NULL,
    protocol TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    problem_type TEXT NOT NULL,
    model_version TEXT NOT NULL,
    strategy TEXT NOT NULL,
    audit_report TEXT NOT NULL,
    repair_report TEXT NOT NULL,
    saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS experience_rule
    ON experiences(protocol, rule_id, problem_type, model_version);
CREATE TABLE IF NOT EXISTS decisions (
    evidence_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    candidate_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('verified', 'rejected', 'inconclusive')),
    card TEXT NOT NULL,
    verification TEXT NOT NULL,
    saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS human_reviews (
    evidence_id TEXT PRIMARY KEY REFERENCES decisions(evidence_id),
    run_name TEXT NOT NULL, snapshot TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','approved','declined')),
    reviewer TEXT, reason TEXT, decided_at TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS feedback (
    experience_id TEXT NOT NULL REFERENCES experiences(case_id),
    current_case_id TEXT NOT NULL,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    PRIMARY KEY (experience_id, current_case_id)
);
"""

# 评分为 (成功次数 + 1) / (使用次数 + 2)，从未复用的记录初始为 0.5。
# 同分时优先返回较新的记录，再用案例 ID 保持顺序稳定。
RANKED_CASES = """
SELECT e.case_id, e.sample, e.protocol, e.rule_id, e.problem_type, e.strategy, e.saved_at,
       COUNT(f.experience_id) AS prior_uses,
       COALESCE(SUM(f.passed), 0) AS successful_uses,
       (1.0 + COALESCE(SUM(f.passed), 0)) / (2 + COUNT(f.experience_id)) AS score
       {evidence}
  FROM experiences e
  LEFT JOIN feedback f ON f.experience_id = e.case_id
 WHERE e.strategy = ? AND e.case_id <> ? {scope}
 GROUP BY e.case_id
 ORDER BY score DESC, e.saved_at DESC, e.case_id
"""


@dataclass(frozen=True)
class ExperienceScope:
    # 沿用旧表的 model_version 字段保存 RFC 小节正文指纹。
    protocol: str
    rule_id: str
    problem_type: str
    model_version: str


class ExperienceAgent:
    def __init__(self, path: Path, *, read_only: bool = False):
        self.path = path
        self.read_only = read_only
        # 只有写入模式才创建表和索引，查询模式直接打开现有数据库。
        if not read_only:
            with closing(self.connect()) as connection:
                connection.executescript(SCHEMA + memory_rules.SCHEMA)
                connection.execute("BEGIN IMMEDIATE")
                self._initialize(connection)
                connection.commit()

    def _initialize(self, db):
        if db.execute("SELECT 1 FROM memory_state WHERE layer='experience'").fetchone():
            return
        for layer in DEFAULTS:
            save_cache(db, layer, load_cache(db, layer))
        # Backfill only traceable v2 evidence. Preserve earlier reports and scores.
        for row in db.execute("SELECT * FROM experiences WHERE strategy=? ORDER BY rowid", (PROJECT_STRATEGY,)):
            scope = ExperienceScope(row["protocol"], row["rule_id"], row["problem_type"], row["model_version"])
            repair = json.loads(row["repair_report"])
            saved = db.execute("SELECT content FROM agent_lessons WHERE case_id=?", (row["case_id"],)).fetchone()
            if repair.get("experience_mode") == "agent" and not saved:
                continue
            memory_views.index_card(db, row["case_id"], scope, repair, json.loads(saved[0]) if saved else None)
            admit(db, "experience", row["case_id"])
        for row in db.execute("""SELECT d.evidence_id,card,verification FROM decisions d
                               LEFT JOIN human_reviews h ON d.evidence_id=h.evidence_id
                               WHERE h.state IS NULL OR h.state='approved' ORDER BY d.rowid"""):
            info = json.loads(row["card"])
            verification = json.loads(row["verification"])
            old = db.execute("SELECT model_version,repair_report FROM experiences WHERE strategy=? AND case_id=?",
                             (PROJECT_STRATEGY, verification["case_id"])).fetchone()
            if old and info.get("problem_type"):
                scope = ExperienceScope(info["protocol"], info["rule_id"], info["problem_type"], old[0])
                managed = json.loads(old["repair_report"]).get("experience_mode") == "agent"
                memory_rules.observe(db, scope, row["evidence_id"], verification, managed=managed)
        db.execute("""INSERT OR IGNORE INTO role_memory(role,layer,item,current_case,retrieved,adopted,passed)
                      SELECT 'repair','experience',experience_id,current_case_id,1,1,passed FROM feedback
                      JOIN experiences ON experience_id=case_id WHERE strategy=?""", (PROJECT_STRATEGY,))

    def configure(self, *, experiences=None, rules=None):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for layer, size in (("experience", experiences), ("rule", rules)):
                if size is None:
                    continue
                cache = load_cache(db, layer)
                for item in cache.resize(size):
                    log_event(db, layer, item, "resize_evict")
                save_cache(db, layer, cache)
        return self.inspect("stats")

    def inspect(self, view):
        with closing(self.connect()) as db:
            if view == "lessons":
                active = self._resident(db)
                return [{"case_id": row["case_id"], "evidence_id": row["evidence_id"], "model": row["model"],
                         "resident": row["case_id"] in active, **json.loads(row["content"])}
                        for row in db.execute("SELECT * FROM agent_lessons ORDER BY rowid DESC")]
            if view == "rules":
                return memory_rules.rule_list(db, provenance=True)
            if view == "roles":
                return memory_views.role_stats(db)
            if view == "events":
                return [dict(row) for row in db.execute("SELECT * FROM replacement_history ORDER BY id DESC")]
            if view != "stats":
                raise ValueError("Unknown memory report.")
            result = {layer: load_cache(db, layer).summary() for layer in DEFAULTS}
            result["experience"]["total"] = db.execute("SELECT COUNT(*) FROM experiences WHERE strategy=?",
                                                      (PROJECT_STRATEGY,)).fetchone()[0]
            result["rule"]["states"] = dict(db.execute("SELECT status,COUNT(*) FROM rules GROUP BY status"))
            return result

    def detection_history(self, protocol, section, version, excluded_origins, limit):
        """Read admitted defects in the same scope as source material for an audit-lead summary."""
        if not 0 <= limit <= 10:
            raise ValueError("Invalid detection memory budget.")
        if not limit:
            return []
        with closing(self.connect()) as db:
            resident = self._resident(db)
            if not resident:
                return []
            rows = db.execute("""
                SELECT e.case_id, e.problem_type, e.audit_report, e.repair_report,
                       m.origin, m.source, m.quote, m.targets, m.lesson
                FROM experiences e JOIN memory_index m USING(case_id)
                WHERE e.strategy=? AND e.protocol=? AND e.rule_id=? AND e.model_version=?
                  AND m.origin IS NOT NULL AND m.source IN ('external','lwip')
                ORDER BY e.rowid DESC""", (PROJECT_STRATEGY, protocol, section, version))
            seen = set(excluded_origins)
            result = []
            for row in rows:
                if row["case_id"] not in resident or row["origin"] in seen:
                    continue
                seen.add(row["origin"])
                try:
                    audit = json.loads(row["audit_report"])
                    repair = json.loads(row["repair_report"])
                    findings = audit.get("findings", [])
                    index = repair.get("finding_index")
                    finding = None
                    if isinstance(index, int) and 1 <= index <= len(findings):
                        finding = findings[index - 1]
                    if not isinstance(finding, dict):
                        finding = next(
                            (item for item in findings if item.get("problem_type") == row["problem_type"]),
                            {},
                        )
                    result.append({
                        "case_id": row["case_id"],
                        "problem_type": row["problem_type"],
                        "rfc_quote": finding.get("rfc_quote") or row["quote"],
                        "reason": finding.get("reason", ""),
                        "targets": json.loads(row["targets"]),
                        "lesson": row["lesson"],
                        "evidence_source": row["source"],
                    })
                except (TypeError, ValueError, json.JSONDecodeError):
                    # Old migrated rows without readable audit details are not used as sources.
                    continue
                if len(result) == limit:
                    break
            return result

    def recall(self, role, scope, case, origin, quote, limit=3):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return memory_views.lookup(db, role, scope, case, origin, quote, limit, PROJECT_STRATEGY)

    def adopt(self, role, item, case):
        with closing(self.connect()) as db, db:
            memory_views.adopt(db, role, item, case)

    @staticmethod
    def _resident(db):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_state'").fetchone():
            return None
        return set(load_cache(db, "experience").active)

    def connect(self) -> sqlite3.Connection:
        if self.read_only:
            connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
        else:
            connection = sqlite3.connect(self.path, timeout=15)
        # 按字段名读取 SQL 结果，并在每个连接上启用外键检查。
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def count(self) -> int:
        with closing(self.connect()) as connection:
            active = self._resident(connection)
            return sum(active is None or row[0] in active for row in connection.execute(
                "SELECT case_id FROM experiences WHERE strategy=?", (PROJECT_STRATEGY,)))

    def history(self, status: str) -> list[dict]:
        """Return historical decisions, never used by the repair shortlist."""
        with closing(self.connect()) as db:
            if status == "legacy":
                return [dict(row) for row in db.execute(
                    "SELECT case_id, protocol, rule_id, sample, saved_at FROM experiences "
                    "WHERE strategy='source-correction' ORDER BY saved_at DESC")]
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone():
                return []
            has_queue = db.execute("SELECT 1 FROM sqlite_master WHERE name='human_reviews'").fetchone()
            join = " LEFT JOIN human_reviews h USING(evidence_id)" if has_queue else ""
            state = "h.state" if has_queue else "NULL"
            rows = db.execute(f"""SELECT d.case_id, d.candidate_sha256, d.saved_at, d.card,
                                  {state} AS human_review FROM decisions d {join}
                                  WHERE d.status=? ORDER BY d.rowid DESC""", (status,))
            return [{**dict(row), "card": json.loads(row["card"])} for row in rows]

    def search(
        self, current_case_id: str = "", *,
        limit: int | None = None, include_evidence: bool = False,
        scope: ExperienceScope | None = None,
    ) -> list[dict]:
        if limit is not None and limit < 1:
            raise ValueError("The experience limit must be positive.")
        # 只读查询不改变访问顺序。先筛选活跃记录，再应用返回数量上限。
        sql = RANKED_CASES.format(evidence=", e.repair_report" if include_evidence else "",
                                  scope="AND " + SCOPE_MATCH if scope is not None else "")
        args = (PROJECT_STRATEGY, current_case_id)
        if scope is not None:
            args += astuple(scope)
        with closing(self.connect()) as connection:
            active = self._resident(connection)
            results = []
            has_index = include_evidence and connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_index'").fetchone()
            for row in connection.execute(sql, args):
                if active is None or row["case_id"] in active:
                    results.append(dict(row))
                    if has_index:
                        item = connection.execute("SELECT lesson FROM memory_index WHERE case_id=?",
                                                  (row["case_id"],)).fetchone()
                        if item and item[0]:
                            results[-1]["lesson"] = item[0]
                    if limit is not None and len(results) >= limit:
                        break
        # 调用方请求证据时，从对应报告提取检查项和最多 240 字符的经验说明。
        if include_evidence:
            for row in results:
                report = json.loads(row.pop("repair_report"))
                card = report["experience_card"]
                row["evidence_source"] = card["source"]
                row["verified_targets"] = card["targets"][:10]
                row["passed_checks"] = [check["check"] for check in report["verification"]["checks"]]
                lesson = row.get("lesson") or report.get("experience_summary", {}).get("lesson")
                if lesson:
                    row["lesson"] = lesson[:240]
        return results

    def archive_project(
        self, scope: ExperienceScope, audit: dict, repair: dict, verification: dict,
        *, run_name: str | None = None, decision: tuple[str, str, str] | None = None,
    ) -> bool:
        # 正式审计入库前，确认审计、修复与测试证据三份报告使用同一个案例 ID。
        case_id = repair["case_id"]
        if case_id != audit.get("case_id") or case_id != verification.get("case_id"):
            raise ValueError("The audit, candidate and test evidence belong to different cases.")
        if repair.get("candidate_sha256") != verification.get("candidate_sha256"):
            raise ValueError("The candidate and test evidence refer to different revisions.")
        if not verification.get("checks") or not verification.get("specification"):
            raise ValueError("Missing verification checks or specification evidence.")
        status, reason = classify(verification)
        if (repair.get("status") != status or verification.get("status") != status
                or verification.get("reason") != reason):
            raise ValueError("Repair status does not match verification evidence.")
        passed = status == "verified"
        if passed:
            spec = verification["specification"]
            if (audit.get("rule_id") != scope.rule_id or audit.get("protocol") != scope.protocol
                    or spec.get("rule_id") != scope.rule_id or spec["source"] not in ("lwip", "external")
                    or not spec.get("rfc_quote") or not spec.get("sha256")):
                raise ValueError("Incomplete or mismatched specification evidence.")
            for row in spec["results"]:
                op = OPS.get(row.get("op"))
                if (not op or any(type(row.get(k)) is not int for k in ("baseline", "candidate", "value"))
                        or op(row["baseline"], row["value"]) or not op(row["candidate"], row["value"])):
                    raise ValueError("Observed values do not support the verified status.")
        card = experience_card(scope, repair, verification)
        if decision is not None and repair.get("experience_card") != card:
            raise ValueError("The repair evidence card changed after verification.")
        repair = {**repair, "experience_card": card}
        payload = json.dumps(verification, sort_keys=True, ensure_ascii=False)
        evidence_id = hashlib.sha256(payload.encode()).hexdigest()
        with closing(self.connect()) as connection, connection:
            added = connection.execute(
                "INSERT INTO decisions(evidence_id,case_id,candidate_sha256,status,card,verification) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(evidence_id) DO NOTHING",
                (evidence_id, case_id, repair["candidate_sha256"], status, json.dumps(card, ensure_ascii=False), payload))
            if decision is not None and added.rowcount:
                raise ValueError("No stored evidence for this human review.")
            if not added.rowcount and decision is None:
                return False
            if not gate(connection, audit, repair, verification, run_name, decision):
                return False
            if decision is not None:
                repair["human_review"] = review_state(connection, verification)
            memory_rules.observe(connection, scope, evidence_id, verification,
                                 managed=repair.get("experience_mode") == "agent")
            memory_views.apply_feedback(connection, repair, verification)
            if status == "inconclusive":
                return False
            # 仅明确通过或拒绝才反馈，每对案例仍只计算一次。
            used = repair.get("experience_id")
            if used and used != case_id:
                if not connection.execute(
                    f"SELECT 1 FROM experiences e WHERE e.case_id = ? AND e.strategy = ? AND {SCOPE_MATCH}",
                    (used, PROJECT_STRATEGY, *astuple(scope)),
                ).fetchone():
                    raise ValueError("The selected experience does not belong to this repair scope.")
                connection.execute(
                    """INSERT INTO feedback VALUES (?, ?, ?)
                       ON CONFLICT(experience_id, current_case_id) DO UPDATE SET passed=excluded.passed""",
                    (used, case_id, int(passed)),
                )
            if not passed:
                return False
            # 只有全部检查通过才归档，并将验证报告合并进修复报告。同案例重复归档时跳过。
            cursor = connection.execute(
                """INSERT INTO experiences
                    (case_id, sample, protocol, rule_id, problem_type, model_version,
                     strategy, audit_report, repair_report)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(case_id) DO NOTHING""",
                (case_id, repair["file"], *astuple(scope), PROJECT_STRATEGY,
                 json.dumps(audit, ensure_ascii=False),
                 json.dumps({**repair, "verification": verification}, ensure_ascii=False)),
            )
            # Preserve the evidence archive during an outage, but publish no empty lesson.
            if cursor.rowcount and repair.get("experience_mode") != "agent":
                memory_views.index_card(connection, case_id, scope, {**repair, "verification": verification})
                admit(connection, "experience", case_id)
            return cursor.rowcount == 1
