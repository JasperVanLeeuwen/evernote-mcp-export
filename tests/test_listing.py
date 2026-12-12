"""US-11 — Every tool sees the same, reliable listing (docs/user-stories.md)."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import evernote_export
import repair_missing
import verify_export
from tests.test_update import NOTEBOOKS, ServerMCP, server_note


class ListingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self._tmp.name, "export")
        os.makedirs(os.path.join(self.out, "_manifest"))
        ServerMCP.notes = {}
        ServerMCP.trashed = {}
        ServerMCP.unlisted = {}
        ServerMCP.empty_responses = {}
        ServerMCP.instances = []
        p = mock.patch.object(evernote_export.time, "sleep")
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def write_manifest(self, name, obj):
        with open(os.path.join(self.out, "_manifest", name), "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def test_list_notes_retries_empty_notebook(self):
        ServerMCP.notes = {"a0000000": server_note("a0000000", "A", "2024-01-01T00:00:00Z")}
        ServerMCP.empty_responses = {"nb1": 2}

        with redirect_stdout(io.StringIO()):
            index = evernote_export.list_notes(ServerMCP("t"), NOTEBOOKS)

        self.assertEqual([(n["noteId"], n["notebookId"]) for n in index], [("a0000000", "nb1")])

    def test_count_notes_retries_zero(self):
        ServerMCP.notes = {"a0000000": server_note("a0000000", "A", "2024-01-01T00:00:00Z")}
        ServerMCP.empty_responses = {"nb1": 1}

        self.assertEqual(evernote_export.count_notes(ServerMCP("t"), 'nbGuid:"nb1"'), 1)

    def test_repair_finds_note_in_flaky_notebook(self):
        ServerMCP.notes = {"miss0000": server_note("miss0000", "Missing", "2024-01-01T00:00:00Z")}
        ServerMCP.empty_responses = {"nb1": 2}
        self.write_manifest("notebooks.json", NOTEBOOKS)

        with mock.patch.object(evernote_export, "OUT_DIR", self.out), \
             mock.patch.object(evernote_export, "get_output_dir", return_value=self.out), \
             mock.patch.object(evernote_export, "MCP", ServerMCP), \
             mock.patch.object(evernote_export, "get_access_token", return_value="t"), \
             redirect_stdout(io.StringIO()):
            repair_missing.main()

        self.assertTrue(os.path.exists(
            os.path.join(self.out, "Stack", "Notebook", "Missing-miss0000.json")))

    def test_verify_reports_no_false_mismatch_on_flaky_count(self):
        note = server_note("a0000000", "A", "2024-01-01T00:00:00Z")
        note["created"] = note["createdAt"]
        ServerMCP.notes = {"a0000000": note}
        ServerMCP.empty_responses = {"nb1": 1}
        self.write_manifest("notes-index.json", [{"noteId": "a0000000", "title": "A"}])
        self.write_manifest("notebooks.json", NOTEBOOKS)
        self.write_manifest("tags.json", [])
        self.write_manifest("tag-hierarchy.json", {"flat": {}})
        d = os.path.join(self.out, "Stack", "Notebook")
        os.makedirs(d)
        with open(os.path.join(d, "A-a0000000.json"), "w", encoding="utf-8") as f:
            json.dump(note, f)
        with open(os.path.join(d, "A-a0000000.enex"), "w", encoding="utf-8") as f:
            f.write("<en-export><note><title>A</title></note></en-export>")

        out = io.StringIO()
        with mock.patch.object(verify_export, "OUT", self.out), \
             mock.patch.object(verify_export, "MAN", os.path.join(self.out, "_manifest")), \
             mock.patch.object(evernote_export, "MCP", ServerMCP), \
             mock.patch.object(evernote_export, "get_access_token", return_value="t"), \
             mock.patch.object(sys, "argv", ["verify_export.py", "--server"]), \
             redirect_stdout(out):
            verify_export.main()

        self.assertIn("per-notebook mismatches: 0/", out.getvalue())


if __name__ == "__main__":
    unittest.main()
