"""US-8 — Update an existing export incrementally (docs/user-stories.md)."""
import base64
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

import evernote_export

NOTEBOOKS = [
    {"notebookId": "nb1", "label": "Notebook", "stack": "Stack"},
    {"notebookId": "nb2", "label": "Other", "stack": None},
]


class ServerMCP:
    """Fake MCP server whose notes are configured per test via ServerMCP.notes."""

    notes = {}            # noteId -> full get_note payload (active, listed)
    trashed = {}          # noteId -> payload of a note in the trash (not listed)
    unlisted = {}         # noteId -> active note the listing fails to return
    empty_responses = {}  # notebookId -> how many more times search returns []
    unreadable = set()    # listed noteIds for which get_note returns null
    instances = []

    def __init__(self, token):
        self.calls = []
        ServerMCP.instances.append(self)

    def initialize(self):
        return {}

    def call(self, name, arguments):
        self.calls.append((name, arguments))
        if name == evernote_export.T_NOTEBOOKS:
            return {"hits": NOTEBOOKS}
        if name == evernote_export.T_TAGS:
            return {"hits": []}
        if name == evernote_export.T_NOTES:
            m = re.search(r'nbGuid:"([^"]+)"', arguments["query"])
            if not m:   # account-wide count query ("" or intrash:true)
                pool = self.trashed if "intrash" in arguments["query"] else self.notes
                return {"hits": [], "totalResultCount": len(pool)}
            nb = m.group(1)
            if self.empty_responses.get(nb, 0) > 0:
                self.empty_responses[nb] -= 1
                return {"hits": [], "isLastPage": True, "totalResultCount": 0}
            hits = [{"noteId": n["id"], "title": n["title"], "snippet": "snip " + n["title"],
                     "createdAt": n["createdAt"], "updatedAt": n["updatedAt"],
                     "notebookId": n["notebookId"]}
                    for n in self.notes.values() if n["notebookId"] == nb]
            return {"hits": hits[arguments.get("startIndex", 0):],
                    "isLastPage": True, "totalResultCount": len(hits)}
        if name == evernote_export.T_NOTE:
            nid = arguments["noteId"]
            if nid in self.unreadable:
                return None
            for pool in (self.notes, self.trashed, self.unlisted):
                if nid in pool:
                    return dict(pool[nid])
            raise SystemExit(f"get_note failed for {nid}")
        if name == "get_attachment":
            return {"uri": "attachment://x"}
        raise AssertionError(name)

    def read_resource(self, uri):
        return [{"blob": base64.b64encode(b"bytes").decode("ascii")}]

    @classmethod
    def fetched(cls):
        return [a["noteId"] for m in cls.instances for (n, a) in m.calls
                if n == evernote_export.T_NOTE]


def server_note(nid, title, updated, nb="nb1", resources=None):
    return {"id": nid, "title": title, "content": "body",
            "createdAt": "2024-01-01T00:00:00.000Z", "updatedAt": updated,
            "notebookId": nb, "tags": [], "resources": resources or [],
            "active": True, "deleted": None}


def trashed_note(nid, title):
    n = server_note(nid, title, "2024-01-01T00:00:00Z")
    n.update(active=False, deleted="2024-07-01T00:00:00.000Z")
    return n


def write_local(out, folder, nid, title, updated, nb="nb1", attachments=False,
                stub=False):
    """Write an already-exported note the way an earlier export left it
    (sidecars from the live server use `updated`, not `updatedAt`). A `stub`
    mimics the hand-made placeholder for an unreadable note: no notebookId."""
    d = os.path.join(out, *folder)
    os.makedirs(d, exist_ok=True)
    base = f"{title}-{nid[:8]}"
    side = {"id": nid, "title": title, "updated": updated, "notebookId": nb,
            "content": "old"}
    if stub:
        side = {"id": nid, "title": title, "updatedAt": updated,
                "content": "unavailable", "_unreadable": True}
    with open(os.path.join(d, base + ".json"), "w", encoding="utf-8") as f:
        json.dump(side, f)
    with open(os.path.join(d, base + ".enex"), "w", encoding="utf-8") as f:
        f.write("<en-export/>")
    if attachments:
        a = os.path.join(d, base + "_attachments")
        os.makedirs(a, exist_ok=True)
        with open(os.path.join(a, "deadbeef_old.bin"), "wb") as f:
            f.write(b"old")
    with open(os.path.join(out, "_manifest", "_done.txt"), "a", encoding="utf-8") as f:
        f.write(nid + "\n")
    return os.path.join(d, base)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self._tmp.name, "export")
        os.makedirs(os.path.join(self.out, "_manifest"))
        ServerMCP.notes = {}
        ServerMCP.trashed = {}
        ServerMCP.unlisted = {}
        ServerMCP.empty_responses = {}
        ServerMCP.unreadable = set()
        ServerMCP.instances = []
        self.sleeps = []

    def tearDown(self):
        self._tmp.cleanup()

    def _patches(self):
        return [mock.patch.object(evernote_export, "get_output_dir", return_value=self.out),
                mock.patch.object(evernote_export, "MCP", ServerMCP),
                mock.patch.object(evernote_export, "get_access_token", return_value="t"),
                mock.patch.object(evernote_export, "WITH_ATTACHMENTS", True),
                mock.patch.object(evernote_export.time, "sleep", side_effect=self.sleeps.append)]

    def _run(self, fn, **kw):
        ps = self._patches()
        for p in ps:
            p.start()
        try:
            fn(**kw)
        finally:
            for p in reversed(ps):
                p.stop()

    def run_update(self, prune=False):
        self._run(evernote_export.do_update, prune=prune)

    def run_update_capture(self, prune=False):
        with mock.patch("sys.stdout") as out:
            self.run_update(prune=prune)
        return "".join(str(c.args[0]) for c in out.write.call_args_list)

    def searches(self, nb):
        return [a for m in ServerMCP.instances for (n, a) in m.calls
                if n == evernote_export.T_NOTES and f'"{nb}"' in a["query"]]

    def path(self, *parts):
        return os.path.join(self.out, *parts)

    def test_fetches_only_new_and_changed_notes(self):
        ServerMCP.notes = {
            "same0000": server_note("same0000", "Same", "2024-01-01T00:00:00.000Z"),
            "edit0000": server_note("edit0000", "Edited", "2024-06-01T00:00:00.000Z"),
            "new00000": server_note("new00000", "New", "2024-06-02T00:00:00.000Z"),
        }
        write_local(self.out, ["Stack", "Notebook"], "same0000", "Same", "2024-01-01T00:00:00.000Z")
        write_local(self.out, ["Stack", "Notebook"], "edit0000", "Edited", "2024-01-01T00:00:00.000Z")

        self.run_update()

        self.assertCountEqual(ServerMCP.fetched(), ["edit0000", "new00000"])
        with open(self.path("Stack", "Notebook", "Edited-edit0000.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["content"], "body")
        self.assertTrue(os.path.exists(self.path("Stack", "Notebook", "New-new00000.enex")))

    def test_timestamps_compare_to_the_second(self):
        ServerMCP.notes = {"same0000": server_note("same0000", "Same", "2024-01-01T00:00:00Z")}
        write_local(self.out, ["Stack", "Notebook"], "same0000", "Same", "2024-01-01T00:00:00.000Z")

        self.run_update()

        self.assertEqual(ServerMCP.fetched(), [])

    def test_moved_note_is_refetched_and_old_copy_removed(self):
        ServerMCP.notes = {"move0000": server_note("move0000", "Moved", "2024-01-01T00:00:00Z", nb="nb2")}
        old = write_local(self.out, ["Stack", "Notebook"], "move0000", "Moved",
                          "2024-01-01T00:00:00Z", nb="nb1", attachments=True)

        self.run_update()

        self.assertEqual(ServerMCP.fetched(), ["move0000"])
        self.assertFalse(os.path.exists(old + ".json"))
        self.assertFalse(os.path.exists(old + ".enex"))
        self.assertFalse(os.path.exists(old + "_attachments"))
        self.assertTrue(os.path.exists(self.path("_no_stack", "Other", "Moved-move0000.json")))

    def test_renamed_note_leaves_no_stale_duplicate(self):
        ServerMCP.notes = {"ren00000": server_note(
            "ren00000", "New title", "2024-06-01T00:00:00Z",
            resources=[{"name": "a.bin", "hash": "0123456789ab"}])}
        old = write_local(self.out, ["Stack", "Notebook"], "ren00000", "Old title",
                          "2024-01-01T00:00:00Z", attachments=True)

        self.run_update()

        self.assertFalse(os.path.exists(old + ".json"))
        self.assertFalse(os.path.exists(old + "_attachments"))
        new = self.path("Stack", "Notebook", "New title-ren00000")
        self.assertTrue(os.path.exists(new + ".json"))
        self.assertTrue(os.path.exists(os.path.join(new + "_attachments", "01234567_a.bin")))

    def test_deleted_notes_are_reported_but_kept_without_prune(self):
        ServerMCP.trashed = {"gone0000": trashed_note("gone0000", "Gone")}
        gone = write_local(self.out, ["Stack", "Notebook"], "gone0000", "Gone", "2024-01-01T00:00:00Z")
        printed = self.run_update_capture()
        self.assertIn("Gone", printed)
        self.assertTrue(os.path.exists(gone + ".json"))

    def test_prune_removes_deleted_notes(self):
        ServerMCP.trashed = {"gone0000": trashed_note("gone0000", "Gone")}
        gone = write_local(self.out, ["Stack", "Notebook"], "gone0000", "Gone",
                           "2024-01-01T00:00:00Z", attachments=True)

        self.run_update(prune=True)

        self.assertFalse(os.path.exists(gone + ".json"))
        self.assertFalse(os.path.exists(gone + ".enex"))
        self.assertFalse(os.path.exists(gone + "_attachments"))
        with open(self.path("_manifest", "_done.txt"), encoding="utf-8") as f:
            self.assertNotIn("gone0000", f.read())

    def test_ignores_cached_index_and_rewrites_it(self):
        with open(self.path("_manifest", "notes-index.json"), "w", encoding="utf-8") as f:
            json.dump([], f)
        ServerMCP.notes = {"new00000": server_note("new00000", "New", "2024-06-02T00:00:00Z")}

        self.run_update()

        self.assertEqual(ServerMCP.fetched(), ["new00000"])
        with open(self.path("_manifest", "notes-index.json"), encoding="utf-8") as f:
            self.assertEqual([n["noteId"] for n in json.load(f)], ["new00000"])

    def test_empty_output_dir_behaves_like_full_export(self):
        ServerMCP.notes = {
            "a0000000": server_note("a0000000", "A", "2024-01-01T00:00:00Z"),
            "b0000000": server_note("b0000000", "B", "2024-01-01T00:00:00Z", nb="nb2"),
        }

        self.run_update()

        self.assertCountEqual(ServerMCP.fetched(), ["a0000000", "b0000000"])
        self.assertTrue(os.path.exists(self.path("_manifest", "tag-hierarchy.json")))

    # --- US-9: never mistake a flaky listing for deleted notes -----------------

    def test_empty_listing_is_retried_before_accepting(self):
        ServerMCP.notes = {"a0000000": server_note("a0000000", "A", "2024-01-01T00:00:00Z")}
        ServerMCP.empty_responses = {"nb1": 2}

        self._run(evernote_export.do_export)

        self.assertEqual(ServerMCP.fetched(), ["a0000000"])
        self.assertTrue(self.sleeps, "expected a pause between retries")

    def test_truly_empty_notebook_has_bounded_retries(self):
        self._run(evernote_export.do_export)

        self.assertEqual(len(self.searches("nb2")), 1 + evernote_export.ENUM_EMPTY_RETRIES)

    def test_unlisted_but_active_note_is_never_pruned(self):
        ServerMCP.unlisted = {"live0000": server_note("live0000", "Live", "2024-01-01T00:00:00Z")}
        live = write_local(self.out, ["Stack", "Notebook"], "live0000", "Live", "2024-01-01T00:00:00Z")

        printed = self.run_update_capture(prune=True)

        self.assertTrue(os.path.exists(live + ".json"))
        self.assertNotIn("Live", printed.split("Exporting")[0].split("deleted from the account.")[1])
        with open(self.path("_manifest", "notes-index.json"), encoding="utf-8") as f:
            self.assertIn("live0000", [n["noteId"] for n in json.load(f)])
        with open(self.path("_manifest", "_done.txt"), encoding="utf-8") as f:
            self.assertIn("live0000", f.read())

    def test_unlisted_changed_note_is_refetched(self):
        ServerMCP.unlisted = {"live0000": server_note("live0000", "Live", "2024-06-01T00:00:00Z")}
        live = write_local(self.out, ["Stack", "Notebook"], "live0000", "Live", "2024-01-01T00:00:00Z")

        self.run_update()

        with open(live + ".json", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["content"], "body")

    def test_unconfirmed_deletion_is_kept_even_with_prune(self):
        gone = write_local(self.out, ["Stack", "Notebook"], "unkn0000", "Unknown", "2024-01-01T00:00:00Z")

        printed = self.run_update_capture(prune=True)

        self.assertTrue(os.path.exists(gone + ".json"))
        self.assertIn("unconfirmed", printed)

    # --- US-12: notes the server cannot return --------------------------------

    def read_json(self, *parts):
        with open(self.path(*parts), encoding="utf-8") as f:
            return json.load(f)

    def test_unreadable_note_gets_a_stub_not_a_failure(self):
        ServerMCP.notes = {"bad00000": server_note("bad00000", "Bad", "2024-01-01T00:00:00Z")}
        ServerMCP.unreadable = {"bad00000"}

        printed = self.run_update_capture()

        stub = self.read_json("Stack", "Notebook", "Bad-bad00000.json")
        self.assertTrue(stub["_unreadable"])
        self.assertEqual(stub["notebookId"], "nb1")
        self.assertEqual(stub["updatedAt"], "2024-01-01T00:00:00Z")
        self.assertIn("snip Bad", stub["content"])
        self.assertTrue(os.path.exists(self.path("Stack", "Notebook", "Bad-bad00000.enex")))
        self.assertEqual([u["noteId"] for u in self.read_json("_manifest", "unreadable-notes.json")],
                         ["bad00000"])
        with open(self.path("_manifest", "_done.txt"), encoding="utf-8") as f:
            self.assertIn("bad00000", f.read())
        self.assertIn("Failed=0", printed)
        self.assertIn("Unreadable=1", printed)

    def test_unreadable_list_is_not_duplicated(self):
        ServerMCP.notes = {"bad00000": server_note("bad00000", "Bad", "2024-01-01T00:00:00Z")}
        ServerMCP.unreadable = {"bad00000"}
        with open(self.path("_manifest", "unreadable-notes.json"), "w", encoding="utf-8") as f:
            json.dump([{"noteId": "bad00000", "title": "Bad"}], f)

        self.run_update()

        self.assertEqual(len(self.read_json("_manifest", "unreadable-notes.json")), 1)

    def test_known_stub_is_left_alone(self):
        ServerMCP.notes = {"bad00000": server_note("bad00000", "Bad", "2024-01-01T00:00:00Z")}
        ServerMCP.unreadable = {"bad00000"}
        write_local(self.out, ["Stack", "Notebook"], "bad00000", "Bad",
                    "2024-01-01T00:00:00.000Z", stub=True)

        printed = self.run_update_capture()

        self.assertEqual(ServerMCP.fetched(), [])
        self.assertIn("1 known-unreadable", printed)

    def test_stub_is_retried_when_note_changes_and_replaced_if_readable(self):
        ServerMCP.notes = {"bad00000": server_note("bad00000", "Bad", "2024-06-01T00:00:00Z")}
        write_local(self.out, ["Stack", "Notebook"], "bad00000", "Bad",
                    "2024-01-01T00:00:00Z", stub=True)

        self.run_update()

        note = self.read_json("Stack", "Notebook", "Bad-bad00000.json")
        self.assertEqual(note["content"], "body")
        self.assertNotIn("_unreadable", note)

    def test_export_also_writes_stub(self):
        ServerMCP.notes = {"bad00000": server_note("bad00000", "Bad", "2024-01-01T00:00:00Z")}
        ServerMCP.unreadable = {"bad00000"}

        self._run(evernote_export.do_export)

        self.assertTrue(self.read_json("Stack", "Notebook", "Bad-bad00000.json")["_unreadable"])

    def test_main_dispatches_update_with_prune(self):
        with mock.patch.object(evernote_export, "do_update") as upd, \
             mock.patch.object(sys, "argv", ["evernote_export.py", "update", "--prune"]):
            evernote_export.main()
        upd.assert_called_once_with(prune=True)


if __name__ == "__main__":
    unittest.main()
