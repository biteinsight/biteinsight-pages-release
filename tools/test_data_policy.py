import copy
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import data_policy as policy


def snapshot(slug="sample-menu"):
    captured = "2020-03-04T15:00:00Z"
    url = "https://example.org/menu"
    restaurant = dict(id="fixture-1", slug=slug, name="Sample Restaurant", address="1 Sample St",
                      city="Ormond Beach", city_slug="ormond-beach", state_code="FL", postal_code="32174",
                      hours="", phone="", description="", coverage="partial", status="listed",
                      source_url=url, source_snapshot_at=captured, verified_at=None)
    dish = dict(id="d-1", name="Sample dish", description="", display_price="$10.00", price_kind="fixed",
                price_minor=1000, availability="listed", currency="USD", options=[], source_bubble_id=None,
                source_url=url, source_snapshot_at=captured, detail_observed_at=None)
    return dict(restaurant=restaurant, sections=[dict(id="c-1", name="Dinner", items=[dish],
                                                       description="", supplement=False)],
                provenance=dict(source_url=url, captured_at=captured, reference="restaurant-menu-1"))


class CandidatePolicyTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / "renderer.py").write_text("# locked\n")
        self.base, tree = self.commit("renderer")
        self.enterContext(patch.object(policy, "RENDERER_TREE", tree))

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD"), self.git("rev-parse", "HEAD^{tree}")

    def write(self, path, value):
        obj = self.repo / path
        obj.parent.mkdir(exist_ok=True)
        obj.write_text(json.dumps(value))

    def addition(self):
        self.write("published-menus/sample-menu.json", snapshot())
        self.write("withdrawals.json", [])
        commit, tree = self.commit("new menu")
        policy.check(self.repo, commit, self.base, tree)
        return commit

    def test_add_correct_withdraw_then_refuse_deleted_or_modified_evidence(self):
        prev = self.addition()
        updated = snapshot()
        updated["sections"][0]["items"][0].update(display_price="$12.25", price_minor=1225)
        self.write("published-menus/sample-menu.json", updated)
        following, tree = self.commit("correct")
        policy.check(self.repo, following, prev, tree)
        self.write("withdrawals.json", ["sample-menu"])
        receipt = dict(slug="sample-menu", reference="private-request-1", received_at="2020-03-05T15:00:00Z")
        self.write("withdrawal-records/sample-menu.json", receipt)
        withdrawn, tree = self.commit("withdraw")
        policy.check(self.repo, withdrawn, following, tree)
        self.write("withdrawals.json", [])
        restored, tree = self.commit("restore")
        with self.assertRaisesRegex(policy.PolicyError, "Withdrawal reversed"):
            policy.check(self.repo, restored, withdrawn, tree)
        self.write("withdrawals.json", ["sample-menu"])
        self.write("withdrawal-records/sample-menu.json", {**receipt, "reference": "replacement"})
        changed, tree = self.commit("edit evidence")
        with self.assertRaisesRegex(policy.PolicyError, "evidence changed"):
            policy.check(self.repo, changed, withdrawn, tree)

    def test_renderer_stale_or_wrong_candidate_and_deletion(self):
        prev = self.addition()
        self.git("checkout", "-q", "-b", "other", self.base)
        self.write("withdrawals.json", [])
        stale, tree = self.commit("other history")
        with self.assertRaises(policy.PolicyError):
            policy.check(self.repo, stale, prev, tree)
        with self.assertRaisesRegex(policy.PolicyError, "Candidate tree"):
            policy.check(self.repo, stale, self.base, "f" * 40)
        (self.repo / "renderer.py").write_text("# changed\n")
        altered, tree = self.commit("changed code")
        with self.assertRaisesRegex(policy.PolicyError, "Pinned renderer"):
            policy.check(self.repo, altered, stale, tree)
        self.git("checkout", "-q", "--detach", prev)
        (self.repo / "published-menus/sample-menu.json").unlink()
        missing, tree = self.commit("drop menu")
        with self.assertRaisesRegex(policy.PolicyError, "removed"):
            policy.check(self.repo, missing, prev, tree)

    def test_exact_renderer_upgrade_does_not_expand_routine_authority(self):
        (self.repo / "renderer.py").write_text("# next reviewed renderer\n")
        candidate, tree = self.commit("reviewed code")
        self.enterContext(patch.object(policy, "PREVIOUS_RENDERER", self.base))
        self.enterContext(patch.object(policy, "RENDERER_COMMIT", candidate))
        self.enterContext(patch.object(policy, "RENDERER_TREE", tree))
        policy.check(self.repo, candidate, self.base, tree)
        self.git("commit", "--allow-empty", "-qm", "different head same bytes")
        alternate = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(policy.PolicyError, "Pinned renderer"):
            policy.check(self.repo, alternate, self.base, tree)
        self.write("withdrawals.json", [])
        following, data_tree = self.commit("routine data")
        policy.check(self.repo, following, candidate, data_tree)
        (self.repo / "renderer.py").write_text("# unauthorized code\n")
        changed, changed_tree = self.commit("different renderer")
        with self.assertRaisesRegex(policy.PolicyError, "Pinned renderer"):
            policy.check(self.repo, changed, following, changed_tree)

    def test_safe_inputs_and_public_prices(self):
        good = snapshot()
        for field, value in (("source_url", "https://biteinsight.com/checkout"),
                             ("source_url", "https://biteinsight.com/restaurant/thai-and-i-bunnell-fl"),
                             ("website", "javascript:go()"), ("website", "https://example.org\\@biteinsight.com"),
                             ("verified_at", "2020-03-04T15:00:00Z"), ("status", "withdrawn")):
            data = copy.deepcopy(good)
            data["restaurant"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(policy.PolicyError):
                policy.menu_record(data, "sample-menu")
        data = copy.deepcopy(good)
        dish = data["sections"][0]["items"][0]
        for text_price in ("$9876.54", "$9,876.54"):
            dish.update(display_price=text_price, price_minor=900)
            with self.subTest(text_price=text_price), self.assertRaisesRegex(policy.PolicyError, "prices differ"):
                policy.menu_record(data, "sample-menu")
            dish["price_minor"] = 987654
            policy.menu_record(data, "sample-menu")
        data = copy.deepcopy(good)
        data["restaurant"]["source_snapshot_at"] = "2019-01-01T00:00:00Z"
        with self.assertRaisesRegex(policy.PolicyError, "provenance date"):
            policy.menu_record(data, "sample-menu")
        with self.assertRaisesRegex(policy.PolicyError, "backwards"):
            policy.compare_menu(good, data)
        with self.assertRaisesRegex(policy.PolicyError, "Duplicate JSON key"):
            policy.parse(b'{"status":"listed","status":"listed"}')

    def test_renderer_repin_keeps_existing_data_editable_and_validated(self):
        previous = self.addition()
        correction = snapshot("historical-menu")
        self.write("menu-updates/historical-menu.json", correction)
        previous, _ = self.commit("existing correction")
        (self.repo / "renderer.py").write_text("# next reviewed renderer\n")
        baseline, baseline_tree = self.commit("reviewed renderer with live menu data")
        self.enterContext(patch.object(policy, "PREVIOUS_RENDERER", previous))
        self.enterContext(patch.object(policy, "RENDERER_COMMIT", baseline))
        self.enterContext(patch.object(policy, "RENDERER_TREE", baseline_tree))
        policy.check(self.repo, baseline, previous, baseline_tree)

        updated = snapshot()
        updated["sections"][0]["items"][0].update(display_price="$12.25", price_minor=1225)
        self.write("published-menus/sample-menu.json", updated)
        correction["sections"][0]["items"][0]["description"] = "Source wording"
        self.write("menu-updates/historical-menu.json", correction)
        added = snapshot("another-menu")
        added["restaurant"]["id"] = "fixture-2"
        self.write("published-menus/another-menu.json", added)
        candidate, tree = self.commit("routine update after renderer transition")
        policy.check(self.repo, candidate, baseline, tree)

        updated["sections"][0]["items"][0]["price_minor"] = 5
        self.write("published-menus/sample-menu.json", updated)
        invalid, invalid_tree = self.commit("invalid data still rejected")
        with self.assertRaisesRegex(policy.PolicyError, "prices differ"):
            policy.check(self.repo, invalid, candidate, invalid_tree)
        self.git("checkout", "-q", "--detach", candidate)
        (self.repo / "published-menus/sample-menu.json").unlink()
        deleted, deleted_tree = self.commit("old baseline menu removed")
        with self.assertRaisesRegex(policy.PolicyError, "removed"):
            policy.check(self.repo, deleted, candidate, deleted_tree)

    def test_renderer_repin_preserves_withdrawals_and_immutable_receipts(self):
        previous = self.addition()
        self.write("withdrawals.json", ["sample-menu"])
        receipt = dict(slug="sample-menu", reference="original-evidence",
                       received_at="2020-03-05T15:00:00Z")
        self.write("withdrawal-records/sample-menu.json", receipt)
        previous, tree = self.commit("withdraw before renderer transition")
        policy.check(self.repo, previous, self.base, tree)
        (self.repo / "renderer.py").write_text("# next reviewed renderer\n")
        baseline, baseline_tree = self.commit("reviewed renderer with withdrawal history")
        self.enterContext(patch.object(policy, "PREVIOUS_RENDERER", previous))
        self.enterContext(patch.object(policy, "RENDERER_COMMIT", baseline))
        self.enterContext(patch.object(policy, "RENDERER_TREE", baseline_tree))
        policy.check(self.repo, baseline, previous, baseline_tree)

        self.write("withdrawals.json", [])
        reversed_commit, reversed_tree = self.commit("reverse baseline withdrawal")
        with self.assertRaisesRegex(policy.PolicyError, "Withdrawal reversed"):
            policy.check(self.repo, reversed_commit, baseline, reversed_tree)
        self.git("checkout", "-q", "--detach", baseline)
        self.write("withdrawal-records/sample-menu.json", {**receipt, "reference": "replacement"})
        altered, altered_tree = self.commit("replace baseline evidence")
        with self.assertRaisesRegex(policy.PolicyError, "evidence changed"):
            policy.check(self.repo, altered, baseline, altered_tree)
        self.git("checkout", "-q", "--detach", baseline)
        self.write("withdrawals.json", ["sample-menu", "another-menu"])
        self.write("withdrawal-records/another-menu.json", {**receipt, "slug": "another-menu"})
        added, added_tree = self.commit("append withdrawal after renderer transition")
        policy.check(self.repo, added, baseline, added_tree)

    def test_renderer_repin_does_not_unlock_code_or_unapproved_paths(self):
        previous = self.addition()
        history = self.repo / "upstream"
        history.mkdir()
        (history / "archive.jsonl").write_text("reviewed historical evidence\n")
        (self.repo / "renderer.py").write_text("# next reviewed renderer\n")
        baseline, baseline_tree = self.commit("reviewed renderer with source archive")
        self.enterContext(patch.object(policy, "PREVIOUS_RENDERER", previous))
        self.enterContext(patch.object(policy, "RENDERER_COMMIT", baseline))
        self.enterContext(patch.object(policy, "RENDERER_TREE", baseline_tree))
        policy.check(self.repo, baseline, previous, baseline_tree)

        for path in ("renderer.py", "upstream/archive.jsonl"):
            self.git("checkout", "-q", "--detach", baseline)
            (self.repo / path).write_text("unauthorized change\n")
            changed, tree = self.commit("change protected file")
            with self.subTest(path=path), self.assertRaisesRegex(policy.PolicyError, "Pinned renderer"):
                policy.check(self.repo, changed, baseline, tree)
        self.git("checkout", "-q", "--detach", baseline)
        (self.repo / "published-menus/worker.js").write_text("unauthorized executable\n")
        changed, tree = self.commit("add non-data path")
        with self.assertRaisesRegex(policy.PolicyError, "outside the approved data paths"):
            policy.check(self.repo, changed, baseline, tree)

    def test_historical_correction_and_reserved_bubble_id(self):
        registry = self.repo / "upstream/data"
        registry.mkdir(parents=True)
        (registry / "bubble-restaurants.csv").write_text("platform_id\nfixture-1\nprotected-id\n")
        m = snapshot()
        m["restaurant"]["source_url"] = "https://biteinsight.com/restaurant/sample-menu"
        old = {**m, "warnings": ["Partial"], "historical_cohort": "pilot"}
        correction = copy.deepcopy(m)
        correction["sections"][0]["items"][0].update(display_price="$12.25", price_minor=1225)
        self.write("menu-updates/sample-menu.json", correction)
        catalog = policy.apply_catalog(self.repo, [old])
        self.assertEqual(catalog[0]["historical_cohort"], "pilot")
        self.assertEqual(catalog[0]["warnings"], ["Partial"])
        self.assertEqual(catalog[0]["sections"][0]["items"][0]["price_minor"], 1225)
        other = snapshot("different-restaurant")
        other["restaurant"]["id"] = "protected-id"
        with self.assertRaisesRegex(policy.PolicyError, "Reserved restaurant"):
            policy.apply_catalog(self.repo, [old, other])
