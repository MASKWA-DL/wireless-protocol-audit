"""All memory tests use integer teaching examples and real temporary SQLite files."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import random
import unittest

from protocol_audit.experience_agent import ExperienceAgent
from protocol_audit.memory_rules import infer
from protocol_audit.replacement import Cache, fairness
from test_experience_agent import SCOPE, reports
from tools.memory_demo import walkthrough, replay, trace


class MemoryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = ExperienceAgent(Path(folder.name) / "memory.db")

    def record(self, name, value=1, *, origin=None, op="gt", ref=0, passed=True,
               target="limit", repair_data=None, outcome=None):
        audit, repair, evidence = reports(name, passed=passed)
        repair.update(repair_data or {})
        spec = evidence["specification"]
        spec["results"][0].update(test_id=target, baseline=0, candidate=value, op=op, value=ref)
        evidence.update(source_sha256=origin or name, target_tests=[target],
                        target_results=[{"test_id": target, "baseline": "failure",
                                         "candidate": outcome or ("passed" if passed else "failure")}])
        return self.store.archive_project(SCOPE, audit, repair, evidence)

    def seed(self, target="limit"):
        for i in range(1, 5):
            self.record(f"{target}-{i}", i, target=target)

    def rule(self):
        row, = self.store.inspect("rules")
        return row

    def recall(self, role, case="next", origin="new", quote="Positive limits", limit=3, scope=SCOPE):
        return self.store.recall(role, scope, case, origin, quote, limit)

    def test_dedup_holdout_and_conflict(self):
        for idx in range(3):
            self.record(str(idx), idx+1)
        self.record("duplicate", 4, origin="1")
        self.assertEqual((self.rule()["status"], self.rule()["support"]), ("candidate", 3))
        self.assertFalse(self.record("duplicate", 4, origin="1"))
        self.assertEqual(len(self.rule()["sources"]), 4)
        self.record("new", 7)
        rule = self.rule()
        self.assertEqual((rule["status"], rule["holdout"], rule["basis"]), ("active", "new", "observations"))
        self.assertEqual((rule["op"], rule["reference"]), ("ge", 1))
        self.assertTrue(rule["resident"])
        self.record("also-positive", 9, op="ge", ref=1)
        self.assertEqual(self.rule()["status"], "active")
        self.record("contradiction", 9, op="gt", ref=2)
        self.assertEqual(self.rule()["status"], "suspended")
        self.assertFalse(self.rule()["resident"])
        self.assertNotIn("rule", [x["layer"] for x in self.recall("repair")])

    def test_failed_attempt_can_support_an_existing_pattern(self):
        self.record("failure-first", -2, passed=False)
        self.seed()
        self.assertEqual(self.rule()["support"], 5)
        self.assertEqual(self.rule()["counter"], 0)
        self.assertEqual(self.store.count(), 4)
        self.record("counter", -1, passed=False, outcome="passed")
        self.assertEqual(self.rule()["counter"], 1)
        self.assertEqual(self.rule()["status"], "suspended")

    def test_distinct_feedback_and_visibility(self):
        self.seed()
        review = self.recall("review", "f")
        repair = self.recall("repair", "f")
        for entry in review:
            self.assertEqual(set(entry), {"id", "layer", "targets", "required_fields"})
            self.store.adopt("review", entry["id"], "f")
        chosen = next(x for x in repair if x["layer"] == "rule")
        self.store.adopt("repair", chosen["id"], "f")
        self.record("f", -1, passed=False,
                    repair_data={"memory_rule_id": chosen["id"], "evidence_checklist": review})
        summary = {r["role"]: r for r in self.store.inspect("roles") if r["layer"] == "rule"}
        self.assertAlmostEqual(summary["review"]["score"], 2/3)
        self.assertAlmostEqual(summary["repair"]["score"], 1/3)
        self.assertFalse(self.recall("review", quote="another topic"))
        self.assertFalse(self.recall("repair", scope=replace(SCOPE, model_version="changed")))
        self.assertFalse(self.recall("review", limit=0))
        self.assertNotIn("rule", [e["layer"] for e in self.recall("review", origin="limit-1")])
        with self.assertRaises(ValueError):
            self.store.adopt("repair", chosen["id"], "never-retrieved")

    def test_capacity_misses_history_and_atomic_resize(self):
        self.store.configure(experiences=2, rules=1)
        self.seed("a")
        self.seed("b")
        self.assertEqual(self.store.count(), 2)
        self.assertEqual(len(self.store.search()), 2)
        self.assertEqual(len(self.store.history("verified")), 8)
        self.assertEqual(sum(r["resident"] for r in self.store.inspect("rules")), 1)
        self.assertEqual(len(self.store.inspect("rules")[0]["sources"]), 4)
        with self.assertRaises(ValueError):
            self.store.configure(experiences=1, rules=0)
        self.assertEqual(self.store.count(), 2)
        saved = ExperienceAgent(self.store.path)
        self.assertEqual(saved.inspect("stats")["experience"]["capacity"], 2)
        self.assertTrue(any(r["event"] == "evict" for r in saved.inspect("events")))
        self.assertEqual(saved.configure(experiences=1)["experience"]["active"], 1)

    def test_cold_reload_after_scope_miss(self):
        self.store.configure(experiences=1)
        self.record("old")
        self.record("current")
        found = self.recall("repair", "current", "current")
        self.assertEqual(found[0]["id"], "old")
        self.assertEqual(self.store.inspect("events")[0]["event"], "reload")
        self.assertEqual(self.store.inspect("stats")["experience"]["hit_rates"]["repair"], 0)

    def test_upgrade_existing_v2_store(self):
        self.seed()
        with closing(self.store.connect()) as db, db:
            for table in ("memory_state", "memory_index", "role_memory", "rule_experiences", "rules", "replacement_history"):
                db.execute(f"DROP TABLE {table}")
        self.assertEqual(ExperienceAgent(self.store.path, read_only=True).count(), 4)
        restored = ExperienceAgent(self.store.path)
        self.assertEqual(restored.inspect("rules")[0]["status"], "active")
        self.assertEqual(restored.count(), 4)

    def test_holdout_must_not_have_been_seen_before_training_completed(self):
        self.record("f", -1, passed=False)
        for i in range(3):
            self.record(str(i), i+1)
        self.record("old-source", 3, origin="f")
        self.assertEqual(self.rule()["status"], "candidate")
        self.record("fresh", 3)
        self.assertEqual(self.rule()["status"], "active")

    def test_ambiguous_boundaries_are_reported_as_consensus(self):
        self.assertEqual(infer([dict(op="gt", value=0, baseline=-5, candidate=7)]*3),
                         ("ge", 1, "criteria_consensus"))

    def test_uncertain_origins_reduce_coverage_without_negative_votes(self):
        from protocol_audit.evidence import classify
        self.seed()
        for name in ("u1", "u2"):
            audit, repair, evidence = reports(name)
            evidence["source_sha256"] = name
            evidence["specification"].update(missing=["limit"], results=[])
            evidence["status"], evidence["reason"] = classify(evidence)
            repair["status"] = evidence["status"]
            self.store.archive_project(SCOPE, audit, repair, evidence)
        rule = self.rule()
        self.assertEqual((rule["status"], rule["unknown"], rule["counter"]), ("candidate", 2, 0))
        self.assertAlmostEqual(rule["coverage"], 4/6)
        self.assertFalse(rule["resident"])

    def test_real_signed_off_demo_files(self):
        report = walkthrough(self.store.path.parent)
        self.assertEqual([s["rule"] for s in report["stages"]],
                         ["pending", "pending", "candidate", "active", "active"])
        self.assertEqual(report["stats"]["experience"]["active"], 3)
        self.assertEqual(report["stats"]["experience"]["total"], 4)
        self.assertEqual(report["rules"][0]["support"], 5)
        self.assertEqual(report["stages"][-1]["status"], "rejected")
        self.assertEqual({r["role"]: r["successful"] for r in report["roles"] if r["layer"] == "rule"},
                         {"review": 1, "repair": 0})

    def test_untrusted_checklist_cannot_change_score_or_rules(self):
        self.seed()
        view = self.recall("review", "f")
        view[0]["targets"] = ["another"]
        with self.assertRaisesRegex(ValueError, "Checklist"):
            self.record("f", repair_data={"evidence_checklist": view})
        self.assertEqual(self.rule()["support"], 4)
        self.assertEqual(len(self.store.history("verified")), 4)
        self.assertTrue(all(r["evaluated"] == 0 for r in self.store.inspect("roles")))


class CacheTests(unittest.TestCase):
    def test_replay_matches_manual_hit_count(self):
        sequence = [("review", "a"), ("repair", "b"), ("review", "a"), ("repair", "b")]
        self.assertEqual(list(trace(1, 12)), list(trace(1, 12)))
        for policy in ("FIFO", "LRU", "LFU", "two-list", "DREM"):
            result = replay(policy, 2, sequence)
            self.assertEqual((result["overall"], result["jain"], result["evictions"]), (0.5, 1, 0))

    def test_ghost_reaccess_moves_recent_budget(self):
        cache = Cache(2, protect=False)
        for key in ("a", "b", "c"):
            cache.access(key, "repair")
        self.assertEqual(cache.target, 1)
        cache.access("a", "repair")
        self.assertEqual(cache.target, 2)
        cache.access("d", "repair")
        cache.access(cache.cold_frequent[0], "repair")
        self.assertEqual(cache.target, 1)

    def test_role_floor_and_jain(self):
        cache = Cache(2)
        cache.access("a", "review")
        for i in range(20):
            cache.access(i, "repair")
        self.assertIn("a", cache.active)
        self.assertTrue(cache.access("a", "review")[0])
        self.assertAlmostEqual(fairness([1,1]), 1)
        self.assertIsNone(fairness([0,0]))

    def test_random_trace_invariants(self):
        rand = random.Random(2026)
        cache = Cache(1)
        for i in range(1500):
            if i%50 == 0:
                cache.resize(rand.randint(1, 12))
            cache.access(rand.randrange(30), rand.choice(("review","repair",None)))
            keys = cache.active + cache.cold_recent + cache.cold_frequent
            self.assertEqual(len(set(keys)), len(keys))
            self.assertLessEqual(len(cache.active), cache.capacity)
            self.assertLessEqual(len(keys), 2*cache.capacity)
            self.assertEqual(set(cache.owners), set(cache.active))
            self.assertTrue(0 <= cache.target <= cache.capacity)
