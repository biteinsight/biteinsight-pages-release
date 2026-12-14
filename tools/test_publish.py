from email.message import Message
import hashlib
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from xml.etree import ElementTree
from unittest.mock import Mock, call, patch

import publish


class PagesBoundaryTests(unittest.TestCase):
    expected_id = "71962436-9bc1-4e71-bb13-e6f4408e0b23"
    other_id = "71962436-9bc1-4e71-bb13-e6f4408e0b24"
    source_sha = "a" * 40
    digest = "e" * 64
    receipt = publish.RECEIPT_PREFIX + digest
    old_receipt = publish.RECEIPT_PREFIX + "f" * 64

    def test_public_verification_identifies_itself_and_preserves_opt_out_headers(self):
        flags = {"Sec-GPC": "1", "X-BiteInsight-Ads-Off": "1", "Cookie": "__gpi_opt_out=1"}
        with patch.object(publish, "build_opener") as opener:
            response = opener.return_value.open.return_value
            response.status = 404
            response.read.return_value = b"missing"
            _, body = publish.read(publish.ORIGIN + "/restaurant/withdrawn/", headers=flags, status=404)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(dict(request.header_items()), {
                "User-agent": "BiteInsight-Release-Check/1.0 (+https://menus.biteinsight.com/)",
                "Accept-encoding": "identity", "Sec-gpc": "1", "X-biteinsight-ads-off": "1",
                "Cookie": "__gpi_opt_out=1",
            })
            self.assertEqual(body, b"missing")
            response.status = 403
            with self.assertRaisesRegex(publish.Stop, "HTTP 403"):
                publish.read(publish.ORIGIN + "/sitemap.xml")
            response.read.assert_called_once()
            opener.assert_called_with(publish.NoRedirect)

    def test_pages_api_keeps_its_existing_request_headers(self):
        with patch.object(publish, "build_opener") as opener:
            opener.return_value.open.return_value.status = 403
            with self.assertRaisesRegex(publish.Stop, "HTTP 403"):
                publish.Pages("a" * 32, "fixture").get()
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(dict(request.header_items()), {
                "Authorization": "Bearer fixture", "Accept-encoding": "identity",
            })

    def arguments(self, expected):
        return SimpleNamespace(source_sha=self.source_sha, previous_source_sha=self.source_sha,
                               expected_deployment=expected, verify_only=False,
                               directory=Path("unused"), wrangler=Path(__file__), ad_stage="ad-free")

    def history_entry(self, number):
        return {"id": f"00000000-0000-0000-0000-{number:012x}", "environment": "production",
                "latest_stage": {"status": "success"}}

    def test_history_keeps_the_hundred_record_window(self):
        records = [self.history_entry(i) for i in range(100)]
        pages = Mock()
        pages.get.side_effect = [records[i:i + 10] for i in range(0, 100, 10)]
        self.assertEqual(list(publish.recent_production_deployments(pages)), records)
        self.assertEqual(pages.get.call_args_list, [
            call(f"/deployments?env=production&per_page=10&page={n}") for n in range(1, 11)])

    def test_second_history_page_blocks_pending_or_duplicate_publication(self):
        for target in ("pending", "duplicate"):
            with self.subTest(target=target):
                pages, _, upload = self.production_fixture(self.expected_id, self.old_receipt)
                last = self.history_entry(10)
                if target == "pending":
                    last["latest_stage"]["status"] = "queued"
                    error = "pending"
                else:
                    last["deployment_trigger"] = {"metadata": {
                        "commit_hash": self.source_sha, "commit_message": self.receipt}}
                    error = "already has a deployment record"
                pages.get.side_effect = [[self.history_entry(i) for i in range(10)], [last]]
                with self.assertRaisesRegex(publish.Stop, error):
                    publish.publish(self.arguments(self.expected_id))
                upload.assert_not_called()

    def test_history_stops_on_short_page_and_rejects_unusable_pages(self):
        batch = [self.history_entry(i) for i in range(10)]
        pages = Mock()
        pages.get.side_effect = [batch, [self.history_entry(10)]]
        self.assertEqual(len(list(publish.recent_production_deployments(pages))), 11)
        for bad in (batch[:1], {}, [None], [{"id": "invalid"}], batch + batch[:1]):
            with self.subTest(bad=bad):
                pages.get.side_effect = [batch, bad]
                with self.assertRaises(publish.Stop):
                    list(publish.recent_production_deployments(pages))

    def test_failed_reads_identify_only_the_operation(self):
        pages = publish.Pages("a" * 32, "fixture")
        with patch.object(publish, "build_opener") as opener:
            response = opener.return_value.open.return_value
            response.status = 400
            for url, operation in (
                    (pages.url, "Pages project"),
                    (pages.url + "/deployments?env=production&per_page=10&page=1", "Pages deployment history"),
                    (publish.ORIGIN + "/sitemap.xml", "Public sitemap"),
                    (publish.ORIGIN + "/restaurant/fixture/", "Public website")):
                with self.subTest(operation=operation), self.assertRaises(publish.Stop) as stopped:
                    publish.read(url)
                self.assertEqual(str(stopped.exception), f"{operation} returned HTTP 400 (expected 200)")
            response.read.assert_not_called()

    def test_noncanonical_predecessors_stop_before_provider_access(self):
        with patch.object(publish, "Pages") as provider:
            for expected in ("bootstrap", "commit:" + self.source_sha, self.expected_id[:8],
                             self.expected_id.upper(), "https://71962436.biteinsight-menus.pages.dev"):
                with self.subTest(expected=expected), self.assertRaisesRegex(publish.Stop, "full canonical"):
                    publish.publish(self.arguments(expected))
            provider.assert_not_called()

    def production_fixture(self, active_id, message):
        pages = self.enterContext(patch.object(publish, "Pages")).return_value
        deployment = {"id": active_id, "deployment_trigger": {"metadata": {
            "commit_hash": self.source_sha, "commit_message": message}}}
        pages.active.return_value = ("main", deployment)
        self.enterContext(patch.object(publish, "freeze", return_value=({}, self.digest, [])))
        self.enterContext(patch.object(publish, "publication_routes", return_value=(publish.MenuProbe("menu", "/restaurant/test/", "/restaurant/test/", 200), [])))
        verify = self.enterContext(patch.object(publish, "verify_deployment"))
        upload = self.enterContext(patch.object(publish.subprocess, "run"))
        return pages, verify, upload

    def test_other_deployment_from_same_source_is_rejected(self):
        for message in (self.old_receipt, self.receipt):
            with self.subTest(message=message):
                pages, verify, upload = self.production_fixture(self.other_id, message)
                with self.assertRaisesRegex(publish.Stop, "predecessor differs"):
                    publish.publish(self.arguments(self.expected_id))
                pages.get.assert_not_called()
                verify.assert_not_called()
                upload.assert_not_called()

    def test_exact_active_target_verifies_without_upload(self):
        _, verify, upload = self.production_fixture(self.expected_id, self.receipt)
        publish.publish(self.arguments(self.expected_id))
        verify.assert_called_once()
        upload.assert_not_called()

    def test_predecessor_changes_immediately_before_upload(self):
        pages, _, upload = self.production_fixture(self.expected_id, self.old_receipt)
        branch, old = pages.active.return_value
        pages.active.side_effect = [(branch, old), (branch, {**old, "id": self.other_id})]
        pages.get.return_value = []
        with self.assertRaisesRegex(publish.Stop, "changed during preflight"):
            publish.publish(self.arguments(self.expected_id))
        upload.assert_not_called()

    def test_exact_predecessor_allows_one_upload(self):
        pages, verify, upload = self.production_fixture(self.expected_id, self.old_receipt)
        args = self.arguments(self.expected_id)
        args.previous_source_sha = "b" * 40
        branch, old = pages.active.return_value
        old["deployment_trigger"]["metadata"]["commit_hash"] = args.previous_source_sha
        new = {"id": self.other_id, "deployment_trigger": {"metadata": {
            "commit_hash": self.source_sha, "commit_message": self.receipt}}}
        pages.get.return_value = []
        pages.active.side_effect = [(branch, old), (branch, old), (branch, new), (branch, new)]
        upload.return_value.returncode = 0
        publish.publish(args)
        upload.assert_called_once()
        verify.assert_called_once()

    def target_fixture(self):
        target = {"id": self.other_id, "deployment_trigger": {"metadata": {
            "commit_hash": self.source_sha, "commit_message": self.receipt}}}
        pages = Mock()
        pages.active.return_value = ("main", target)
        verify = lambda: publish.verify_deployment(
            pages, "main", target, self.source_sha, self.receipt, Path("unused"), {},
            None, "live", [], False)
        return pages, target, verify

    def test_immutable_receipt_verified_first_and_public_reads_converge(self):
        pages, _, verify = self.target_fixture()
        events = []
        def content(*args, **kwargs):
            events.append(kwargs)
        def public(*args):
            events.append("ordinary")
            if events.count("ordinary") == 1:
                raise publish.ContentNotReady("stale ordinary response")
        with patch.object(publish, "verify_content", side_effect=content), patch.object(
                publish, "verify_public", side_effect=public), patch.object(publish.time, "sleep") as wait:
            verify()
        self.assertEqual(events[0], {"origin": f"https://{self.other_id[:8]}.{publish.PROJECT}.pages.dev"})
        self.assertIn(self.other_id, events[1]["cache_key"])
        self.assertEqual(events[2], "ordinary")
        self.assertNotEqual(events[1]["cache_key"], events[3]["cache_key"])
        self.assertEqual(events[4], "ordinary")
        wait.assert_called_once()
        self.assertGreaterEqual(pages.active.call_count, 6)

    def test_immutable_content_must_match_before_public_polling(self):
        _, _, verify = self.target_fixture()
        with patch.object(publish, "verify_content", side_effect=publish.ContentNotReady("wrong immutable bytes")) as content, patch.object(
                publish, "verify_public") as public, patch.object(publish.time, "sleep") as wait:
            with self.assertRaisesRegex(publish.Stop, "wrong immutable"):
                verify()
        content.assert_called_once()
        public.assert_not_called()
        wait.assert_not_called()

    def test_public_nonconvergence_is_bounded_and_never_accepted(self):
        _, _, verify = self.target_fixture()
        with patch.object(publish, "PROPAGATION_ATTEMPTS", 3), patch.object(
                publish, "verify_content"), patch.object(publish, "verify_public", side_effect=
                publish.ContentNotReady("stale bytes")) as public, patch.object(publish.time, "sleep") as wait:
            with self.assertRaisesRegex(publish.Stop, "did not converge"):
                verify()
        self.assertEqual(public.call_count, 3)
        self.assertEqual(wait.call_count, 2)

    def test_privacy_failure_is_not_a_propagation_retry(self):
        _, _, verify = self.target_fixture()
        with patch.object(publish, "verify_content"), patch.object(publish, "verify_public", side_effect=
                publish.Stop("privacy mismatch")) as public, patch.object(publish.time, "sleep") as wait:
            with self.assertRaisesRegex(publish.Stop, "privacy mismatch"):
                verify()
        public.assert_called_once()
        wait.assert_not_called()

    def test_changed_uuid_or_receipt_stops_during_propagation(self):
        for changed in ("uuid", "receipt", "branch"):
            with self.subTest(changed=changed):
                pages, target, verify = self.target_fixture()
                different = {**target, "id": self.expected_id} if changed == "uuid" else target
                if changed == "receipt":
                    different = {**target, "deployment_trigger": {"metadata": {
                        "commit_hash": self.source_sha, "commit_message": self.old_receipt}}}
                pages.active.side_effect = [("main", target)] * 3 + [
                    ("other" if changed == "branch" else "main", different)]
                with patch.object(publish, "verify_content"), patch.object(publish, "verify_public", side_effect=
                        publish.ContentNotReady("stale bytes")) as public, patch.object(publish.time, "sleep") as wait:
                    with self.assertRaisesRegex(publish.Stop, "Production changed"):
                        verify()
                public.assert_called_once()
                wait.assert_not_called()

    def test_previous_source_checked_even_when_target_is_already_active(self):
        _, verify, upload = self.production_fixture(self.expected_id, self.receipt)
        args = self.arguments(self.expected_id)
        args.previous_source_sha = "b" * 40
        with self.assertRaisesRegex(publish.Stop, "previous private source"):
            publish.publish(args)
        verify.assert_not_called()
        upload.assert_not_called()

    def test_bootstrap_can_only_bind_one_legacy_deployment_to_the_accepted_source(self):
        legacy = {"id": self.expected_id}
        with patch.dict("os.environ", INITIAL_ACTIVE_ID=self.expected_id):
            publish.check_previous_source(legacy, publish.INITIAL_SOURCE)
            for wrong_deployment, wrong_source in (
                    ({"id": self.other_id}, publish.INITIAL_SOURCE),
                    (legacy, "b" * 40)):
                with self.assertRaisesRegex(publish.Stop, "baseline"):
                    publish.check_previous_source(wrong_deployment, wrong_source)
            legacy["deployment_trigger"] = {"metadata": {"commit_hash": self.source_sha}}
            for msg in (self.receipt, publish.RECEIPT_PREFIX.rstrip(), publish.RECEIPT_PREFIX + "incomplete"):
                legacy["deployment_trigger"]["metadata"]["commit_message"] = msg
                with self.assertRaisesRegex(publish.Stop, "previous private source"):
                    publish.check_previous_source(legacy, publish.INITIAL_SOURCE)

    def test_verify_only_checks_provider_and_public_host_without_upload(self):
        pages, _, upload = self.production_fixture(self.expected_id, self.old_receipt)
        pages.get.return_value = []
        args = self.arguments(self.expected_id)
        args.verify_only = True
        with patch.object(publish, "read") as read:
            publish.publish(args)
            read.assert_called_once_with(publish.ORIGIN + "/restaurant/test/", status=200)
        self.assertEqual(pages.active.call_count, 2)
        upload.assert_not_called()

    def test_rerun_never_retries_a_write(self):
        pages, _, upload = self.production_fixture(self.expected_id, self.old_receipt)
        with patch.dict("os.environ", GITHUB_RUN_ATTEMPT="2"), self.assertRaisesRegex(
                publish.Stop, "reconciliation only"):
            publish.publish(self.arguments(self.expected_id))
        pages.get.assert_not_called()
        upload.assert_not_called()

    def test_no_active_project_or_wider_domain(self):
        pages=publish.Pages("1"*32, "fixture")
        with patch.object(pages, "get", return_value={"name":publish.PROJECT, "subdomain":publish.PROJECT+".pages.dev",
                                                    "domains":[publish.HOST,"other.invalid"]}):
            with self.assertRaises(publish.Stop): pages.active()

    def test_edge_privacy_guard(self):
        def reply(url, headers, status):
            h=Message()
            h["Cache-Control"]="private, no-store"
            h["Content-Security-Policy"]="object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            if headers: h["Content-Security-Policy"]="script-src 'none'; frame-src 'none'; connect-src 'none'"
            return h,b""
        with patch.object(publish,"read",side_effect=reply):
            publish.policy_check("https://example.invalid/", "live")
            with self.assertRaises(publish.Stop): publish.policy_check("https://example.invalid/", "scoped")

    def sitemap(self, *routes):
        root = ElementTree.Element("urlset", xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")
        for route in ("/", *routes):
            url = ElementTree.SubElement(root, "url")
            ElementTree.SubElement(url, "loc").text = publish.ORIGIN + route
        return ElementTree.tostring(root)

    def test_prior_sitemap_uses_only_canonical_menu_routes(self):
        unicode_route = "/restaurant/caf%C3%A9/"
        with patch.object(publish, "read", return_value=({}, self.sitemap(unicode_route))):
            self.assertEqual(publish.live_menu_routes(), {unicode_route})
        for bad in (".example.org/restaurant/other/", "/restaurant/%2Faccount/",
                    "/restaurant/test/?goto=elsewhere", "/restaurant/%74est/",
                    "/restaurant/thai-and-i-bunnell-fl/", "/restaurant/ok/../cart/"):
            with self.subTest(route=bad), patch.object(
                    publish, "read", return_value=({}, self.sitemap(bad))) as request:
                with self.assertRaises(publish.Stop):
                    publish.live_menu_routes()
                request.assert_called_once_with(publish.ORIGIN + "/sitemap.xml")

    def test_new_menu_and_last_withdrawal_need_no_shared_menu(self):
        old = "/restaurant/old/"
        new = "restaurant/new/index.html"
        with patch.object(publish, "read", return_value=({}, self.sitemap(old))):
            self.assertEqual(publish.publication_routes({new: "hash"}, [new]),
                             (publish.MenuProbe(new, "/restaurant/new/", old, 200), [old]))
            self.assertEqual(publish.publication_routes({}, []), (None, [old]))
        with patch.object(publish, "read", return_value=({}, self.sitemap())):
            self.assertEqual(publish.publication_routes({new: "hash"}, [new]),
                             (publish.MenuProbe(new, "/restaurant/new/", "/restaurant/new/", 404), []))

    def test_withdrawn_public_menu_must_return_the_exact_error_page(self):
        files = {key: hashlib.sha256(key.encode()).hexdigest() for key in
                 ("index.html", "ads.txt", "sitemap.xml", "404.html")}
        site = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for key in files:
            (site / key).write_bytes(key.encode())
        removed = ["/restaurant/gone-a/", "/restaurant/gone-b/"]
        bad_response = False
        def reply(url, status):
            route = url.removeprefix(publish.ORIGIN)
            if route in removed or route == "/biteinsight-release-check-missing":
                self.assertEqual(status, 404)
                return {}, b"stale body" if bad_response and route in removed else b"404.html"
            self.assertEqual(status, 200)
            return {}, (route.lstrip("/") or "index.html").encode()
        with patch.object(publish, "read", side_effect=reply) as requests, patch.object(publish, "policy_check") as ads:
            publish.verify_public(site, files, None, "live", removed, False)
            ads.assert_not_called()
            for route in removed:
                self.assertIn(call(publish.ORIGIN + route, status=404), requests.call_args_list)
            bad_response = True
            with self.assertRaisesRegex(publish.Stop, "differs"):
                publish.verify_public(site, files, None, "live", removed, False)

    def test_cache_bypass_preserves_exact_status_hash_and_no_credentials(self):
        keys = ("index.html", "sitemap.xml", "ads.txt", "404.html")
        files = {key: hashlib.sha256(key.encode()).hexdigest() for key in keys}
        site = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for key in keys:
            (site / key).write_bytes(key.encode())
        routes = {"/": "index.html", "/sitemap.xml": "sitemap.xml", "/ads.txt": "ads.txt",
                  "/biteinsight-release-check-missing": "404.html", "/restaurant/gone/": "404.html"}
        def reply(url, *, headers, status):
            route, query = url.removeprefix(publish.ORIGIN).split("?", 1)
            self.assertEqual(query, "biteinsight-release-check=fixture")
            self.assertEqual(headers, {"Cache-Control": "no-cache", "Pragma": "no-cache"})
            self.assertEqual(status, 404 if routes[route] == "404.html" else 200)
            return {}, routes[route].encode()
        with patch.object(publish, "read", side_effect=reply) as read:
            publish.verify_content(site, files, None, ["/restaurant/gone/"], cache_key="fixture")
        self.assertEqual(read.call_count, 5)

    def test_mismatch_reports_evidence_without_logging_response_data(self):
        expected = b"12345"
        inserted = b"confidential-value /cdn-cgi/challenge-platform/"
        body = expected[:3] + inserted + expected[3:]
        msg = publish.describe_mismatch("index.html", expected, body, {})
        for value in ("index.html differs", "first differing byte 3", "single insertion True",
                      "markers challenge-platform", hashlib.sha256(body).hexdigest()):
            self.assertIn(value, msg)
        self.assertNotIn("confidential", msg)
        msg = publish.describe_mismatch("restaurant/private-slug/index.html", expected, b"other body",
                                        {"Content-Encoding": "private-header"})
        for value in ("restaurant menu differs", "single insertion False", "encoding other", "markers none"):
            self.assertIn(value, msg)
        for value in ("private", "other body"):
            self.assertNotIn(value, msg)

    def test_missing_new_ad_route_must_pass_edge_checks_before_upload(self):
        _, _, upload = self.production_fixture(self.expected_id, self.old_receipt)
        args = self.arguments(self.expected_id)
        args.ad_stage = "live"
        new = "restaurant/new/index.html"
        with patch.object(publish, "freeze", return_value=({new: "hash"}, self.digest, [new])), patch.object(
                publish, "publication_routes", return_value=(publish.MenuProbe(new, "/restaurant/new/", "/restaurant/new/", 404), [])), patch.object(
                publish, "policy_check", side_effect=publish.Stop("missing privacy rule")) as policy:
            with self.assertRaisesRegex(publish.Stop, "missing privacy"):
                publish.publish(args)
            policy.assert_called_once_with(publish.ORIGIN + "/restaurant/new/", "live", status=404)
            upload.assert_not_called()

    def test_zero_eligible_menus_are_valid_public_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "public"
            source.mkdir()
            for name in ("index.html", "404.html", "_headers", "sitemap.xml", "robots.txt", "ads.txt"):
                (source / name).write_text("public")
            _, _, eligible = publish.freeze(source, root / "upload", "live")
            self.assertEqual(eligible, [])

    def test_worker_asset_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/"public"
            source.mkdir()
            (source/"_worker.js").write_text("")
            with self.assertRaises(publish.Stop): publish.freeze(source, root/"upload", "ad-free")

