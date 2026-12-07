"""Accept immutable menu-data requests on the pinned, locked public controller."""
import argparse
import base64
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPO = "biteinsight/biteinsight-pages-release"
PRIVATE_REMOTE = "https://github.com/biteinsight/biteinsight-astro.git"
RENDERER_COMMIT = "a3e950081f030e79e507652365e30c0a8ecb4fc8"
OWNER_ID = 283505090
TITLE = "Release menu data"
SHA = r"[0-9a-f]{40}"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
FIELDS = {"source_sha", "source_tree", "previous_source_sha", "expected_deployment"}


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate release field")
        result[key] = value
    return result


def parse_record(body):
    require(isinstance(body, str) and 0 < len(body) <= 1024, "Invalid release request")
    try:
        record = json.loads(body, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise SystemExit("Invalid release JSON") from None
    require(type(record) is dict and record.keys() == FIELDS, "Unexpected release fields")
    for field, value in record.items():
        pattern = UUID if field == "expected_deployment" else SHA
        require(isinstance(value, str) and re.fullmatch(pattern, value), "Invalid Git pin or deployment UUID")
    return record


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api(path):
    req = Request("https://api.github.com/repos/" + REPO + path, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json"})
    try:
        with build_opener(NoRedirect).open(req, timeout=20) as response:
            return json.load(response)
    except (URLError, ValueError):
        raise SystemExit("Could not confirm current GitHub state") from None


def authorize(event, env):
    repo = event.get("repository", {})
    issue = event.get("issue", {})
    sender = event.get("sender", {})
    author = issue.get("user", {})
    require(env.get("GITHUB_EVENT_NAME") == "issues" and event.get("action") == "opened"
            and env.get("GITHUB_RUN_ATTEMPT") == "1", "Only the original issue-opened run is accepted")
    require(env.get("GITHUB_ACTOR_ID") == str(OWNER_ID)
            and sender.get("id") == author.get("id") == OWNER_ID
            and sender.get("type") == author.get("type") == "User", "Unauthorized release requester")
    require(repo.get("full_name") == env.get("GITHUB_REPOSITORY") == REPO
            and repo.get("owner", {}).get("id") == OWNER_ID
            and repo.get("default_branch") == "main" and repo.get("private") is False
            and type(repo.get("id")) is int and repo["id"] > 0
            and str(repo["id"]) == env.get("GITHUB_REPOSITORY_ID") == env.get("PAGES_REPOSITORY_ID"),
            "Unexpected controller repository")
    require(issue.get("title") == TITLE and "pull_request" not in issue
            and type(issue.get("number")) is int and issue["number"] > 0
            and issue.get("state") == "open", "Unexpected release issue")
    head = env.get("GITHUB_SHA", "")
    require(env.get("GITHUB_REF") == "refs/heads/main" and env.get("GITHUB_REF_PROTECTED") == "true"
            and re.fullmatch(SHA, head) and head == env.get("PAGES_CONTROLLER_SHA"),
            "Unexpected controller revision or branch")
    record = parse_record(issue.get("body"))
    branch = api("/branches/main")
    require(branch.get("protected") is True and branch.get("commit", {}).get("sha") == head,
            "Stale or unprotected controller")
    rules = api("/rules/branches/main?per_page=100")
    require({"update", "deletion", "non_fast_forward"} <= {rule["type"] for rule in rules},
            "The controller branch lacks its required update and deletion restrictions")
    current = api("/issues/" + str(issue["number"]))
    require(current.get("state") == "open" and current.get("user", {}).get("id") == OWNER_ID
            and current.get("title") == TITLE and current.get("body") == issue["body"],
            "Release issue closed or changed after opening")
    return record


def stage_source(record, destination, token):
    # Only Git objects are fetched. No candidate file, hook, submodule or LFS filter is run.
    require(bool(token) and not destination.exists(), "Missing source credential or checkout is not fresh")
    env = {key: os.environ[key] for key in ("HOME", "PATH") if key in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    token64 = base64.b64encode(("x-access-token:" + token).encode()).decode("ascii")
    env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
               GIT_CONFIG_VALUE_0="Authorization: Basic " + token64, GIT_CONFIG_KEY_1="http.followRedirects",
               GIT_CONFIG_VALUE_1="false")

    def git(*args):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], check=True, env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    fetch = ["-C", str(destination), "fetch", "--no-tags", "--no-recurse-submodules"]
    try:
        git("init", "--template=", str(destination))
        # The first upgraded release needs its parent for the exact predecessor
        # and ancestry checks. Routine data releases remain shallow at the renderer.
        depth = "2" if record["source_sha"] == RENDERER_COMMIT else "1"
        git(*fetch, "--depth=" + depth, PRIVATE_REMOTE, RENDERER_COMMIT)
        git("-C", str(destination), "update-ref", "refs/heads/renderer", RENDERER_COMMIT)
        git(*fetch, PRIVATE_REMOTE, record["source_sha"])
        git("-C", str(destination), "update-ref", "--no-deref", "HEAD", record["source_sha"])
        for name in ("source_sha", "previous_source_sha"):
            git("-C", str(destination), "cat-file", "-e", record[name] + "^{commit}")
        git("-C", str(destination), "merge-base", "--is-ancestor", RENDERER_COMMIT, record["source_sha"])
    except (subprocess.SubprocessError, OSError):
        raise SystemExit("Private Git object retrieval or source ancestry check failed") from None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["authorize", "fetch"])
    args = parser.parse_args()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    record = authorize(event, os.environ)
    if args.operation == "fetch":
        stage_source(record, Path("private-source"), os.environ.get("MENU_SOURCE_READ", ""))
    else:
        with open(os.environ["GITHUB_OUTPUT"], "a") as outputs:
            for key, value in record.items():
                print(f"{key}={value}", file=outputs)


if __name__ == "__main__":
    main()
