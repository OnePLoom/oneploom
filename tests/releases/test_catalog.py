"""공식 릴리스 목록과 다운로드의 경계를 네트워크 없이 재현한다."""

import unittest
from unittest.mock import patch
from urllib.request import Request

from oneploom.errors import Problem
from oneploom.releases import catalog


def release(version, **fields):
    asset = {"name": f"oneploom-{version}.zip", "id": 17, "size": 30,
             "state": "uploaded", "digest": "sha256:" + "a" * 64}
    return {"tag_name": "v" + version, "draft": False, "prerelease": False,
            "immutable": True, "assets": [asset]} | fields


class CatalogTests(unittest.TestCase):
    def test_numeric_order_across_pages_and_interrupted_version(self):
        repository = {"id": catalog.REPOSITORY_ID, "full_name": catalog.REPOSITORY}
        first = [release("1.9.0"), release("2.0.0"), release("1.11.0", prerelease=True),
                 release("1.12.0", draft=True), release("1.13.0-rc.1")]
        with patch.object(catalog, "PAGE_SIZE", len(first)), patch.object(
                catalog, "_get", side_effect=[repository, first, [release("1.10.0")]]) as get:
            selected = catalog.select_release()
            self.assertEqual(selected.version, "1.10.0")
            self.assertTrue(selected.newer_major)
            self.assertIn("page=2", get.call_args.args[0])
        with patch.object(catalog, "_releases", return_value=[release("1.9.0"), release("1.10.0")]):
            self.assertEqual(catalog.select_release(pending="1.9.0").version, "1.9.0")

    def test_untrusted_or_incomplete_latest_is_not_replaced_with_older(self):
        good = release("1.2.0")
        asset, = good["assets"]
        for newest in (good | {"immutable": False}, good | {"assets": []}, good | {"assets": [asset, asset]},
                       good | {"assets": [asset | {"size": catalog.MAX_ZIP + 1}]},
                       good | {"assets": [asset | {"digest": None}]}, {}):
            with self.subTest(newest=newest), patch.object(catalog, "_releases", return_value=[release("1.0.0"), newest]):
                with self.assertRaises(Problem) as problem:
                    catalog.select_release()
                self.assertEqual(problem.exception.reason, "release_metadata")

    def test_unknown_source_empty_list_incompatible_and_network_are_different(self):
        with patch.object(catalog, "_get", return_value={"id": 0, "full_name": catalog.REPOSITORY}):
            with self.assertRaises(Problem) as error:
                catalog.select_release()
            self.assertEqual(error.exception.reason, "release_source")
        for rows, pending, reason in (([], None, "release_missing"), ([release("2.1.0")], None, "release_incompatible"),
                                      ([release("1.1.0")], "1.0.0", "release_pending")):
            with patch.object(catalog, "_releases", return_value=rows), self.assertRaises(Problem) as error:
                catalog.select_release(pending=pending)
            self.assertEqual(error.exception.reason, reason)
        with patch.object(catalog, "build_opener") as opener, patch.object(catalog, "sleep") as sleep:
            opener.return_value.open.side_effect = TimeoutError("private")
            with self.assertRaises(Problem) as error:
                catalog.select_release()
            self.assertEqual(error.exception.reason, "release_unavailable")
            self.assertNotIn("private", str(error.exception))
            self.assertEqual(opener.return_value.open.call_count, 2)
            sleep.assert_called_once()

    def test_one_retry_for_transient_failure_and_none_for_untrusted_data(self):
        with patch.object(catalog, "_request", side_effect=[TimeoutError(), [], catalog._invalid()]) as request, \
                patch.object(catalog, "sleep"):
            self.assertEqual(catalog._get("/releases", catalog.MAX_METADATA), [])
            with self.assertRaises(Problem):
                catalog._get("/releases", catalog.MAX_METADATA)
            self.assertEqual(request.call_count, 3)

    def test_truncated_response_or_full_page_limit_is_not_the_latest(self):
        with patch.object(catalog, "build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.headers = {"Content-Length": "3"}
            response.read.return_value = b"[]"
            with self.assertRaises(Problem) as error:
                catalog.select_release()
            self.assertEqual(error.exception.reason, "release_metadata")
        repository = {"id": catalog.REPOSITORY_ID, "full_name": catalog.REPOSITORY}
        with patch.object(catalog, "MAX_PAGES", 1), patch.object(catalog, "PAGE_SIZE", 1), \
                patch.object(catalog, "_get", side_effect=[repository, [release("1.0.0")]]):
            with self.assertRaises(Problem) as error:
                catalog.select_release()
            self.assertEqual(error.exception.reason, "release_metadata")

    def test_only_asset_may_redirect_to_https_release_host(self):
        handler = catalog._AssetRedirect()
        url = "https://release-assets.githubusercontent.com/file"
        asset = Request(catalog.API + "/releases/assets/17")
        request = handler.redirect_request(asset, None, 302, "", {}, url)
        self.assertEqual(request.full_url, url)
        for original, target in ((Request(catalog.API), url), (asset, url.replace("https:", "http:")),
                                 (asset, url.replace(".com", ".com.invalid")), (request, url)):
            with self.assertRaises(Problem):
                handler.redirect_request(original, None, 302, "", {}, target)
