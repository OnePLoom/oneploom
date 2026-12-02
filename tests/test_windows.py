import os
import unittest
from unittest.mock import patch

from oneploom.errors import Problem
from oneploom.platforms.windows.paths import catalog_path, local_app_data, windows_path


class PathFormatTests(unittest.TestCase):
    def test_ambiguous_or_unsupported_inputs(self):
        for value in ["", " ", None, 123, "C:relative", "\\root-relative", "/root-relative", "https://host/path", "\\\\server\\share", "\\\\?\\C:\\x", "a\x00b", "a:b", "file.", "file ", "NUL", "a/COM1.txt", "COM¹.txt", "CONIN$", "LPT1 .txt"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                windows_path(value)

    def test_relative_scope_rules(self):
        for value in ["C:/project", ".", "..", "a/..", "a/../../b"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                windows_path(value, relative=True)
        self.assertEqual(str(windows_path("tools/한글 폴더", relative=True)), "tools\\한글 폴더")
        self.assertEqual(str(windows_path("a/../b", relative=True)), "a\\..\\b")

    def test_absolute_paths_are_required_for_saved_roots(self):
        for value in ["relative", ".", "../A"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                windows_path(value, absolute=True)


@unittest.skipUnless(os.name == "nt", "Windows 사용자 폴더 조회 API 검사")
class WindowsTests(unittest.TestCase):
    def test_actual_known_folder_lookup_without_creation(self):
        path = catalog_path()
        self.assertTrue(path.is_absolute())
        self.assertEqual(path.name, "projects.json")
        self.assertEqual(path.parent.name, "OnepLoom")
        self.assertTrue(path.parent.parent.is_dir())
        before = path.exists()
        self.assertEqual(catalog_path(), path)
        self.assertEqual(path.exists(), before)

    def test_user_data_location_is_shared_with_catalog_without_creation(self):
        data = local_app_data()
        self.assertTrue(data.is_dir())
        self.assertEqual(catalog_path(), data / "OnepLoom/projects.json")

    def test_catalog_keeps_its_error_when_common_location_lookup_fails(self):
        with patch("oneploom.platforms.windows.paths.local_app_data",
                   side_effect=Problem("user_data_unavailable", "unavailable")):
            with self.assertRaises(Problem) as error:
                catalog_path()
        self.assertEqual(error.exception.reason, "invalid_project_catalog")


if __name__ == "__main__":
    unittest.main()
