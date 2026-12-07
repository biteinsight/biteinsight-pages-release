"""Focused checks for public-only output and the two Wrangler upload limits."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from build import ADSENSE_TAG, AdMarkup, BOOTSTRAP_TREE, BYTE_LIMIT, ValidationError, check_files, read_withdrawals


class OutputBoundaryTests(unittest.TestCase):
    def test_more_than_dashboard_limit(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            expected = {f"page-{n}.html" for n in range(1001)}
            for file in expected:
                (root / file).touch()
            self.assertEqual(check_files(root, expected), 1001)

    def test_disallowed_output(self):
        for extra in ("_redirects", "_worker.js", "functions/handler.js", "data/source.json", ".env"):
            with self.subTest(extra=extra), TemporaryDirectory() as folder:
                filename = Path(folder) / extra
                filename.parent.mkdir(parents=True, exist_ok=True)
                filename.touch()
                with self.assertRaises(ValidationError):
                    check_files(Path(folder), set())

    def test_symlink_and_oversize(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "nested").symlink_to(root, target_is_directory=True)
            with self.assertRaises(ValidationError):
                check_files(root, set())
            (root / "nested").unlink()
            with (root / "asset").open("wb") as stream:
                stream.truncate(BYTE_LIMIT + 1)
            with self.assertRaises(ValidationError):
                check_files(root, {"asset"})

    def test_withdrawal_ledger(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(read_withdrawals(root, BOOTSTRAP_TREE), [])
            with self.assertRaises(ValidationError):
                read_withdrawals(root, "a" * 40)
            (root / "withdrawals.json").write_text('["bantam-chef-bunnell-fl"]')
            self.assertEqual(read_withdrawals(root, "a" * 40), ["bantam-chef-bunnell-fl"])

    def test_only_exact_google_tag_in_head(self):
        tag = f'<script async crossorigin="anonymous" src="{ADSENSE_TAG}"></script>'
        parser = AdMarkup()
        parser.feed("<head>" + tag + "</head>")
        self.assertEqual(parser.google_tags, 1)
        for invalid in ("<body>" + tag, "<head></head>" + tag,
                        "<head>" + tag.replace(" async", ""),
                        "<head>" + tag.replace("anonymous", "use-credentials")):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                AdMarkup().feed(invalid)

    def test_publisher_unit_mismatch(self):
        with self.assertRaises(ValidationError):
            AdMarkup().feed('<ins class="adsbygoogle" data-ad-slot="different"></ins>')


if __name__ == "__main__":
    unittest.main()
