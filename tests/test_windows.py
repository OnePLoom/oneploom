import os
import unittest

from oneploom.platforms.windows.paths import catalog_path, windows_path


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


if __name__ == "__main__":
    unittest.main()
