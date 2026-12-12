"""US-13 — Repair and verify see the export the way export does (docs/user-stories.md)."""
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


class ToolsAgreeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = os.path.join(self._tmp.name, "export")
        os.makedirs(os.path.join(self.out, "_manifest"))
        ServerMCP.notes, ServerMCP.trashed, ServerMCP.unlisted = {}, {}, {}
        ServerMCP.empty_responses, ServerMCP.unreadable, ServerMCP.instances = {}, set(), []
        # Only the environment points at the export: no module constants patched.
        for p in (mock.patch.dict(os.environ, {"EVERNOTE_EXPORT_DIR": self.out}),
                  mock.patch.object(evernote_export.time, "sleep"),
                  mock.patch.object(evernote_export, "MCP", ServerMCP),
                  mock.patch.object(evernote_export, "get_access_token", return_value="t")):
            p.start()
            self.addCleanup(p.stop)
        self.manifest("notebooks.json", NOTEBOOKS)
        self.manifest("tags.json", [])
        self.manifest("tag-hierarchy.json", {"flat": {}})

    def manifest(self, name, obj):
        with open(os.path.join(self.out, "_manifest", name), "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def local_note(self):
        """One exported note, plus a .json attachment and a corrupt sidecar."""
        note = server_note("a0000000", "A", "2024-01-01T00:00:00Z")
        note["created"] = note["createdAt"]
        d = os.path.join(self.out, "Stack", "Notebook")
        os.makedirs(os.path.join(d, "A-a0000000_attachments"))
        with open(os.path.join(d, "A-a0000000.json"), "w", encoding="utf-8") as f:
            json.dump(note, f)
        with open(os.path.join(d, "A-a0000000.enex"), "w", encoding="utf-8") as f:
            f.write("<en-export><note><title>A</title></note></en-export>")
        with open(os.path.join(d, "A-a0000000_attachments", "abcd1234_data.json"),
                  "w", encoding="utf-8") as f:
            json.dump([1, 2, 3], f)      # an attachment, not a note
        with open(os.path.join(d, "Broken-b0000000.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.manifest("notes-index.json", [{"noteId": "a0000000", "title": "A"}])
        return note

    def test_verify_uses_env_dir_and_skips_attachments_and_corrupt_json(self):
        self.local_note()
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["verify_export.py"]), redirect_stdout(out):
            verify_export.main()
        self.assertIn("index=1 notes  |  on disk: 1 json", out.getvalue())
        self.assertIn("indexed but missing on disk : 0", out.getvalue())

    def test_repair_uses_env_dir_and_skips_attachments_and_corrupt_json(self):
        ServerMCP.notes = {"a0000000": self.local_note(),
                           "miss0000": server_note("miss0000", "Missing",
                                                   "2024-01-01T00:00:00Z")}
        with redirect_stdout(io.StringIO()):
            repair_missing.main()
        self.assertTrue(os.path.exists(
            os.path.join(self.out, "Stack", "Notebook", "Missing-miss0000.json")))
        self.assertEqual(ServerMCP.fetched(), ["miss0000"])

    def test_repair_writes_stub_for_unreadable_note(self):
        ServerMCP.notes = {"miss0000": server_note("miss0000", "Missing",
                                                   "2024-01-01T00:00:00Z")}
        ServerMCP.unreadable = {"miss0000"}
        with redirect_stdout(io.StringIO()):
            repair_missing.main()
        with open(os.path.join(self.out, "Stack", "Notebook", "Missing-miss0000.json"),
                  encoding="utf-8") as f:
            stub = json.load(f)
        self.assertTrue(stub["_unreadable"])
        self.assertEqual(stub["notebookId"], "nb1")
        with open(os.path.join(self.out, evernote_export.UNREADABLE_FILE),
                  encoding="utf-8") as f:
            self.assertEqual([e["noteId"] for e in json.load(f)], ["miss0000"])


if __name__ == "__main__":
    unittest.main()
