"""One guarded Pages Direct Upload. HTTP verification never executes page scripts."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

PROJECT = "biteinsight-menus"
HOST = "menus.biteinsight.com"
ORIGIN = "https://" + HOST
MAX_FILE = 25 * 1024 * 1024
AD_BLOCK = {"script-src 'none'", "frame-src 'none'", "connect-src 'none'"}
SHA = r"[0-9a-f]{40}"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
INITIAL_SOURCE = "15bd2dd03976e1c643694120a3f90ce2c7769635"
RECEIPT_PREFIX = "BiteInsight static "
PROPAGATION_ATTEMPTS = 10
PROPAGATION_INTERVAL_SECONDS = 6
PROPAGATION_TIMEOUT_SECONDS = 60


class Stop(Exception):
    pass


class ContentNotReady(Stop):
    """A document read or exact byte comparison has not yet succeeded."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read(url, *, headers=None, status=200, limit=MAX_FILE):
    """Never forward credentials, follow redirects, or print provider error bodies."""
    req = Request(url, headers={"Accept-Encoding": "identity", **(headers or {})})
    public_request = (url.startswith(ORIGIN + "/") or bool(re.match(
        r"^https://[0-9a-f]{8}\." + re.escape(PROJECT) + r"\.pages\.dev/", url)))
    if public_request:
        req.add_header("User-Agent", "BiteInsight-Release-Check/1.0 (+https://menus.biteinsight.com/)")
    try:
        try:
            response = build_opener(NoRedirect).open(req, timeout=20)
        except HTTPError as exc:
            response = exc
        with response:
            if response.status != status:
                # Only fixed operation names are safe in this public workflow log.
                if public_request and url.split("?", 1)[0].endswith("/sitemap.xml"):
                    operation = "Public sitemap"
                elif public_request:
                    operation = "Public website"
                elif "/deployments?" in url:
                    operation = "Pages deployment history"
                else:
                    operation = "Pages project"
                raise Stop(f"{operation} returned HTTP {response.status} (expected {status})")
            body = response.read(limit + 1)
            if len(body) > limit:
                raise Stop("Read exceeded the expected size bound")
            return response.headers, body
    except (OSError, URLError) as exc:
        raise Stop("Read failed; no provider response body logged") from exc


class Pages:
    def __init__(self, account, token):
        if not re.fullmatch(r"[0-9a-f]{32}", account) or not token:
            raise Stop("Configure the Pages account ID and dedicated environment token")
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{account}/pages/projects/{PROJECT}"
        self.headers = {"Authorization": "Bearer " + token}

    def get(self, suffix=""):
        _, body = read(self.url + suffix, headers=self.headers)
        result = json.loads(body)
        if result.get("success") is not True:
            raise Stop("Cloudflare did not confirm the read")
        return result["result"]

    def active(self):
        project = self.get()
        domains = set(project.get("domains") or [])
        if (project.get("name") != PROJECT or project.get("source")
                or project.get("subdomain") != PROJECT + ".pages.dev"
                or HOST not in domains or domains - {HOST, PROJECT + ".pages.dev"}):
            raise Stop("Project identity, Direct Upload source or bound domain differs")
        branch = project.get("production_branch")
        if not branch or branch.startswith("-") or any(ord(c) < 32 for c in branch):
            raise Stop("Production branch is missing or invalid")
        current = project.get("canonical_deployment") or {}
        if (not re.fullmatch(UUID, current.get("id", "")) or
                current.get("environment") != "production" or current.get("uses_functions") or
                current.get("latest_stage", {}).get("status") != "success"):
            raise Stop("Could not identify an active successful production deployment")
        return branch, current


def recent_production_deployments(pages):
    """Check the same 100-record window in small Pages API requests."""
    page_size = 10
    seen = set()
    for page in range(1, 100 // page_size + 1):
        batch = pages.get(f"/deployments?env=production&per_page={page_size}&page={page}")
        if not isinstance(batch, list) or len(batch) > page_size:
            raise Stop("Unrecognized deployment history page")
        for deployment in batch:
            deployment_id = deployment.get("id") if isinstance(deployment, dict) else None
            if not isinstance(deployment_id, str) or not re.fullmatch(UUID, deployment_id):
                raise Stop("Deployment history contains an invalid ID")
            if deployment_id in seen:
                raise Stop("Deployment history changed or repeated during pagination")
            seen.add(deployment_id)
            yield deployment
        if len(batch) < page_size:
            return


def metadata(deployment):
    trigger = deployment.get("deployment_trigger")
    if trigger is None:
        return {}
    if not isinstance(trigger, dict):
        raise Stop("Unrecognized Pages deployment metadata")
    info = trigger.get("metadata")
    if info is None:
        return {}
    if not isinstance(info, dict):
        raise Stop("Unrecognized Pages deployment metadata")
    return info


def check_previous_source(deployment, expected_source):
    info = metadata(deployment)
    message = info.get("commit_message") or ""
    if not isinstance(message, str):
        raise Stop("Unrecognized Pages deployment metadata")
    if message.startswith(RECEIPT_PREFIX.rstrip()):
        if (not re.fullmatch(RECEIPT_PREFIX + r"[0-9a-f]{64}", message)
                or info.get("commit_hash") != expected_source):
            raise Stop("Active deployment does not match the previous private source")
        return
    # A dashboard upload predates controller receipts. The owner attests this
    # one UUID at commissioning; later outside uploads must stop for reconciliation.
    if (deployment["id"] != os.environ.get("INITIAL_ACTIVE_ID")
            or expected_source != INITIAL_SOURCE):
        raise Stop("Active deployment lacks a matching commissioned source baseline")


def freeze(source, site, stage):
    """Copy only ordinary public site files; run Wrangler outside every checkout."""
    if source.is_symlink() or not source.is_dir():
        raise Stop("Public output must be an ordinary directory")
    files, menus, identity = {}, [], hashlib.sha256()
    for path in sorted(source.rglob("*")):
        key = path.relative_to(source).as_posix()
        if path.is_symlink():
            raise Stop("Public output contains a symlink")
        if path.is_dir():
            continue
        if (not path.is_file() or len(files) >= 20000 or path.stat().st_size > MAX_FILE
                or any(p.startswith(".") for p in path.relative_to(source).parts)):
            raise Stop("Public output exceeds static Free limits or contains a non-public file")
        # Match the public standby/source archive layout; no Functions, Worker entrypoint,
        # wrangler configuration or other deployment instructions can enter this upload.
        allowed = (key in {"_headers", "index.html", "404.html", "ads.txt", "robots.txt", "sitemap.xml", "credits/index.html"}
                   or re.fullmatch(r"assets/[\w.-]+\.(?:svg|webp|js|css|png|jpg|jpeg|ico|woff2)", key)
                   or re.fullmatch(r"restaurant/[\w-]+/index\.html", key))
        if not allowed:
            raise Stop("Unexpected path in public build")
        data = path.read_bytes()
        target = site / key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        filehash = hashlib.sha256(data).hexdigest()
        identity.update(key.encode() + b"\0" + bytes.fromhex(filehash))
        files[key] = filehash
        if key.endswith(".html"):
            ad_page = b'src="/assets/menu-ads.js"' in data
            google_tags = data.count(b'src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client=ca-pub-9299472388754222"')
            if google_tags != int(ad_page) or ad_page != (b'data-ad-slot="9034039336"' in data):
                raise Stop("Manual unit and menu loader disagree")
            if ad_page and (stage == "ad-free" or not key.startswith("restaurant/")):
                raise Stop("Advertising output conflicts with the authorized stage")
            if ad_page:
                menus.append(key)
    if not {"_headers", "ads.txt", "404.html", "index.html", "robots.txt", "sitemap.xml"} <= files.keys():
        raise Stop("Public bundle incomplete")
    return files, identity.hexdigest(), menus


def policy_check(url, stage, *, status=200, after_upload=False):
    # Raw document requests only. No script, image, beacon or Google URL is fetched.
    for flags in ({}, {"Sec-GPC": "1"}, {"X-BiteInsight-Ads-Off": "1"},
                  {"Cookie": "__gpi_opt_out=1"}, {}):
        h, _ = read(url, headers=flags, status=status)
        policies = [set(d.strip().lower() for d in policy.split(";") if d.strip())
                    for field in h.get_all("Content-Security-Policy", [])
                    for policy in field.split(",")]
        if after_upload and not {"object-src 'none'", "base-uri 'none'", "frame-ancestors 'none'", "form-action 'none'"} in policies:
            raise Stop("Published restaurant CSP differs from the accepted template policy")
        if after_upload and not flags and stage == "live" and any(
                d == "script-src 'none'" for policy in policies for d in policy):
            raise Stop("An extra CSP blocks the production ad client")
        # Require the specific additive rule, not an earlier build's unrelated CSP.
        if (AD_BLOCK in policies) != (bool(flags) or stage == "scoped"):
            raise Stop("Scoped rollout/opt-out response policy does not match the selected stage")
        cache = {part.strip().lower() for part in h.get("Cache-Control", "").split(",")}
        if not {"private", "no-store"} <= cache:
            raise Stop("Menu response lacks private, no-store caching")


def live_menu_routes():
    _, sitemap = read(ORIGIN + "/sitemap.xml")
    namespace = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    root = ElementTree.fromstring(sitemap)
    if root.tag != namespace + "urlset" or len(root) > 20000:
        raise Stop("Unrecognized production sitemap")
    routes = set()
    for entry in root:
        locations = entry.findall(namespace + "loc")
        if entry.tag != namespace + "url" or len(locations) != 1:
            raise Stop("Malformed production sitemap entry")
        url = locations[0].text or ""
        route = url.removeprefix(ORIGIN)
        if route != "/":
            slug = unquote(route.removeprefix("/restaurant/").removesuffix("/"), errors="strict")
            if (not re.fullmatch(r"[^\W_]+(?:-[^\W_]+)*", slug) or slug == "thai-and-i-bunnell-fl"
                    or url != ORIGIN + "/restaurant/" + quote(slug, safe="-") + "/"):
                raise Stop("Unrecognized restaurant URL in the production sitemap")
        if url != ORIGIN + route or route in routes:
            raise Stop("Unexpected or repeated production sitemap URL")
        routes.add(route)
    if "/" not in routes:
        raise Stop("Production sitemap does not include the menu directory")
    return routes - {"/"}


@dataclass(frozen=True)
class MenuProbe:
    file: str
    path: str
    preflight_path: str
    preflight_status: int


def publication_routes(files, eligible):
    previous = live_menu_routes()
    candidates = {key: "/" + quote(key.removesuffix("index.html"), safe="/")
                  for key in files if key.startswith("restaurant/") and key.endswith("/index.html")}
    removed = sorted(previous.difference(candidates.values()))
    # Use an incumbent HTML document before publication even when every
    # candidate eligible menu is new. In an empty catalog, the standing edge
    # rule can still be checked on the prospective restaurant path's 404.
    choices = sorted(eligible or candidates)
    if not choices:
        return None, removed
    key = next((key for key in choices if candidates[key] in previous), choices[0])
    route = candidates[key]
    preflight_path = route if route in previous else min(previous, default=route)
    return MenuProbe(key, route, preflight_path, 200 if previous else 404), removed


def describe_mismatch(key, expected, received, headers):
    # Log fixed labels, counts and hashes only. Neither documents nor provider
    # header values belong in a public Actions log.
    label = key if key in {"index.html", "sitemap.xml", "ads.txt", "404.html"} else "restaurant menu"
    offset = next((i for i, (a, b) in enumerate(zip(expected, received)) if a != b),
                  min(len(expected), len(received)))
    extra = len(received) - len(expected)
    insertion = extra > 0 and received.endswith(expected[offset:])
    changed = received[offset:offset + extra] if insertion else received[offset:]
    markers = [label for pattern, label in (
        (b"/cdn-cgi/challenge-platform/", "challenge-platform"),
        (b"static.cloudflareinsights.com/beacon", "analytics-beacon"),
        (b"/cloudflare-static/email-decode", "email-decode"),
        (b"rocket-loader.min.js", "rocket-loader"),
        (b"/cdn-cgi/zaraz/", "zaraz"),
    ) if pattern in changed]
    encoding = headers.get("Content-Encoding", "identity").lower()
    if encoding not in {"identity", "br", "gzip", "deflate", "zstd"}:
        encoding = "other"
    return (f"{label} differs from the reviewed build: first differing byte {offset}, "
            f"expected {len(expected)} bytes sha256 {hashlib.sha256(expected).hexdigest()}, "
            f"received {len(received)} bytes sha256 {hashlib.sha256(received).hexdigest()}, "
            f"single insertion {insertion}, encoding {encoding}, markers {','.join(markers) or 'none'}")


def verify_content(site, files, probe, removed, *, origin=ORIGIN, cache_key=None):
    """Compare the exact reviewed documents; never execute page scripts."""
    checks = [("index.html", "/", 200), ("sitemap.xml", "/sitemap.xml", 200),
              ("ads.txt", "/ads.txt", 200), ("404.html", "/biteinsight-release-check-missing", 404)]
    if probe:
        checks.append((probe.file, probe.path, 200))
    checks.extend(("404.html", route, 404) for route in removed)
    for key, route, status in checks:
        url = origin + route
        try:
            if cache_key is None:
                headers, body = read(url, status=status)
            else:
                headers, body = read(url + "?biteinsight-release-check=" + quote(cache_key, safe=""),
                                     headers={"Cache-Control": "no-cache", "Pragma": "no-cache"}, status=status)
        except Stop as error:
            raise ContentNotReady(str(error)) from error
        if hashlib.sha256(body).hexdigest() != files[key]:
            raise ContentNotReady(describe_mismatch(key, (site / key).read_bytes(), body, headers))


def verify_public(site, files, probe, stage, removed, has_ads):
    verify_content(site, files, probe, removed)
    if has_ads:
        policy_check(ORIGIN + probe.path, stage, after_upload=True)


def verify_deployment(pages, branch, target, source_sha, message, site, files,
                      probe, stage, removed, has_ads):
    """Bind verification to one provider UUID and wait only for public content propagation."""
    target_id = target["id"]
    if not re.fullmatch(UUID, target_id):
        raise Stop("Invalid target deployment identity")

    def check_active():
        active_branch, active = pages.active()
        info = metadata(active)
        if (active_branch != branch or active["id"] != target_id
                or info.get("commit_hash") != source_sha or info.get("commit_message") != message):
            raise Stop("Production changed during post-deploy verification")

    # The provider's exact production UUID and source/bundle receipt identify
    # the one upload. Derive only its fixed-project immutable Pages hostname;
    # never follow a provider-supplied URL or transfer provider credentials.
    check_active()
    print("Target production deployment observed:", target_id, "source:", source_sha,
          "content:", message.removeprefix(RECEIPT_PREFIX), flush=True)
    immutable_origin = f"https://{target_id[:8]}.{PROJECT}.pages.dev"
    verify_content(site, files, probe, removed, origin=immutable_origin)
    check_active()

    # The immutable deployment has passed. A cache-busted production request
    # and the original query-free public checks must BOTH converge. Retry only
    # document reads/byte mismatches, not provider identity or privacy failures.
    nonce = time.time_ns()
    deadline = time.monotonic() + PROPAGATION_TIMEOUT_SECONDS
    for attempt in range(PROPAGATION_ATTEMPTS):
        check_active()
        try:
            verify_content(site, files, probe, removed,
                           cache_key=f"{target_id}-{nonce}-{attempt}")
            verify_public(site, files, probe, stage, removed, has_ads)
        except ContentNotReady as error:
            check_active()
            remaining = deadline - time.monotonic()
            if attempt + 1 == PROPAGATION_ATTEMPTS or remaining <= PROPAGATION_INTERVAL_SECONDS:
                raise Stop(f"Production content did not converge; reconcile without upload: {error}") from error
            print("Production content pending; waiting for the exact reviewed bytes.", flush=True)
            time.sleep(PROPAGATION_INTERVAL_SECONDS)
        else:
            check_active()
            return


def publish(args):
    if not all(re.fullmatch(SHA, sha) for sha in (args.source_sha, args.previous_source_sha)):
        raise Stop("Expected full candidate and previous private source commits")
    if not re.fullmatch(UUID, args.expected_deployment):
        raise Stop("Expected the full canonical production deployment UUID")
    cli = args.wrangler.resolve(strict=True)
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    pages = Pages(account, token)
    with tempfile.TemporaryDirectory(prefix="menu-publication-") as temp:
        root = Path(temp)
        site = root / "site"
        files, digest, eligible = freeze(args.directory, site, args.ad_stage)
        message = RECEIPT_PREFIX + digest

        def is_target(deployment):
            info = metadata(deployment)
            return info.get("commit_hash") == args.source_sha and info.get("commit_message") == message

        branch, previous = pages.active()
        if previous["id"] != args.expected_deployment:
            raise Stop("Production predecessor differs from the reviewed release")
        check_previous_source(previous, args.previous_source_sha)
        probe, removed = publication_routes(files, eligible)
        if eligible:
            policy_check(ORIGIN + probe.preflight_path, args.ad_stage, status=probe.preflight_status)
        if is_target(previous):
            verify_deployment(pages, branch, previous, args.source_sha, message, site, files,
                              probe, args.ad_stage, removed, bool(eligible))
            print("Verified already-active deployment", previous["id"], "source:", args.source_sha)
            return
        if not args.verify_only and os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1":
            raise Stop("Rerun is reconciliation only; canonical deployment differs from requested release")

        for dep in recent_production_deployments(pages):
            if dep.get("environment") != "production":
                continue
            if is_target(dep):
                raise Stop("Target already has a deployment record; reconcile without redeploying")
            if dep.get("latest_stage", {}).get("status") in {"idle", "active", "queued"}:
                raise Stop("Another production deployment is pending")
        # The concurrency group excludes other workflow writes. Check again after history
        # lookup to catch an outside dashboard write; Cloudflare has no atomic compare-and-set.
        refreshed_branch, refreshed = pages.active()
        if refreshed_branch != branch or refreshed["id"] != previous["id"]:
            raise Stop("Production state changed during preflight")
        check_previous_source(refreshed, args.previous_source_sha)
        if args.verify_only:
            route, status = (probe.preflight_path, probe.preflight_status) if probe else ("/", 200)
            read(ORIGIN + route, status=status)
            print("Verified release preflight for deployment", previous["id"],
                  "previous source:", args.previous_source_sha, "candidate source:", args.source_sha)
            return
        print("Previous production deployment:", previous["id"], flush=True)
        env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR") if key in os.environ}
        env.update(CLOUDFLARE_API_TOKEN=token, CLOUDFLARE_ACCOUNT_ID=account,
                   WRANGLER_SEND_METRICS="false", CI="true")
        try:
            result = subprocess.run([str(cli), "pages", "deploy", str(site), "--project-name", PROJECT,
                                     "--branch", branch, "--commit-hash", args.source_sha,
                                     "--commit-message", message, "--commit-dirty=false"],
                                    cwd=root, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=480)
            print("Wrangler exited with status", result.returncode, flush=True)
        except subprocess.TimeoutExpired:
            print("Wrangler timed out. Reconciling by read only.", flush=True)
        for attempt in range(10):
            active_branch, active = pages.active()
            if active_branch != branch:
                raise Stop("Production branch changed during post-deploy verification")
            if is_target(active):
                if active["id"] == previous["id"]:
                    raise Stop("Unexpected target deployment identity; reconcile before continuing")
                verify_deployment(pages, branch, active, args.source_sha, message, site, files,
                                  probe, args.ad_stage, removed, bool(eligible))
                print("Verified production deployment:", active["id"], "source:", args.source_sha,
                      "content:", digest, flush=True)
                return
            if active["id"] != previous["id"]:
                raise Stop("Another production deployment became active; reconcile before continuing")
            if attempt < 9:
                time.sleep(6)
        raise Stop("Deployment outcome unresolved. Inspect Pages deployment history before any retry")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--previous-source-sha", required=True)
    parser.add_argument("--expected-deployment", required=True)
    parser.add_argument("--ad-stage", choices=["ad-free", "scoped", "live"], required=True)
    parser.add_argument("--wrangler", type=Path, required=True)
    parser.add_argument("--verify-only", action="store_true", help="Read Pages and the public host without uploading")
    try:
        publish(parser.parse_args())
    except (Stop, OSError, ValueError, KeyError, TypeError, ElementTree.ParseError) as error:
        # Provider payloads can include environment fields; log only explicit safe messages.
        sys.exit(str(error) if isinstance(error, Stop) else "Deployment check failed; reconcile using provider records")

