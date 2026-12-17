"""Tests for opening Live sets from the interactive tree browser."""
import os
import subprocess
import tempfile
import unittest


from unittest import mock


from abletools.utils import process_utils, tree_browser
from abletools.utils.tree import TreeItem
from abletools.utils.tree_browser import TreeBrowser


class OpenInLiveTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.set_path = os.path.join(self.folder.name, "Song.als")
        with open(self.set_path, "wb") as f:
            f.write(b"")
        self.plugin = TreeItem("Serum")
        self.project = TreeItem("Song.als", path=self.set_path, children=[self.plugin])
        self.root = TreeItem("Projects", path=self.folder.name, children=[self.project], expanded=True)
        self.browser = TreeBrowser(self.root, "test", None, False)

    def tearDown(self):
        self.folder.cleanup()

    def test_finds_the_set_an_item_belongs_to(self):
        self.assertEqual(self.browser.get_live_set(self.project), self.set_path)
        self.assertEqual(self.browser.get_live_set(self.plugin), self.set_path)
        # a folder isn't a set
        self.assertIsNone(self.browser.get_live_set(self.root))

    def test_opens_the_selected_set(self):
        self.browser.cursor = 1
        with mock.patch.object(tree_browser, "open_in_live") as open_in_live:
            self.browser._open_in_live()
        open_in_live.assert_called_once_with(self.set_path)
        self.assertEqual(self.browser.message, "Opened 'Song.als' in Live.")

    def test_tells_why_it_cant_open(self):
        self.browser.cursor = 0
        self.browser._open_in_live()
        self.assertEqual(self.browser.message, "Select a project to open it in Live.")
        self.browser.cursor = 1
        with mock.patch.object(tree_browser, "open_in_live", side_effect=OSError("Live isn't installed")):
            self.browser._open_in_live()
        self.assertIn("Live isn't installed", self.browser.message)
        os.remove(self.set_path)
        self.browser._open_in_live()
        self.assertEqual(self.browser.message, "This set no longer exists.")

    def test_open_in_live_uses_live_on_macos(self):
        with mock.patch.object(process_utils.sys, "platform", "darwin"), \
                mock.patch.object(process_utils.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            process_utils.open_in_live(self.set_path)
        self.assertEqual(run.call_args[0][0], ["open", "-b", "com.ableton.live", self.set_path])
        with mock.patch.object(process_utils.sys, "platform", "darwin"), \
                mock.patch.object(process_utils.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 1, "", "Unable to find application")):
            with self.assertRaises(OSError):
                process_utils.open_in_live(self.set_path)


if __name__ == "__main__":
    unittest.main()
