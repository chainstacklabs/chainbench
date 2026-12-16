import json
import tempfile
import unittest
from pathlib import Path

from chainbench.util.redact import (
    looks_like_token,
    mask_secret,
    mask_url,
    mask_urls_in_files,
)

HEX32 = "0123456789abcdef0123456789abcdef"
ALCHEMY_STYLE = "aB3dE_fG7hI-jK9lM1nO5pQ2rS4tU6vW"


class MaskSecretTests(unittest.TestCase):
    def test_long_secret_keeps_four_characters_at_each_end(self) -> None:
        self.assertEqual(mask_secret(HEX32), "0123****cdef")

    def test_medium_secret_keeps_two_characters_at_each_end(self) -> None:
        self.assertEqual(mask_secret("0123456789abcdef"), "01****ef")

    def test_short_secret_is_hidden_completely(self) -> None:
        self.assertEqual(mask_secret("hunter2"), "****")


class LooksLikeTokenTests(unittest.TestCase):
    def test_tokens(self) -> None:
        for value in (HEX32, ALCHEMY_STYLE, "a1b2c3d4e5f6g7h8"):
            with self.subTest(value=value):
                self.assertTrue(looks_like_token(value))

    def test_not_tokens(self) -> None:
        for value in ("rpc", "v3", "ethereum-mainnet-archive", "0123456789012345678", "a1b2c3d4e5f6g7h", "ext"):
            with self.subTest(value=value):
                self.assertFalse(looks_like_token(value))


class MaskUrlTests(unittest.TestCase):
    def test_token_in_path_is_masked(self) -> None:
        cases = {
            f"https://nd-123-456-789.p2pify.com/{HEX32}": "https://nd-123-456-789.p2pify.com/0123****cdef",
            f"https://mainnet.infura.io/v3/{HEX32}": "https://mainnet.infura.io/v3/0123****cdef",
            f"https://eth.g.alchemy.com/v2/{ALCHEMY_STYLE}": "https://eth.g.alchemy.com/v2/aB3d****U6vW",
            f"wss://example.quiknode.pro/{HEX32}/": "wss://example.quiknode.pro/0123****cdef/",
            f"https://host:8545/{HEX32}/ext/bc/C/rpc": "https://host:8545/0123****cdef/ext/bc/C/rpc",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(mask_url(url), expected)

    def test_sensitive_query_values_are_masked_whatever_their_length(self) -> None:
        self.assertEqual(mask_url("https://host/rpc?apikey=abc123&chain=1"), "https://host/rpc?apikey=****&chain=1")
        self.assertEqual(
            mask_url(f"https://host/rpc?access_token={HEX32}"), "https://host/rpc?access_token=0123****cdef"
        )

    def test_token_like_query_value_is_masked_under_any_name(self) -> None:
        self.assertEqual(mask_url(f"https://host/?id={HEX32}"), "https://host/?id=0123****cdef")

    def test_password_is_masked(self) -> None:
        self.assertEqual(mask_url("https://user:hunter2@host/rpc"), "https://user:****@host/rpc")

    def test_token_used_as_user_name_is_masked(self) -> None:
        self.assertEqual(mask_url(f"https://{HEX32}@host/"), "https://0123****cdef@host/")

    def test_url_without_token_is_unchanged(self) -> None:
        for url in (
            "https://api.mainnet-beta.solana.com",
            "https://rpc.ankr.com/eth",
            "https://host:8545/ext/bc/C/rpc?",
            "http://127.0.0.1:8545",
            "not a url",
            "",
        ):
            with self.subTest(url=url):
                self.assertEqual(mask_url(url), url)

    def test_request_path_is_masked(self) -> None:
        self.assertEqual(mask_url(f"/v3/{HEX32}?a=b"), "/v3/0123****cdef?a=b")


class MaskUrlsInFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.dir = Path(self._dir.name)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_tokens_are_masked_in_result_files(self) -> None:
        target = f"https://node.example.com/{HEX32}?apikey=abc123&x=1"
        ref_url = "https://user:hunter2@ref.example.com/"
        # Locust's HTML report holds the host in JSON with & escaped
        (self.dir / "report.html").write_text(
            "<script>window.templateArgs = " + json.dumps({"host": target}).replace("&", "\\u0026") + "</script>"
        )
        (self.dir / "report_failures.csv").write_text(f"POST,eth_call,HTTPError 401 for /{HEX32}\n")
        (self.dir / "worker_0.log").write_text(f"Running tests for {target}\nFetching from {ref_url}\n")
        (self.dir / "nested").mkdir()
        (self.dir / "nested" / "notes.txt").write_text(f"{target}\n")

        changed = mask_urls_in_files(self.dir, [target, ref_url, None])

        self.assertEqual(len(changed), 4)
        for path in changed:
            content = path.read_text()
            with self.subTest(path=path.name):
                self.assertNotIn(HEX32, content)
                self.assertNotIn("abc123", content)
                self.assertNotIn("hunter2", content)
        self.assertIn("https://node.example.com/0123****cdef?apikey=****&x=1", (self.dir / "worker_0.log").read_text())
        self.assertIn("apikey=****", (self.dir / "report.html").read_text())
        self.assertIn("https://user:****@ref.example.com/", (self.dir / "worker_0.log").read_text())

    def test_files_without_tokens_and_other_file_types_are_left_alone(self) -> None:
        target = f"https://node.example.com/{HEX32}"
        (self.dir / "report_stats.csv").write_text("Type,Name\nPOST,eth_call\n")
        (self.dir / "data.bin").write_bytes(HEX32.encode())

        self.assertEqual(mask_urls_in_files(self.dir, [target]), [])
        self.assertEqual((self.dir / "data.bin").read_bytes(), HEX32.encode())

    def test_short_password_is_not_replaced_outside_the_url(self) -> None:
        (self.dir / "report.log").write_text("pass=1 https://user:pass@host/\n")

        mask_urls_in_files(self.dir, ["https://user:pass@host/"])

        self.assertEqual((self.dir / "report.log").read_text(), "pass=1 https://user:****@host/\n")

    def test_urls_without_tokens_change_nothing(self) -> None:
        (self.dir / "report.log").write_text("https://rpc.ankr.com/eth\n")

        self.assertEqual(mask_urls_in_files(self.dir, ["https://rpc.ankr.com/eth", None]), [])


if __name__ == "__main__":
    unittest.main()
