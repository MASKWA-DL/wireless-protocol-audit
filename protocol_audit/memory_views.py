"""Read models for post-review evidence checklists and verified repair summaries."""

import json
from .memory_rules import scope_key
from .replacement import ROLES, admit, load_cache


def review_entry(layer, item, targets):
    """Only expose the evidence checklist, even if a stored card has additional fields."""
    return {"id": item, "layer": layer, "targets": targets,
            "required_fields": ["rfc_quote", "baseline", "candidate", "control"]}


def read_review_memory(db, repair):
    """Replay just this case's review retrievals without changing cache or role statistics."""
    budget = repair.get("retrieval_limit", 10)
    if type(budget) is not int or not 0 <= budget <= 10:
        raise ValueError("Invalid review memory budget.")
    view = []
    for entry in repair.get("evidence_checklist", [])[:budget]:
        layer, item = entry["layer"], entry["id"]
        record = db.execute("""SELECT 1 FROM role_memory WHERE current_case=? AND role='review'
                            AND layer=? AND item=? AND retrieved>0""",
                            (repair["case_id"], layer, item)).fetchone()
        if not record:
            raise ValueError("No review memory retrieval for this case.")
        if layer == "experience":
            row = db.execute("SELECT targets FROM memory_index WHERE case_id=?", (item,)).fetchone()
            targets = json.loads(row[0]) if row else []
        elif layer == "rule":
            row = db.execute("SELECT target FROM rules WHERE id=?", (item,)).fetchone()
            targets = [row[0]] if row else []
        else:
            raise ValueError("Unknown review memory layer.")
        if not targets or targets != entry["targets"]:
            raise ValueError("Checklist targets differ from the original record.")
        view.append(review_entry(layer, item, targets))
    return view


def role_stats(db, role=None):
    rows = db.execute("""
        SELECT role, layer, item, SUM(retrieved) retrieved, SUM(adopted) adopted,
               COUNT(passed) evaluated, COALESCE(SUM(passed),0) successful,
               (1.0 + COALESCE(SUM(passed),0))/(2 + COUNT(passed)) score
        FROM role_memory WHERE (? IS NULL OR role=?) GROUP BY role,layer,item
        ORDER BY role,layer,item""", (role, role))
    return [dict(row) for row in rows]


def _matches(a, b):
    a, b = " ".join(a.split()), " ".join(b.split())
    return bool(a and b and (a in b or b in a))


def index_card(db, case, scope, report, lesson=None):
    card = report["experience_card"]
    origin = report.get("source_sha256") or report["verification"].get("source_sha256")
    text = (lesson["lesson"] + " 适用限制：" + lesson["limitation"]) if lesson else card.get("model_note", "")
    db.execute("""INSERT INTO memory_index VALUES (?,?,?,?,?,?,?)
                  ON CONFLICT(case_id) DO UPDATE SET lesson=excluded.lesson""",
               (case, scope_key(scope), origin, card.get("rfc_quote") or "",
                json.dumps(card["targets"][:10]), card["source"], text[:240]))


def _ranked(db, role, scope, case, origin, quote, strategy):
    stats = {x["item"]: x["score"] for x in role_stats(db, role)}
    records = {"experience": [], "rule": []}
    key = scope_key(scope)
    for row in db.execute("""
        SELECT * FROM rules r WHERE scope=? AND status='active' AND NOT EXISTS
        (SELECT 1 FROM rule_experiences l WHERE l.rule_id=r.id AND (origin=? OR case_id=?))
        ORDER BY rowid DESC""", (key, origin, case)):
        if not _matches(quote, row["quote"]):
            continue
        entry = {"layer": "rule", "id": row["id"], "targets": [row["target"]]}
        if role == "repair":
            entry.update(op=row["op"], reference=int(row["reference"]), basis=row["basis"], support=row["support"],
                         coverage=row["coverage"], confidence=row["confidence"])
            if row["basis"] == "agent":
                raw = db.execute("SELECT proposal FROM agent_rules WHERE rule_id=?", (row["id"],)).fetchone()
                entry["rationale"] = json.loads(raw[0])["reason"]
        records["rule"].append(entry)
    for row in db.execute("""
        SELECT m.* FROM memory_index m JOIN experiences e ON e.case_id=m.case_id
        WHERE e.strategy=? AND m.case_id<>? AND m.scope=? AND m.origin IS NOT ?
        ORDER BY m.rowid DESC""", (strategy, case, key, origin)):
        if not _matches(quote, row["quote"]):
            continue
        entry = {"layer": "experience", "id": row["case_id"], "targets": json.loads(row["targets"])}
        if role == "repair":
            entry.update(case_id=row["case_id"], lesson=row["lesson"], evidence_source=row["source"],
                         verified_targets=entry["targets"])
        records["experience"].append(entry)

    for layer, entries in records.items():
        cache = load_cache(db, layer)
        active = set(cache.active)
        for entry in entries:
            entry["score"] = stats.get(entry["id"], 0.5)
        entries.sort(key=lambda x: (x["id"] in active, x["score"], x.get("confidence", 0)), reverse=True)
        # Reload only on a layer miss, one cold record at a time.
        records[layer] = [e for e in entries if e["id"] in active] or entries[:1]
    return records


def lookup(db, role, scope, case, origin, quote, limit, strategy):
    if role not in ROLES or not 0 <= limit <= 10:
        raise ValueError("Invalid role or memory budget.")
    if not limit:
        return []
    pool = _ranked(db, role, scope, case, origin, quote, strategy)
    # Reserve one slot per layer when possible. Prefer a checklist rule for review.
    first, second = ("rule", "experience") if role == "review" else ("experience", "rule")
    entries = pool[first][:1] + pool[second][:1] + pool[first][1:] + pool[second][1:]
    result = []
    seen = set()
    for entry in entries:
        marker = (entry["layer"], tuple(entry["targets"]), entry.get("lesson"))
        if marker in seen:
            continue
        seen.add(marker)
        layer, item = entry["layer"], entry["id"]
        admit(db, layer, item, role)
        db.execute("""INSERT INTO role_memory(role,layer,item,current_case,retrieved) VALUES (?,?,?,?,1)
                      ON CONFLICT(role,layer,item,current_case) DO UPDATE SET retrieved=retrieved+1""",
                   (role, layer, item, case))
        if role == "review":
            # Only test identifiers are reused for evidence completeness checks.
            entry = review_entry(layer, item, entry["targets"])
        result.append(entry)
        if len(result) == limit:
            break
    return result


def adopt(db, role, item, case):
    updated = db.execute("""UPDATE role_memory SET adopted=1
                        WHERE role=? AND item=? AND current_case=? AND retrieved>0""", (role, item, case))
    if updated.rowcount != 1:
        raise ValueError("No matching retrieval for this role and case.")


def apply_feedback(db, repair, report):
    """Test relevance of the review checklist separately from the regression outcome."""
    if report["status"] == "inconclusive":
        return
    case = repair["case_id"]
    observed = {r["test_id"] for r in report["specification"]["results"]}
    checklist = read_review_memory(db, repair) if observed and report["specification"].get("aligned") else []
    for entry in checklist:
        adopt(db, "review", entry["id"], case)
        relevant = bool(observed.intersection(entry["targets"]))
        db.execute("""UPDATE role_memory SET passed=? WHERE role='review' AND item=?
                      AND current_case=? AND adopted=1""", (int(relevant), entry["id"], case))
    used = repair.get("memory_rule_id") or repair.get("experience_id")
    if used:
        if repair.get("memory_rule_id") and repair.get("experience_id"):
            raise ValueError("Only one selected memory may receive repair feedback.")
        if repair.get("memory_rule_id"):
            row = db.execute("SELECT target FROM rules WHERE id=?", (used,)).fetchone()
            if not row:
                raise ValueError("Unknown memory rule.")
            if row[0] not in observed:
                return  # No evidence about this particular target.
        updated = db.execute("""UPDATE role_memory SET passed=? WHERE role='repair' AND item=?
                            AND current_case=? AND adopted=1""",
                             (int(report["status"] == "verified"), used, case))
        if repair.get("memory_rule_id") and updated.rowcount != 1:
            raise ValueError("Cannot credit an unselected rule.")
