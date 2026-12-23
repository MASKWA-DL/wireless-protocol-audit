"""Derive descriptive test patterns. Never provide predicates to the verifier."""

import hashlib
import json
from dataclasses import astuple

from .evidence import OPS
from .replacement import admit, load_cache, save_cache, log_event

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_state(layer TEXT PRIMARY KEY, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory_index(
    case_id TEXT PRIMARY KEY REFERENCES experiences(case_id), scope TEXT NOT NULL, origin TEXT,
    quote TEXT NOT NULL, targets TEXT NOT NULL, source TEXT NOT NULL, lesson TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_scope ON memory_index(scope);
CREATE TABLE IF NOT EXISTS replacement_history(
    id INTEGER PRIMARY KEY, layer TEXT, item TEXT, event TEXT, role TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rules(
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, target TEXT NOT NULL, quote TEXT,
    op TEXT, reference TEXT, basis TEXT, status TEXT NOT NULL DEFAULT 'pending',
    support INTEGER DEFAULT 0, counter INTEGER DEFAULT 0, unknown INTEGER DEFAULT 0,
    confidence REAL DEFAULT 0.5, coverage REAL DEFAULT 0, holdout TEXT,
    UNIQUE(scope, target)
);
CREATE TABLE IF NOT EXISTS rule_experiences(
    rule_id TEXT REFERENCES rules(id), evidence_id TEXT REFERENCES decisions(evidence_id),
    case_id TEXT NOT NULL, origin TEXT NOT NULL, vote TEXT NOT NULL, verified INTEGER NOT NULL,
    PRIMARY KEY(rule_id,evidence_id)
);
CREATE INDEX IF NOT EXISTS memory_origins ON rule_experiences(origin,case_id);
CREATE TABLE IF NOT EXISTS agent_lessons(
    case_id TEXT PRIMARY KEY REFERENCES experiences(case_id),
    evidence_id TEXT NOT NULL REFERENCES decisions(evidence_id),
    model TEXT NOT NULL, content TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_rules(
    rule_id TEXT PRIMARY KEY REFERENCES rules(id), model TEXT NOT NULL,
    evidence_ids TEXT NOT NULL, proposal TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS role_memory(
    role TEXT NOT NULL, layer TEXT NOT NULL, item TEXT NOT NULL, current_case TEXT NOT NULL,
    retrieved INTEGER DEFAULT 0, adopted INTEGER DEFAULT 0, passed INTEGER CHECK(passed IN (0,1)),
    PRIMARY KEY(role,layer,item,current_case)
);
"""

MIN_TRAIN = 3
MIN_COVERAGE = 0.8


def scope_key(scope):
    return json.dumps(astuple(scope), ensure_ascii=False)


def canonical(op, value):
    # Over integers, >0 and >=1 describe the same set.
    if op == "gt":
        return "ge", value+1
    if op == "lt":
        return "le", value-1
    return op, value


def infer(examples):
    """Infer a simple integer separator from paired observations of the training origins."""
    positive = {r["candidate"] for r in examples}
    negative = {r["baseline"] for r in examples}
    hypothesis = None
    if max(negative)+1 == min(positive):
        hypothesis = "ge", min(positive)
    elif min(negative)-1 == max(positive):
        hypothesis = "le", max(positive)
    elif len(positive) == 1 and min(negative) < min(positive) < max(negative):
        hypothesis = "eq", min(positive)
    conditions = {canonical(r["op"], r["value"]) for r in examples}
    if len(conditions) != 1:
        return None
    op, value = conditions.pop()
    # Gaps can admit several hypotheses. Label consensus explicitly instead of inventing a boundary.
    return op, value, "observations" if hypothesis == (op, value) else "criteria_consensus"


def _vote(rule, observation, report):
    # A failed attempt is consistent with a predicate if it predicts that failure.
    spec = report["specification"]
    if (not observation or not spec.get("aligned") or report["status"] == "inconclusive"
            or rule["op"] is None):
        return "unknown"
    left = " ".join(rule["quote"].split())
    right = " ".join(spec["rfc_quote"].split())
    if not (left in right or right in left):
        return "conflict"
    if canonical(observation["op"], observation["value"]) != (rule["op"], int(rule["reference"])):
        return "conflict"
    pair = next((t for t in report.get("target_results", []) if t["test_id"] == rule["target"]), None)
    if not pair or any(pair[k] not in ("passed", "failure") for k in ("baseline", "candidate")):
        return "unknown"
    for k in ("baseline", "candidate"):
        if OPS[rule["op"]](observation[k], int(rule["reference"])) != (pair[k] == "passed"):
            return "counter"
    return "support"


def _derive(db, rule, proposal=None):
    """Revisit evidence predating the first seed, including contradictory prior attempts."""
    entries = db.execute("""SELECT l.origin, l.evidence_id, d.verification FROM rule_experiences l
                            JOIN decisions d ON d.evidence_id=l.evidence_id
                            WHERE l.rule_id=? ORDER BY l.rowid""", (rule["id"],))
    history, seeds = [], {}
    for entry in entries:
        report = json.loads(entry["verification"])
        spec = report["specification"]
        measurement = next((r for r in spec["results"] if r["test_id"] == rule["target"]), None)
        history.append((entry["evidence_id"], measurement, report))
        if measurement and report["status"] == "verified" and len(seeds) < MIN_TRAIN:
            seeds.setdefault(entry["origin"], measurement)
    if not seeds:
        return rule
    training = list(seeds.values())
    op, ref = canonical(training[0]["op"], training[0]["value"])
    basis = "provisional"
    if proposal is not None:
        # The agent supplied the predicate. Independently check all three original criteria.
        op, ref = canonical(proposal["op"], int(proposal["reference"]))
        if len(seeds) != MIN_TRAIN or any(
            canonical(r["op"], r["value"]) != (op, ref)
            or OPS[op](r["baseline"], ref) or not OPS[op](r["candidate"], ref)
            for r in training
        ):
            raise ValueError("Proposed rule disagrees with independent training evidence.")
        basis = "agent"
    elif len(seeds) == MIN_TRAIN:
        fitted = infer(training)
        if fitted:
            op, ref, basis = fitted
        else:
            basis = "conflict"
    db.execute("UPDATE rules SET op=?, reference=?, basis=? WHERE id=?",
               (op, str(ref), basis, rule["id"]))
    rule = db.execute("SELECT * FROM rules WHERE id=?", (rule["id"],)).fetchone()
    for evidence_id, measurement, report in history:
        vote = _vote(rule, measurement, report)
        db.execute("UPDATE rule_experiences SET vote=? WHERE rule_id=? AND evidence_id=?",
                   (vote, rule["id"], evidence_id))
    return rule


def _summarize(db, rule):
    # One vote per original file. A counterexample survives later retries.
    groups = db.execute("""
        SELECT origin, MIN(rowid) AS first_seen,
               MAX(vote IN ('counter','conflict')) AS contradicts,
               MAX(vote='support') AS supports,
               MIN(CASE WHEN verified AND vote='support' THEN rowid END) AS first_good
        FROM rule_experiences WHERE rule_id=? GROUP BY origin ORDER BY first_seen
    """, (rule["id"],)).fetchall()
    counter = sum(g["contradicts"] for g in groups)
    positive = [g for g in groups if g["supports"] and not g["contradicts"]]
    support = len(positive)
    coverage = (support+counter)/len(groups)
    confidence = (support+1)/(support+counter+2)
    good = sorted(g["first_good"] for g in positive if g["first_good"] is not None)
    holdout = None
    state = "pending"
    if len(good) >= MIN_TRAIN and rule["basis"] != "awaiting_agent":
        # A qualifying holdout must first appear AFTER the third seed was collected.
        end = good[MIN_TRAIN-1]
        holdout = next((g["origin"] for g in positive if g["first_seen"] > end
                        and g["first_good"] is not None), None)
        state = "candidate"
        if holdout and coverage >= MIN_COVERAGE and confidence >= 0.8:
            state = "active"
    if counter or rule["basis"] == "conflict":
        state = "suspended"
    db.execute("""UPDATE rules SET status=?,support=?,counter=?,unknown=?,confidence=?,coverage=?,holdout=?
                  WHERE id=?""", (state, support, counter, len(groups)-support-counter, confidence,
                                  coverage, holdout, rule["id"]))
    if rule["status"] != state:
        log_event(db, "rule", rule["id"], state)
        if state == "active":
            admit(db, "rule", rule["id"])
        elif rule["status"] == "active":
            cache = load_cache(db, "rule")
            cache.forget(rule["id"])
            save_cache(db, "rule", cache)


def observe(db, scope, evidence_id, report, *, managed=False):
    origin = report.get("source_sha256")
    if not origin:
        return  # Old records without provenance cannot provide independent support.
    key = scope_key(scope)
    spec = report["specification"]
    measured = {r["test_id"]: r for r in spec["results"]}
    for target in report["target_tests"]:
        identity = "R-" + hashlib.sha256(json.dumps([key, target]).encode()).hexdigest()
        db.execute("INSERT OR IGNORE INTO rules(id,scope,target) VALUES (?,?,?)", (identity, key, target))
        row = measured.get(target)
        verified = report["status"] == "verified"
        if row and verified:
            db.execute("UPDATE rules SET quote=COALESCE(quote,?) WHERE id=?", (spec["rfc_quote"], identity))
            if managed:
                # Reserve new groups for the agent even if its provider is offline.
                # Never replace an existing fitted rule or silently fit a fallback.
                db.execute("""UPDATE rules SET basis='awaiting_agent', op=NULL, reference=NULL
                              WHERE id=? AND (basis IS NULL OR basis='provisional')""", (identity,))
        rule = db.execute("SELECT * FROM rules WHERE id=?", (identity,)).fetchone()
        vote = _vote(rule, row, report)
        added = db.execute("INSERT OR IGNORE INTO rule_experiences VALUES (?,?,?,?,?,?)",
                           (identity, evidence_id, report["case_id"], origin, vote, int(verified)))
        if added.rowcount:
            if verified and rule["basis"] in (None, "provisional"):
                rule = _derive(db, rule)
            _summarize(db, rule)


def training_examples(db, rule):
    """Freeze the first three verified origins. Later examples are never in model context."""
    rows = db.execute("""SELECT l.evidence_id, l.origin, l.case_id, d.verification,
                                a.content, a.evidence_id AS lesson_id
                         FROM rule_experiences l JOIN decisions d USING(evidence_id)
                         LEFT JOIN agent_lessons a ON a.case_id=l.case_id
                         WHERE l.rule_id=? AND l.verified=1 ORDER BY l.rowid""", (rule["id"],))
    seeds = {}
    for row in rows:
        if row["origin"] in seeds:
            continue
        spec = json.loads(row["verification"])["specification"]
        value = next(v for v in spec["results"] if v["test_id"] == rule["target"])
        example = {"baseline": value["baseline"], "candidate": value["candidate"]}
        if row["lesson_id"] == row["evidence_id"]:
            example["experience"] = json.loads(row["content"])
        seeds[row["origin"]] = (row["evidence_id"], example)
        if len(seeds) == MIN_TRAIN:
            break
    return list(seeds.values())


def accept_proposal(db, rule_id, seeds, proposal, model):
    """Recheck the snapshot under a write lock, then replay votes including held-out observations."""
    db.execute("BEGIN IMMEDIATE")
    rule = db.execute("SELECT * FROM rules WHERE id=?", (rule_id,)).fetchone()
    if rule["basis"] != "awaiting_agent" or training_examples(db, rule) != seeds:
        raise ValueError("Rule or training snapshot changed during extraction.")
    rule = _derive(db, rule, proposal)
    db.execute("INSERT INTO agent_rules VALUES (?,?,?,?)",
               (rule_id, model, json.dumps([key for key, _ in seeds]), json.dumps(proposal, ensure_ascii=False)))
    _summarize(db, rule)
    return db.execute("SELECT status FROM rules WHERE id=?", (rule_id,)).fetchone()[0]


def rule_list(db, *, provenance=False):
    active = set(load_cache(db, "rule").active)
    result = []
    for row in db.execute("SELECT * FROM rules ORDER BY rowid DESC"):
        record = dict(row)
        if record["reference"] is not None:
            record["reference"] = int(record["reference"])
        record["scope"] = json.loads(row["scope"])
        record["resident"] = row["id"] in active
        if provenance:
            if row["basis"] == "agent":
                info = db.execute("SELECT * FROM agent_rules WHERE rule_id=?", (row["id"],)).fetchone()
                record["agent"] = {"model": info["model"], "evidence_ids": json.loads(info["evidence_ids"]),
                                   "proposal": json.loads(info["proposal"])}
            record["sources"] = [dict(s) for s in db.execute(
                "SELECT * FROM rule_experiences WHERE rule_id=? ORDER BY rowid", (row["id"],))]
        result.append(record)
    return result
