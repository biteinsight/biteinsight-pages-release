import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import release


class IssueGateTests(unittest.TestCase):
    def setUp(self):
        self.record = dict(source_sha="1"*40, source_tree="2"*40, previous_source_sha="3"*40,
                           expected_deployment="71962436-9bc1-4e71-bb13-e6f4408e0b23")
        self.user = {"type": "User", "id": release.OWNER_ID}
        self.event = {"action": "opened", "repository": {"id": 123, "full_name": release.REPO,
                      "owner": {"id": release.OWNER_ID}, "private": False, "default_branch": "main"},
                      "sender": dict(self.user), "issue": {"number": 51, "state": "open",
                      "user": dict(self.user), "title": release.TITLE, "body": json.dumps(self.record)}}
        self.env = {"GITHUB_EVENT_NAME":"issues", "GITHUB_RUN_ATTEMPT":"1",
                    "GITHUB_ACTOR_ID":str(release.OWNER_ID), "GITHUB_REPOSITORY":release.REPO,
                    "GITHUB_REPOSITORY_ID":"123", "PAGES_REPOSITORY_ID":"123",
                    "GITHUB_REF":"refs/heads/main", "GITHUB_REF_PROTECTED":"true",
                    "GITHUB_SHA":"a"*40, "PAGES_CONTROLLER_SHA":"a"*40}
        self.live = {"/branches/main":{"protected":True, "commit":{"sha":"a"*40}},
                     "/rules/branches/main?per_page=100":[{"type": t} for t in ("update","deletion","non_fast_forward")],
                     "/issues/51":copy.deepcopy(self.event["issue"])}
        self.read = self.enterContext(patch.object(release, "api", side_effect=self.live.__getitem__))

    def test_valid_immutable_data_record(self):
        self.assertEqual(release.authorize(self.event, self.env), self.record)

    def test_requester_rejected_before_any_remote_read(self):
        for key in ("sender", "issue_user", "actor"):
            event, env = copy.deepcopy(self.event), self.env.copy()
            if key == "actor": env["GITHUB_ACTOR_ID"] = "19"
            elif key == "sender": event["sender"]["id"] = 19
            else: event["issue"]["user"]["id"] = 19
            with self.subTest(key=key), self.assertRaisesRegex(SystemExit, "Unauthorized"):
                release.authorize(event, env)
        self.read.assert_not_called()

    def test_only_original_locked_controller_event(self):
        for key, value in (("GITHUB_RUN_ATTEMPT","2"), ("GITHUB_EVENT_NAME","issues_comment"),
                           ("GITHUB_REF","refs/tags/main"), ("GITHUB_REF_PROTECTED","false"),
                           ("PAGES_CONTROLLER_SHA","b"*40), ("PAGES_REPOSITORY_ID","321")):
            with self.subTest(key=key), self.assertRaises(SystemExit):
                release.authorize(self.event, {**self.env, key:value})
        for action in ("edited", "reopened"):
            with self.subTest(action=action), self.assertRaises(SystemExit):
                release.authorize({**self.event, "action":action}, self.env)
        self.read.assert_not_called()

    def test_changed_main_or_missing_update_lock(self):
        self.live["/branches/main"]["commit"]["sha"] = "b"*40
        with self.assertRaisesRegex(SystemExit, "Stale"):
            release.authorize(self.event, self.env)
        self.live["/branches/main"]["commit"]["sha"] = self.env["GITHUB_SHA"]
        self.live["/rules/branches/main?per_page=100"].pop(0)
        with self.assertRaisesRegex(SystemExit, "restrictions"):
            release.authorize(self.event, self.env)

    def test_tampered_or_closed_issue(self):
        for changes in ({"state":"closed"}, {"body":self.event["issue"]["body"] + " "}, {"title":"Edited"}):
            self.live["/issues/51"] = {**self.event["issue"], **changes}
            with self.subTest(changes=list(changes)), self.assertRaisesRegex(SystemExit, "closed or changed"):
                release.authorize(self.event, self.env)

    def test_request_cannot_select_operation_or_override_stage(self):
        for field in ("operation", "ad_stage", "project", "workflow", "command"):
            with self.subTest(field=field), self.assertRaisesRegex(SystemExit, "fields"):
                release.parse_record(json.dumps({**self.record, field:"unauthorized"}))

    def test_malformed_or_duplicate_fields_and_noncanonical_ids(self):
        bodies = [json.dumps(self.record)[:-1] + ', "source_tree": "' + "1"*40 + '"}',
                  "[]", "", json.dumps({**self.record, "source_sha":"a"*40+"\nextra=value"})]
        for predecessor in ("bootstrap", "commit:"+"b"*40, "71962436", None):
            bodies.append(json.dumps({**self.record, "expected_deployment":predecessor}))
        for body in bodies:
            with self.subTest(body_type=type(body)), self.assertRaises(SystemExit):
                release.parse_record(body)


class ObjectFetchTests(unittest.TestCase):
    def test_detached_candidate_history_without_source_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            work.mkdir()
            def git(*args):
                return subprocess.check_output(["git", "-C", str(work), *args],
                                               text=True, stderr=subprocess.DEVNULL).strip()
            git("init")
            git("config","user.name","fixture")
            git("config","user.email","fixture@example.invalid")
            def commit(value):
                (work / "sample").write_text(value)
                git("add", "sample")
                git("commit", "-qm", "fixture")
                return git("rev-parse","HEAD")
            legacy, baseline, previous, candidate = (commit(str(i)) for i in range(4))
            dest = Path(tmp) / "empty-checkout"
            with patch.object(release, "PRIVATE_REMOTE", work.as_uri()), patch.object(release, "RENDERER_COMMIT",baseline):
                release.stage_source({"source_sha":candidate,"previous_source_sha":previous}, dest, "fixture")
            self.assertEqual([f.name for f in dest.iterdir()], [".git"])
            self.assertEqual(subprocess.check_output(["git", "-C", dest, "rev-parse", "HEAD"],
                                                     text=True).strip(), candidate)
            history = subprocess.check_output(["git","-C",dest,"rev-list","HEAD"],text=True).splitlines()
            self.assertEqual(history, [candidate, previous, baseline])
            self.assertNotIn(legacy, history)
            self.assertNotIn("extraheader", (dest / ".git" / "config").read_text())
            upgrade = Path(tmp) / "renderer-upgrade"
            with patch.object(release, "PRIVATE_REMOTE", work.as_uri()), patch.object(release, "RENDERER_COMMIT", candidate):
                release.stage_source({"source_sha":candidate, "previous_source_sha":previous}, upgrade, "fixture")
            history = subprocess.check_output(["git","-C",upgrade,"rev-list","HEAD"],text=True).splitlines()
            self.assertEqual(history, [candidate, previous])
