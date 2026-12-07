"""Build and check the reviewed standalone source with standard Python and Node."""
import argparse
import importlib.util
from collections import Counter
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

ORIGIN = "https://menus.biteinsight.com"
THAI = "https://biteinsight.com/restaurant/thai-and-i-bunnell-fl"
BOOTSTRAP_TREE = "cd352b0bbe8bb8bae4460ca5588775e5fab74a45"
ADSENSE_TAG = "https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client=ca-pub-9299472388754222"
SLOTS = {"sidebar": "9034039336", "early": "6407875991",
         "middle": "1451449826", "late": "5094794327"}
FILE_LIMIT = 20_000
BYTE_LIMIT = 25 * 1024 * 1024
# These are the public top-level routes and assets in the reviewed standalone build.
# New restaurant paths come from the content model automatically.
FIXED = {
    "index.html", "404.html", "credits/index.html", "ads.txt", "_headers", "robots.txt", "sitemap.xml",
    "assets/biteinsight.svg", "assets/biteinsight-icon.svg", "assets/cuban-sandwich-1080.webp",
    "assets/site.css", "assets/menu-base.css", "assets/directory.js", "assets/menu-ads.js",
}


class ValidationError(Exception):
    """Safe, generic diagnostic for public logs."""


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def check_files(root, expected):
    """Reject private/byproduct paths, runtime code, special files, and all symlinks."""
    require(root.is_dir() and not root.is_symlink(), "Unexpected public output directory")
    actual = set()
    for path in root.rglob("*"):
        require(not path.is_symlink(), "Symlink in public output")
        if path.is_dir():
            continue
        require(path.is_file(), "Special file in public output")
        require(path.stat().st_size <= BYTE_LIMIT, "Pages file-size limit exceeded")
        name = path.relative_to(root).as_posix()
        require(name in expected, "Unexpected path in public output")
        actual.add(name)
    require(actual == expected, "Public output missing expected files")
    require(len(actual) <= FILE_LIMIT, "Wrangler file-count limit exceeded")
    return len(actual)


class AdMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.units = 0
        self.placements = []
        self.robots = []
        self.privacy_controls = 0
        self.in_head = False
        self.google_tags = 0

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "head":
            self.in_head = True
        if tag == "script" and attrs.get("src") == ADSENSE_TAG:
            require(self.in_head and len(attributes) == 3 and attrs == {
                "src": ADSENSE_TAG, "async": None, "crossorigin": "anonymous",
            }, "Invalid Google publisher tag")
            self.google_tags += 1
        if "data-placement" in attrs:
            self.placements.append(attrs["data-placement"])
            if attrs["data-placement"] == "sidebar":
                require(attrs.get("data-mobile-slot") == SLOTS["early"], "Unexpected mobile lead unit")
        if "data-privacy-settings" in attrs:
            self.privacy_controls += 1
        if tag == "meta" and attrs.get("name") == "robots":
            self.robots.append(attrs.get("content", ""))
        if tag == "ins" and "adsbygoogle" in attrs.get("class", "").split():
            require(self.placements and self.placements[-1] in SLOTS
                    and attrs.get("data-ad-slot") == SLOTS[self.placements[-1]]
                    and attrs.get("data-ad-client") == "ca-pub-9299472388754222"
                    and attrs.get("data-ad-format") == "auto"
                    and attrs.get("data-full-width-responsive") == "true", "Unexpected manual unit")
            self.units += 1

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False


def check_output(source, output, menus, mode):
    from inventory import menu_path
    from menu import ad_placements, structured
    from verify_output import Page

    by_file = {f"restaurant/{m['restaurant']['slug']}/index.html": m for m in menus}
    count = check_files(output, FIXED | by_file.keys())
    menu_paths = {menu_path(m["restaurant"]["slug"]) for m in menus}
    sitemap = [e.text for e in ElementTree.parse(output / "sitemap.xml").findall("./{*}url/{*}loc")]
    require(Counter(sitemap) == Counter([ORIGIN + "/", *(ORIGIN + p for p in menu_paths)]),
            "Sitemap differs from active menu catalog")
    require((output / "robots.txt").read_text().splitlines() ==
            ["User-agent: *", "Allow: /", "Sitemap: " + ORIGIN + "/sitemap.xml"], "Unexpected robots policy")
    require((output / "ads.txt").read_bytes() == (source / "upstream/src/data/ads.txt").read_bytes(),
            "Seller record differs")
    require((output / "assets/menu-ads.js").read_bytes() == (source / "ads/menu-ads.js").read_bytes(),
            "Public ad client differs from tested source")
    require((output / "_headers").read_bytes() == (source / "pages-headers.txt").read_bytes(),
            "Published headers differ from source")
    dish_count = placements = eligible = 0
    for path in sorted(output.rglob("*.html")):
        name = path.relative_to(output).as_posix()
        html = path.read_text(encoding="utf-8")
        page, ads = Page(), AdMarkup()
        for parser in (page, ads):
            parser.feed(html)
            parser.close()
        ids = set(page.ids)
        require(len(ids) == len(page.ids), "Nonunique navigation fragment")
        for tag, link in page.links:
            url = urlsplit(link)
            if url.scheme or url.netloc:
                require(tag not in {"script", "img", "iframe"} or (tag == "script" and link == ADSENSE_TAG),
                        "Unexpected third-party asset")
            elif link.startswith("#"):
                require(unquote(url.fragment) in ids, "Missing menu navigation anchor")
            elif url.path:
                target = output / unquote(url.path).lstrip("/")
                require(url.path.startswith("/") and target.resolve().is_relative_to(output)
                        and (target.is_file() or (target / "index.html").is_file()), "Broken public link")
        menu = by_file.get(name)
        wanted = []
        if menu:
            canonical = ORIGIN + menu_path(menu["restaurant"]["slug"])
            require(page.canonical == canonical and not ads.robots, "Invalid menu canonical/indexing")
            require(json.loads(page.schema) == json.loads(structured(menu, canonical)), "Menu SEO differs from source")
            dishes = [d["id"] for section in menu["sections"] for d in section["items"]]
            require(dishes == page.cards, "Dish coverage or order differs")
            dish_count += len(dishes)
            if mode != "ad-free":
                info, breaks = ad_placements(menu["sections"])
                wanted = (["sidebar"] if info else []) + list(breaks.values())
        elif name == "index.html":
            require(page.canonical == ORIGIN + "/" and not ads.robots, "Invalid directory canonical/indexing")
            directory_menus = [url for tag, url in page.links if tag == "a" and url.startswith("/restaurant/")]
            require(Counter(directory_menus) == Counter(menu_paths) and ("a", THAI) in page.links,
                    "Directory navigation or protected Bubble link differs")
        elif name == "credits/index.html":
            require(page.canonical == ORIGIN + "/credits/", "Invalid credits canonical")
        else:
            require(any("noindex" in item for item in ads.robots), "Missing noindex on 404")
        require(ads.placements == wanted and ads.units == len(wanted), "Unexpected placement count/order")
        require(page.links.count(("script", "/assets/menu-ads.js")) == bool(wanted)
                and ads.google_tags == bool(wanted) and ads.privacy_controls == bool(wanted), "Advertising entrypoint or privacy control differs")
        placements += ads.units
        eligible += bool(wanted)
    print(f"Validated {count} files, {len(menus)} menus, {dish_count} dishes, "
          f"{eligible} eligible pages and {placements} placements.")


def read_withdrawals(source, reviewed_tree):
    ledger = source / "withdrawals.json"
    if not ledger.exists():
        require(reviewed_tree == BOOTSTRAP_TREE, "Missing withdrawal ledger for updated source")
        return []
    require(ledger.is_file() and not ledger.is_symlink(), "Invalid withdrawal ledger")
    withdrawn = json.loads(ledger.read_text(encoding="utf-8"))
    require(isinstance(withdrawn, list)
            and all(isinstance(s, str) and re.fullmatch(r"[^\W_]+(?:-[^\W_]+)*", s) for s in withdrawn)
            and len(withdrawn) == len(set(withdrawn)), "Invalid withdrawals.json")
    return withdrawn


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--source-tree", help="Pinned Git tree verified by the checkout step")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mode", choices=["ad-free", "scoped", "live"], required=True)
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    require(not args.output.is_symlink(), "Refuse symlink output")
    output = args.output.resolve()
    require(not output.exists() and not output.is_relative_to(source), "Use a fresh external output directory")
    withdrawals = read_withdrawals(source, args.source_tree)
    # Isolated Python (-I) omits the script directory. Only these two trusted
    # module roots are added. The Git policy checked every renderer byte before
    # this archive was made, including the historical Node catalog reader.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from data_policy import apply_catalog

    sys.path.append(str(source))
    from inventory import active_menus, load_menus

    catalog = apply_catalog(source, load_menus(source / "upstream"))
    menus = active_menus(catalog, withdrawals)
    # The pinned build module takes a catalog loader. Supply the validated
    # catalog through that binding, retaining the original page renderer.
    spec = importlib.util.spec_from_file_location("standalone_menu_builder", source / "build.py")
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    renderer.load_menus = lambda upstream: catalog
    output.mkdir()
    with TemporaryDirectory() as tmp:
        renderer.build(output, Path(tmp) / "map.csv", withdrawals, manual_ads=args.mode != "ad-free")
    result = subprocess.run(["node", str(source / "ads/test-menu-ads.mjs")], cwd=source,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    require(result.returncode == 0, "Ad consent checks failed")
    check_output(source, output, menus, args.mode)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # The control workflow can be public. Never print private catalog rows or a subprocess command.
        if isinstance(error, ValidationError):
            print(f"Build validation failed: {error}", file=sys.stderr)
        else:
            print(f"Build validation failed ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)
