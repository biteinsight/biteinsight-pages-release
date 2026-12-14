"""Allow structured restaurant data over an immutable renderer and source archive."""
import argparse
import csv
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote, urlsplit

PREVIOUS_RENDERER = "74133245942fb268418f47398ee663bb0075f256"
RENDERER_COMMIT = "1b6dd1cee2352e9e65950d277a6414de316bf074"
RENDERER_TREE = "6a3217946a4cdc8237b1bef0fa9a0f4f77571617"
SHA = r"[0-9a-f]{40}"
SLUG = r"[^\W_]+(?:-[^\W_]+)*"
DATA_PATH = re.compile(r"(published-menus|menu-updates|withdrawal-records)/(" + SLUG + r")\.json")
THAI = "thai-and-i-bunnell-fl"
MAX_RECORD = 25 * 1024 * 1024


class PolicyError(ValueError):
    """Only fixed diagnostics from this class may be printed to a public log."""


def require(condition, message):
    if not condition:
        raise PolicyError(message)


def parse(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "Duplicate JSON key")
        return result
    require(len(raw) <= MAX_RECORD, "Data record exceeds input limit")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except PolicyError:
        raise
    except (ValueError, RecursionError) as exc:
        raise PolicyError("Invalid structured UTF-8 data") from exc


def keys(obj, required, optional=""):
    needed = set(required.split())
    require(type(obj) is dict and needed <= obj.keys() <= needed | set(optional.split()),
            "Unexpected structured record fields")


def string(value, allow_empty=False):
    require(type(value) is str and (allow_empty or value.strip()) and
            not any(unicodedata.category(c) in {"Cc", "Cs"} and c not in "\t\r\n" for c in value),
            "Invalid text field")
    return value


def slug(value):
    require(re.fullmatch(SLUG, string(value)) and value == unicodedata.normalize("NFC", value).lower()
            and len(value.encode()) <= 230 and value != THAI, "Unsafe or reserved slug")
    return value


def timestamp(value):
    require(type(value) is str and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", value),
        "Capture or withdrawal date must include a timezone")
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise PolicyError("Invalid capture or withdrawal date") from exc
    require(instant <= datetime.now(timezone.utc), "Future capture or withdrawal date")
    return instant


def web_url(value, *, apex_path=None):
    string(value)
    require(not any(c.isspace() or c == "\\" or ord(c) < 32 for c in value), "Malformed public URL")
    try:
        u = urlsplit(value)
        hostname = (u.hostname or "").encode("idna").decode().lower().rstrip(".")
        port = u.port
    except (ValueError, UnicodeError) as exc:
        raise PolicyError("Invalid public URL") from exc
    require(u.scheme in ("https", "http") and bool(hostname) and port in (None, 80, 443)
            and u.username is None and u.password is None and "." in hostname
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in hostname.split(".")),
            "Source must be a public web URL")
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        addr = None
    require(addr is None and not hostname.endswith((".local", ".localhost", ".internal")) and
            not any(hostname == h or hostname.endswith("." + h) for h in ("bubbleapps.io", "stripe.com")),
            "Protected or private source destination")
    if hostname == "biteinsight.com" or hostname.endswith(".biteinsight.com"):
        require(apex_path is not None and hostname == "biteinsight.com" and u.netloc == hostname
                and u.scheme == "https" and not u.query and not u.fragment
                and re.fullmatch(apex_path, unquote(u.path)), "Protected BiteInsight destination")


def money(value, kind, priced_kinds):
    require((value is None and kind == "unlisted") or
            (type(value) is int and value >= 0 and kind in priced_kinds), "Invalid price and price kind")


def menu_record(data, key):
    keys(data, "restaurant sections provenance")
    r, provenance = data["restaurant"], data["provenance"]
    keys(provenance, "source_url captured_at reference")
    keys(r, "id slug name address city city_slug state_code postal_code hours phone description "
         "coverage status source_url source_snapshot_at verified_at", "website")
    require(slug(r["slug"]) == key and r["status"] == "listed" and r["coverage"] == "partial"
            and r["verified_at"] is None and r["state_code"] == "FL", "Invalid listed restaurant identity")
    for k in ("id", "name", "address", "city"):
        string(r[k])
    require(re.fullmatch(r"[A-Za-z0-9_-]+", r["id"]), "Invalid restaurant ID")
    slug(r["city_slug"])
    require(re.fullmatch(r"[0-9]{5}(?:-[0-9]{4})?", string(r["postal_code"])), "Invalid postal code")
    for k in ("hours", "phone", "description"):
        string(r[k], allow_empty=True)
    if "website" in r and r["website"]:
        web_url(r["website"])
    elif "website" in r:
        string(r["website"], allow_empty=True)
    apex_path = "/restaurant/" + re.escape(key)
    web_url(r["source_url"], apex_path=apex_path)
    web_url(provenance["source_url"], apex_path=apex_path)
    string(provenance["reference"])
    require(provenance["captured_at"] == r["source_snapshot_at"], "Snapshot provenance date differs")
    timestamp(r["source_snapshot_at"])
    require(type(data["sections"]) is list, "Invalid categories")
    seen, dishes = set(), 0
    for s in data["sections"]:
        keys(s, "id name description supplement items")
        require(type(s["supplement"]) is bool and type(s["items"]) is list, "Invalid category data")
        string(s["name"])
        string(s["description"], allow_empty=True)
        require(re.fullmatch(r"[\w-]+", string(s["id"])) and s["id"] not in seen, "Invalid category ID")
        seen.add(s["id"])
        for d in s["items"]:
            keys(d, "id name description display_price price_minor price_kind currency options availability "
                 "source_url source_bubble_id source_snapshot_at detail_observed_at")
            require(re.fullmatch(r"[\w-]+", string(d["id"])) and d["id"] not in seen, "Invalid dish ID")
            seen.add(d["id"])
            dishes += 1
            string(d["name"])
            string(d["description"], allow_empty=True)
            string(d["display_price"], allow_empty=True)
            require(d["currency"] == "USD" and d["availability"] in ("listed", "unavailable")
                    and type(d["options"]) is list, "Invalid dish data")
            money(d["price_minor"], d["price_kind"], ("fixed", "from"))
            # Multi-option price descriptions retain their source wording. A single
            # displayed price must agree with the amount supplied to structured data.
            displayed = re.fullmatch(r"(?:from\s+)?\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?",
                                     d["display_price"].strip(), re.I)
            if displayed:
                cents = displayed[1].replace(",", "") + (displayed[2] or "").ljust(2, "0")
                require(str(d["price_minor"]) == (cents.lstrip("0") or "0"), "Displayed and structured prices differ")
            if d["source_url"] is not None:
                web_url(d["source_url"], apex_path=r"/item/[\w-]+")
            require(d["source_bubble_id"] is None or re.fullmatch(r"\d+x\d+", string(d["source_bubble_id"])),
                    "Invalid source dish ID")
            timestamp(d["source_snapshot_at"])
            if d["detail_observed_at"] is not None:
                timestamp(d["detail_observed_at"])
            for opt in d["options"]:
                keys(opt, "group_name name price_minor price_kind")
                string(opt["group_name"])
                string(opt["name"])
                money(opt["price_minor"], opt["price_kind"], ("extra", "total"))
    require(dishes > 0, "Restaurant menu has no dishes")


def compare_menu(old, new):
    previous, current = old["restaurant"], new["restaurant"]
    require((previous["id"], previous["slug"]) == (current["id"], current["slug"]),
            "Restaurant identity changed")
    require(timestamp(previous["source_snapshot_at"]) <= timestamp(current["source_snapshot_at"]),
            "Restaurant capture moved backwards")
    old_items = {d["id"]: d for s in old["sections"] for d in s["items"]}
    for s in new["sections"]:
        for d in s["items"]:
            prior = old_items.get(d["id"])
            if prior:
                if prior.get("source_bubble_id"):
                    require(d.get("source_bubble_id") == prior["source_bubble_id"] and
                            d.get("source_url") == prior["source_url"], "Recovered dish source identity changed")
                require(timestamp(prior["source_snapshot_at"]) <= timestamp(d["source_snapshot_at"]),
                        "Dish capture moved backwards")
                if prior.get("detail_observed_at"):
                    require(d.get("detail_observed_at") and timestamp(prior["detail_observed_at"])
                            <= timestamp(d["detail_observed_at"]), "Dish detail provenance was erased")


def apply_catalog(source, menus):
    """Overlay validated historical updates without changing the recovered evidence."""
    with (source / "upstream/data/bubble-restaurants.csv").open(encoding="utf-8", newline="") as handle:
        original_ids = {r["platform_id"] for r in csv.DictReader(handle)}
    catalog = {m["restaurant"]["slug"]: m for m in menus}
    for path in sorted((source / "menu-updates").glob("*.json")):
        old = catalog.get(path.stem)
        require(old is not None and old.get("historical_cohort"), "Correction must reference a recovered menu")
        new = parse(path.read_bytes())
        menu_record(new, path.stem)
        compare_menu(old, new)
        require(new["restaurant"]["source_url"] == old["restaurant"]["source_url"],
                "Recovered restaurant source identity changed")
        digest = hashlib.sha256(json.dumps([new["restaurant"], new["sections"]], ensure_ascii=False,
                                           separators=(",", ":")).encode()).hexdigest()
        catalog[path.stem] = {**old, **new, "digest": digest}
    ids = set()
    for m in catalog.values():
        r = m["restaurant"]
        if not m.get("historical_cohort"):
            require(r["id"] not in original_ids, "Reserved restaurant identity")
        require(r["id"] not in ids, "Duplicate restaurant identity")
        require(re.sub(r"[^a-z0-9]", "", r["name"].casefold().replace("&", "and")) != "thaiandi",
                "Protected restaurant identity")
        ids.add(r["id"])
    return list(catalog.values())


def git(repo, *args):
    result = subprocess.run(["git", "--no-replace-objects", "-C", repo, *args],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    require(result.returncode == 0, "Private Git object or ancestry could not be verified")
    return result.stdout


def files(repo, ref):
    entries = {}
    for item in git(repo, "ls-tree", "-r", "-l", "-z", ref).split(b"\0"):
        if item:
            meta, path = item.split(b"\t", 1)
            mode, typ, sha, size = meta.split()
            require(typ == b"blob" and mode in (b"100644", b"100755"), "Unsupported Git object")
            try:
                name = path.decode("utf-8")
            except UnicodeDecodeError:
                raise PolicyError("Unsupported private Git path encoding") from None
            entries[name] = (mode, sha.decode("ascii"), int(size))
    return entries


def renderer_files(layout):
    """Keep approved data mutable when a new renderer tree includes live menus."""
    return {path: entry for path, entry in layout.items()
            if path != "withdrawals.json" and DATA_PATH.fullmatch(path) is None}


def data_files(layout, fixed):
    require(all(layout.get(k) == v for k, v in fixed.items()), "Pinned renderer or historical source changed")
    result = {}
    for path in layout.keys() - fixed.keys():
        mode, oid, length = layout[path]
        require(mode == b"100644" and length <= MAX_RECORD, "Invalid data file mode or size")
        if path != "withdrawals.json":
            match = DATA_PATH.fullmatch(path)
            require(match is not None, "Source contains a file outside the approved data paths")
            slug(match[2])
        result[path] = oid
    return result


def check(repo, candidate, previous, tree):
    require(all(isinstance(x, str) and re.fullmatch(SHA, x) for x in (candidate, previous, tree)),
            "Exact Git objects are required")
    require(git(repo, "cat-file", "-t", candidate).strip() == b"commit"
            and git(repo, "cat-file", "-t", previous).strip() == b"commit", "Source inputs must be commits")
    require(git(repo, "rev-parse", candidate + "^{tree}").decode().strip() == tree, "Candidate tree differs")
    git(repo, "merge-base", "--is-ancestor", previous, candidate)
    # The separately authorized renderer upgrade is exactly one reviewed direct child.
    # Its tree includes the unchanged historical catalog. All other releases use
    # the normal immutable-renderer and append-only data checks below.
    if previous == PREVIOUS_RENDERER and candidate == RENDERER_COMMIT:
        require(tree == RENDERER_TREE and git(repo, "show", "-s", "--format=%P", candidate).decode().strip()
                == previous, "Renderer upgrade differs from the pinned transition")
        return
    fixed = renderer_files(files(repo, RENDERER_TREE))
    old = data_files(files(repo, previous), fixed)
    new = data_files(files(repo, candidate), fixed)
    require(old.keys() <= new.keys(), "An existing menu or withdrawal record was removed")
    require(not new or "withdrawals.json" in new, "Updated source requires a withdrawal ledger")

    def read(oid):
        return parse(git(repo, "cat-file", "blob", oid))

    def ledger(layout):
        data = read(layout["withdrawals.json"]) if "withdrawals.json" in layout else []
        require(type(data) is list and len(set(slug(s) for s in data)) == len(data), "Invalid withdrawal ledger")
        return set(data)

    withdrawn = ledger(new)
    require(ledger(old) <= withdrawn, "Withdrawal reversed")
    receipts = {f"withdrawal-records/{s}.json" for s in withdrawn}
    require(receipts == {p for p in new if p.startswith("withdrawal-records/")}, "Withdrawal evidence mismatch")
    for path, oid in new.items():
        if path == "withdrawals.json":
            continue
        key = Path(path).stem
        data = read(oid)
        if path in receipts:
            require(path not in old or old[path] == oid, "Existing withdrawal evidence changed")
            keys(data, "slug received_at reference")
            require(data["slug"] == key, "Withdrawal evidence identifies another menu")
            timestamp(data["received_at"])
            string(data["reference"])
        else:
            menu_record(data, key)
            if path in old and old[path] != oid:
                compare_menu(read(old[path]), data)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, required=True)
    for arg in ("--candidate", "--previous", "--tree"):
        p.add_argument(arg, required=True)
    try:
        check(**vars(p.parse_args()))
    except PolicyError as exc:
        sys.exit(str(exc))
    except Exception:
        sys.exit("Private structured input validation failed")
