"""US-10 — Download attachments from signed links (docs/user-stories.md)."""
import base64
import hashlib
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import evernote_export

BYTES = b"%PDF-1.4 fake pdf bytes"
HASH = hashlib.md5(BYTES).hexdigest()
SIGNED = "https://storage.example/bucket/obj?X-Goog-Signature=SECRETSIG"


class AttachmentMCP:
    """get_attachment returns whatever `response` says; records calls."""

    def __init__(self, response, *later):
        self.responses = [response, *later]   # last one repeats
        self.calls = []

    def call(self, name, arguments):
        assert name == "get_attachment", name
        self.calls.append(arguments)
        return self.responses[min(len(self.calls), len(self.responses)) - 1]

    def read_resource(self, uri):
        return [{"blob": base64.b64encode(BYTES).decode("ascii")}]


def note(h=HASH):
    return {"id": "note-1", "resources": [{"name": "doc.pdf", "hash": h}]}


class AttachmentDownloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = self._tmp.name
        self.saved_path = os.path.join(self.folder, "base_attachments", f"{HASH[:8]}_doc.pdf")

    def tearDown(self):
        self._tmp.cleanup()

    def download(self, mcp, http_result=(200, {}, BYTES), n=None):
        http = mock.Mock(return_value=http_result)
        out = io.StringIO()
        self.sleeps = []
        with mock.patch.object(evernote_export, "_http", http), \
             mock.patch.object(evernote_export.time, "sleep", side_effect=self.sleeps.append), \
             redirect_stdout(out):
            saved = evernote_export._download_attachments(mcp, n or note(), self.folder, "base")
        return saved, http, out.getvalue()

    def test_download_url_is_fetched_without_auth_and_saved(self):
        saved, http, _ = self.download(AttachmentMCP({"downloadUrl": SIGNED}))

        self.assertEqual(saved, 1)
        with open(self.saved_path, "rb") as f:
            self.assertEqual(f.read(), BYTES)
        method, url = http.call_args.args[:2]
        self.assertEqual((method, url), ("GET", SIGNED))
        headers = http.call_args.kwargs.get("headers") or {}
        self.assertNotIn("authorization", {k.lower() for k in headers})

    def test_resource_uri_still_supported(self):
        saved, http, _ = self.download(AttachmentMCP({"uri": "attachment://1"}))

        self.assertEqual(saved, 1)
        self.assertTrue(os.path.exists(self.saved_path))
        http.assert_not_called()

    def test_hash_mismatch_is_not_saved_and_reported(self):
        saved, _, printed = self.download(AttachmentMCP({"downloadUrl": SIGNED}),
                                          http_result=(200, {}, b"corrupted"))

        self.assertEqual(saved, 0)
        self.assertFalse(os.path.exists(self.saved_path))
        self.assertIn(HASH[:8], printed)
        self.assertIn("mismatch", printed)

    def test_http_error_is_retried_with_fresh_link_and_reported(self):
        mcp = AttachmentMCP({"downloadUrl": SIGNED})
        saved, http, printed = self.download(mcp, http_result=(403, {}, b"expired"))

        tries = 1 + evernote_export.ATTACH_RETRIES
        self.assertEqual(saved, 0)
        self.assertEqual(len(mcp.calls), tries, "each retry asks for a fresh link")
        self.assertEqual(http.call_count, tries)
        self.assertEqual(len(self.sleeps), tries - 1)
        self.assertIn("note-1", printed)
        self.assertIn("403", printed)
        self.assertNotIn("SECRETSIG", printed)

    def test_no_link_at_all_is_reported(self):
        saved, _, printed = self.download(AttachmentMCP({"something": "else"}))

        self.assertEqual(saved, 0)
        self.assertIn(HASH[:8], printed)
        self.assertIn("no download link", printed)

    def test_server_error_message_is_retried_then_succeeds(self):
        mcp = AttachmentMCP("Error: temporarily unavailable", {"downloadUrl": SIGNED})

        saved, _, printed = self.download(mcp)

        self.assertEqual(saved, 1)
        self.assertEqual(len(mcp.calls), 2)
        self.assertEqual(printed, "")

    def test_persistent_server_error_message_is_in_the_reason(self):
        saved, _, printed = self.download(AttachmentMCP("Error: temporarily unavailable"))

        self.assertEqual(saved, 0)
        self.assertIn("temporarily unavailable", printed)

    def test_hash_mismatch_is_not_retried(self):
        mcp = AttachmentMCP({"downloadUrl": SIGNED})
        self.download(mcp, http_result=(200, {}, b"corrupted"))

        self.assertEqual(len(mcp.calls), 1)


if __name__ == "__main__":
    unittest.main()
