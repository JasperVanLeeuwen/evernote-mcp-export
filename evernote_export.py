#!/usr/bin/env python3
"""
Evernote export via the official Evernote MCP server (https://mcp.evernote.com/mcp).

Standalone, stdlib-only. Implements the MCP OAuth 2.1 flow the server advertises:
  - Dynamic Client Registration  (no manual API key / waitlist needed)
  - Authorization Code + PKCE (S256), public client (no client secret)
  - Streamable HTTP transport for JSON-RPC

Usage (Python 3.10+):
  python evernote_export.py login     # one-time: opens browser, stores token
  python evernote_export.py tools     # discovery: list the server's tools + schemas
  python evernote_export.py export    # export all notes + notebook/tag metadata (resumable)
  python evernote_export.py update    # fetch only new/changed notes into an existing export
                                      #   (--prune also removes notes deleted in Evernote)
  python evernote_export.py cleanup   # delete everything under the output directory
  --no-attachments                    # (export/update) skip downloading attachment bytes

Output goes to ./evernote-export/ (override with EVERNOTE_EXPORT_DIR):
  _manifest/notebooks.json            full notebook list (incl. stacks)
  _manifest/tags.json                 flat tag list as returned by the server
  _manifest/tag-hierarchy.json        tag tree rebuilt from parentId edges on notes
  _manifest/notes-index.json          every note's id/title/notebook/updatedAt
  _manifest/unreadable-notes.json     notes get_note cannot return (kept as stubs)
  <stack>/<notebook>/<title>-<id>.enex                       one valid ENEX per note
  <stack>/<notebook>/<title>-<id>.json                       lossless metadata sidecar
  <stack>/<notebook>/<title>-<id>_attachments/<hash8>_<name> attachment bytes

ENEX flattens tags; the hierarchy lives in tag-hierarchy.json. Tool names are the
FIELD MAPPING constants below: if the server's API changes, run `tools` and adjust
them. See README.md ("How it works") for the design notes.
"""

import base64
import hashlib
import http.client
import http.server
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
MCP_URL        = "https://mcp.evernote.com/mcp"
RESOURCE       = "https://mcp.evernote.com"
PRM_URL        = "https://mcp.evernote.com/.well-known/oauth-protected-resource"
CALLBACK_PORT  = 8765
REDIRECT_URI   = f"http://localhost:{CALLBACK_PORT}/callback"
SCOPE          = "read"
PROTOCOL_VER   = "2025-06-18"
DEFAULT_TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".evernote-mcp-token.json")
DEFAULT_OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "evernote-export")
CLIENT_NAME    = "evernote-export-script"


def get_token_file():
    return os.environ.get("EVERNOTE_MCP_TOKEN_FILE", DEFAULT_TOKEN_FILE)


def get_output_dir():
    return os.environ.get("EVERNOTE_EXPORT_DIR", DEFAULT_OUTPUT_DIR)


# URLError, ConnectionError and TimeoutError are all OSErrors.
NET_ERRORS = (OSError, http.client.HTTPException)

# Rate limiting: throttle outbound MCP requests and back off on 429/5xx.
RATE_LIMIT_RPS = 4                      # max requests/second to the server
MIN_INTERVAL   = 1.0 / RATE_LIMIT_RPS   # min seconds between requests
MAX_RETRIES    = 5                      # retries on 429 / 502 / 503 / 504
HTTP_TIMEOUT   = 20                     # per-request timeout (s); short so hiccups recover fast
WITH_ATTACHMENTS = True                 # download attachment bytes (toggle: --no-attachments)
ENUM_EMPTY_RETRIES = 3                  # re-queries of an empty notebook page before accepting it
ENUM_RETRY_DELAY = 2.0                  # seconds; pause grows per retry (2, 4, 6)
ATTACH_RETRIES = 3                      # extra tries per attachment, each with a fresh link
ATTACH_RETRY_DELAY = 2.0                # seconds; pause grows per retry (2, 4, 6)
DONE_FILE      = "_manifest/_done.txt"        # ledger of completed note ids (restart)
TAGNODES_FILE  = "_manifest/_tag_nodes.json"  # persisted tag graph (restart)

# ---------------------------------------------------------------------------
# Tiny HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------
def _http(method, url, *, headers=None, data=None, form=None, json_body=None):
    h = dict(headers or {})
    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode()
        h.setdefault("Content-Type", "application/json")
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
        h.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif data is not None:
        body = data
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=HTTP_TIMEOUT)
        return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def _get_json(url):
    status, _, body = _http("GET", url)
    if status != 200:
        raise SystemExit(f"GET {url} -> {status}: {_safe_body(body)[:300]!r}")
    return json.loads(body)


# ---------------------------------------------------------------------------
# OAuth: discovery -> DCR -> PKCE authorization-code -> token
# ---------------------------------------------------------------------------
def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def redact_sensitive_text(text):
    if not text:
        return ""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    pattern = re.compile(
        r"(?i)\b(access_token|refresh_token|token|code_verifier|client_secret|code)\b\s*[:=]\s*([^\s,;]+)"
    )
    return pattern.sub(lambda m: f"{m.group(1)}=<redacted>", text)


def _safe_body(body, maxlen=400):
    if body is None:
        return ""
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode("utf-8", "replace")
    return redact_sensitive_text(body)[:maxlen]


def _write_json_file(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    if os.name != "nt":
        os.chmod(path, 0o600)


def discover_auth_server():
    prm = _get_json(PRM_URL)
    as_url = prm["authorization_servers"][0]
    # Try RFC 8414 path, then OIDC.
    for suffix in (".well-known/oauth-authorization-server", ".well-known/openid-configuration"):
        try:
            return _get_json(as_url.rstrip("/") + "/" + suffix)
        except SystemExit:
            continue
    raise SystemExit("Could not fetch authorization server metadata")


def register_client(meta):
    body = {
        "client_name": CLIENT_NAME,
        "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": SCOPE,
    }
    status, _, resp = _http("POST", meta["registration_endpoint"], json_body=body)
    if status not in (200, 201):
        raise SystemExit(f"Dynamic client registration failed {status}: {_safe_body(resp)[:400]!r}")
    return json.loads(resp)["client_id"]


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    captured = {}

    def do_GET(self):
        q = urllib.parse.urlparse(self.path).query
        params = dict(urllib.parse.parse_qsl(q))
        _CallbackHandler.captured.update(params)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<h2>Evernote auth complete.</h2>You can close this tab.")

    def log_message(self, *a):
        pass


def do_login():
    meta = discover_auth_server()
    client_id = register_client(meta)

    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(16)

    authorize = meta["authorization_endpoint"] + "?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })

    server = http.server.HTTPServer(("localhost", CALLBACK_PORT), _CallbackHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    print("Opening browser for Evernote login...")
    print("If it doesn't open, visit:\n" + authorize)
    webbrowser.open(authorize)

    while "code" not in _CallbackHandler.captured and "error" not in _CallbackHandler.captured:
        time.sleep(0.3)
    server.shutdown()
    cap = _CallbackHandler.captured
    if cap.get("error"):
        raise SystemExit(f"Authorization error: {cap}")
    if cap.get("state") != state:
        raise SystemExit("State mismatch -- aborting (possible CSRF).")

    status, _, resp = _http("POST", meta["token_endpoint"], form={
        "grant_type": "authorization_code",
        "code": cap["code"],
        "redirect_uri": REDIRECT_URI,
        "client_id": client_id,
        "code_verifier": verifier,
    })
    if status != 200:
        raise SystemExit(f"Token exchange failed {status}: {_safe_body(resp)[:400]!r}")
    tok = json.loads(resp)
    tok["client_id"] = client_id
    tok["token_endpoint"] = meta["token_endpoint"]
    tok["expires_at"] = time.time() + tok.get("expires_in", 3600) - 60
    token_path = get_token_file()
    _write_json_file(token_path, tok)
    print(f"Logged in. Token cached at {token_path}")


def get_access_token():
    token_path = get_token_file()
    if not os.path.exists(token_path):
        raise SystemExit("Not logged in. Run:  python evernote_export.py login")
    with open(token_path, encoding="utf-8") as f:
        tok = json.load(f)
    if time.time() < tok.get("expires_at", 0):
        return tok["access_token"]
    return _refresh_token(tok)


def _refresh_token(tok):
    if "refresh_token" not in tok:
        raise SystemExit("Token expired and no refresh_token. Run `login` again.")
    status, _, resp = _http("POST", tok["token_endpoint"], form={
        "grant_type": "refresh_token",
        "refresh_token": tok["refresh_token"],
        "client_id": tok["client_id"],
        "scope": SCOPE,
    })
    if status != 200:
        raise SystemExit(f"Refresh failed {status}: {_safe_body(resp)[:300]!r}. Run `login` again.")
    new = json.loads(resp)
    tok.update(new)  # picks up rotated refresh_token if the server rotates it
    tok["expires_at"] = time.time() + new.get("expires_in", 3600) - 60
    token_path = get_token_file()
    _write_json_file(token_path, tok)
    return tok["access_token"]


def refresh_access_token():
    """Force a refresh from the cached token file; returns a new access token."""
    with open(get_token_file(), encoding="utf-8") as f:
        tok = json.load(f)
    return _refresh_token(tok)


# ---------------------------------------------------------------------------
# MCP client over Streamable HTTP
# ---------------------------------------------------------------------------
class MCP:
    def __init__(self, token):
        self.token = token
        self.session_id = None
        self._id = 0
        self._last = 0.0  # timestamp of last request, for throttling

    def _headers(self):
        h = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VER,
        }
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    @staticmethod
    def _parse(headers, body):
        ctype = headers.get("content-type", "")
        text = body.decode("utf-8", "replace")
        if "text/event-stream" in ctype or text.lstrip().startswith(("event:", "data:", ":")):
            # take the last `data:` JSON payload that carries a result/error
            payload = None
            for line in text.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    try:
                        payload = json.loads(chunk)
                    except json.JSONDecodeError:
                        pass
            return payload
        return json.loads(text) if text.strip() else None

    def _send(self, msg):
        """POST with client-side throttle + backoff on rate-limit / transient errors."""
        status = headers = body = None
        for attempt in range(MAX_RETRIES + 1):
            wait = MIN_INTERVAL - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            try:
                status, headers, body = _http("POST", MCP_URL,
                                              headers=self._headers(), json_body=msg)
            except NET_ERRORS as e:
                self._last = time.time()
                if attempt < MAX_RETRIES:
                    delay = (2 ** attempt) * 0.5
                    print(f"  [net error {type(e).__name__}] backing off {delay:.1f}s "
                          f"(attempt {attempt + 1}/{MAX_RETRIES})")
                    time.sleep(delay)
                    continue
                raise SystemExit(f"network error after {MAX_RETRIES} retries: {e}")
            self._last = time.time()
            if status == 401 and b"expired" in (body or b"") and attempt < MAX_RETRIES:
                print("  [token expired] refreshing access token...")
                self.token = refresh_access_token()
                continue  # retry immediately with the fresh token
            if status in (429, 502, 503, 504) and attempt < MAX_RETRIES:
                ra = headers.get("retry-after")
                try:
                    delay = float(ra) if ra else 0.0
                except ValueError:
                    delay = 0.0
                delay = max(delay, (2 ** attempt) * 0.5)  # exp backoff floor
                print(f"  [rate-limit {status}] backing off {delay:.1f}s "
                      f"(attempt {attempt + 1}/{MAX_RETRIES})")
                time.sleep(delay)
                continue
            break
        return status, headers, body

    def _rpc(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if not notify:
            self._id += 1
            msg["id"] = self._id
        if params is not None:
            msg["params"] = params
        status, headers, body = self._send(msg)
        sid = headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        if status >= 400:
            raise SystemExit(f"MCP {method} -> {status}: {_safe_body(body)[:400]!r}")
        if notify:
            return None
        parsed = self._parse(headers, body)
        if parsed and "error" in parsed:
            raise SystemExit(f"MCP {method} error: {parsed['error']}")
        return (parsed or {}).get("result")

    def initialize(self):
        res = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VER,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": "1.0"},
        })
        self._rpc("notifications/initialized", notify=True)
        return res

    def list_tools(self):
        return self._rpc("tools/list", {}).get("tools", [])

    def read_resource(self, uri):
        res = self._rpc("resources/read", {"uri": uri})
        return (res or {}).get("contents", [])

    def call(self, name, arguments):
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        # Unwrap MCP content -> structured JSON when possible.
        if isinstance(res, dict):
            if "structuredContent" in res and res["structuredContent"] is not None:
                return res["structuredContent"]
            for item in res.get("content", []):
                if item.get("type") == "text":
                    try:
                        return json.loads(item["text"])
                    except (json.JSONDecodeError, KeyError):
                        return item.get("text")
        return res


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def do_tools():
    mcp = MCP(get_access_token())
    info = mcp.initialize()
    print("Server:", json.dumps(info.get("serverInfo", {}), indent=2))
    print("\n=== TOOLS ===")
    for t in mcp.list_tools():
        print(f"\n## {t['name']}")
        print("   " + (t.get("description", "")[:200]).replace("\n", " "))
        schema = t.get("inputSchema", {})
        props = list((schema.get("properties") or {}).keys())
        print("   args:", props)
    print("\nUse this output to confirm/adjust tool names in the export() FIELD MAPPING.")


# ---- FIELD MAPPING (adjust after running `tools` if names differ) ----------
T_NOTEBOOKS = "search_notebooks"
T_TAGS      = "search_tags"
T_NOTES     = "search_notes"
T_NOTE      = "get_note"


def _safe(name, maxlen=80):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "Untitled").strip())
    return (name[:maxlen] or "Untitled").rstrip(". ")


def _enex_ts(iso):
    # ISO 8601 -> Evernote ENEX timestamp YYYYMMDDTHHMMSSZ
    if not iso:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})", iso)
    return "".join(m.groups()) + "Z" if m else None


def _build_enex(note):
    title = note.get("title", "Untitled")
    content = note.get("content") or note.get("body") or ""
    sc = note.get("structuredContent") or note
    tags = []
    for tg in (sc.get("tags") or note.get("tags") or []):
        tags.append((tg.get("name") or tg.get("label")) if isinstance(tg, dict) else tg)
    created = _enex_ts(note.get("createdAt") or note.get("created"))
    updated = _enex_ts(_updated(note))

    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<!DOCTYPE en-export SYSTEM "http://xml.evernote.com/pub/evernote-export4.dtd">',
             '<en-export application="evernote-export-script">',
             '  <note>',
             f'    <title>{_xml(title)}</title>',
             f'    <content><![CDATA[{content}]]></content>']
    if created: parts.append(f'    <created>{created}</created>')
    if updated: parts.append(f'    <updated>{updated}</updated>')
    for tg in tags:
        if tg: parts.append(f'    <tag>{_xml(tg)}</tag>')
    parts += ['  </note>', '</en-export>']
    return "\n".join(parts)


def _xml(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


# The server and older sidecars spell the same fields differently.
def _note_id(x):
    """Id of a search hit (noteId/guid) or a note sidecar (id)."""
    return x.get("noteId") or x.get("guid") or x.get("id")


def _nb_id(nb):
    """Id of a notebook entry from search_notebooks."""
    return nb.get("notebookId") or nb.get("guid")


def _note_nb(note):
    """Notebook id of a note."""
    return note.get("notebookId") or note.get("notebookGuid")


def _updated(x):
    return x.get("updatedAt") or x.get("updated")


def _retry(fetch, ok, retries, delay):
    """Call fetch() until ok(result), at most 1+retries times, pausing delay*k
    seconds before the k-th retry. Returns the last result."""
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(delay * attempt)
        result = fetch()
        if ok(result):
            break
    return result


def _load_done():
    p = os.path.join(get_output_dir(), DONE_FILE)
    if not os.path.exists(p):
        return set()
    with open(p, encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def _mark_done(gid):
    with open(os.path.join(get_output_dir(), DONE_FILE), "a", encoding="utf-8") as f:
        f.write(gid + "\n")


def _load_tag_nodes():
    p = os.path.join(get_output_dir(), TAGNODES_FILE)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_tag_nodes(nodes):
    _dump(TAGNODES_FILE, nodes)


def _download_attachments(mcp, note, folder, base):
    """Fetch each resource's bytes via get_attachment -> resources/read; return count saved."""
    resources = note.get("resources") or []
    if not resources:
        return 0
    adir = os.path.join(folder, base + "_attachments")
    saved = 0
    for idx, r in enumerate(resources):
        h = r.get("hash")
        if not h:
            continue

        def fetch():   # each try gets a fresh link
            try:
                return _fetch_attachment_bytes(mcp, note.get("id"), h)
            except SystemExit as e:
                return None, _scrub_urls(str(e))

        data, reason = _retry(fetch, lambda r: r[0] is not None,
                              ATTACH_RETRIES, ATTACH_RETRY_DELAY)
        if data is not None and _is_md5(h) and hashlib.md5(data).hexdigest() != h.lower():
            data, reason = None, "hash mismatch (corrupt download)"   # not retried
        if data is None:
            print(f"    ! attachment {h[:8]} on {note.get('id')}: {reason}")
            continue
        os.makedirs(adir, exist_ok=True)
        fname = _safe(r.get("name") or f"attachment_{idx}", 100)
        with open(os.path.join(adir, f"{h[:8]}_{fname}"), "wb") as f:
            f.write(data)
        saved += 1
    return saved


def _scrub_urls(text, maxlen=200):
    """Drop URLs (signed links are credentials) and cap length, for log reasons."""
    return re.sub(r"https?://\S+", "<url>", text)[:maxlen]


def _is_md5(h):
    return bool(re.fullmatch(r"[0-9a-fA-F]{32}", h))


def _fetch_attachment_bytes(mcp, note_id, h):
    """Return (bytes, None) or (None, reason). get_attachment answers either with a
    short-lived signed `downloadUrl` (fetched with a plain GET: the bearer token is
    never sent to the storage host) or with a resource `uri` for resources/read.
    The signed URL is a credential, so it never appears in a reason."""
    ga = mcp.call("get_attachment", {"noteId": note_id, "hash": h})
    items = [ga] + list(ga.get("content") or []) if isinstance(ga, dict) else []
    url = next((it["downloadUrl"] for it in items
                if isinstance(it, dict) and it.get("downloadUrl")), None)
    uri = next((it["uri"] for it in items
                if isinstance(it, dict) and it.get("uri")), None)
    if url:
        try:
            status, _, body = _http("GET", url)
        except NET_ERRORS as e:
            return None, f"download failed ({type(e).__name__})"
        if status != 200:
            return None, f"download failed (HTTP {status})"
        return body, None
    if uri:
        for c in mcp.read_resource(uri):
            if c.get("blob"):
                return base64.b64decode(c["blob"]), None
        return None, "resource had no data"
    if isinstance(ga, str) and ga.strip():
        return None, f"no download link; server said: {_scrub_urls(ga.strip())}"
    return None, "no download link"


def _write_done(ids):
    with open(os.path.join(get_output_dir(), DONE_FILE), "w", encoding="utf-8") as f:
        f.writelines(gid + "\n" for gid in sorted(ids))


def iter_export_files(out_dir, ext):
    """Paths of the note files ending in `ext` under out_dir. `_manifest` and every
    `*_attachments` folder are skipped, so attachments never pass for notes (US-13)."""
    manifest = os.path.normcase(os.path.join(out_dir, "_manifest"))
    for root, dirs, files in os.walk(out_dir):
        if os.path.normcase(root) == manifest:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not d.endswith("_attachments")]
        for fn in files:
            if fn.endswith(ext):
                yield os.path.join(root, fn)


def iter_local_notes(out_dir):
    """(path, note) for every readable .json note sidecar; unreadable or
    id-less files are skipped. Shared by update, repair and verify (US-13)."""
    for path in iter_export_files(out_dir, ".json"):
        try:
            with open(path, encoding="utf-8") as f:
                note = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(note, dict) and (_note_id(note)):
            yield path, note


def _scan_local_notes(out_dir):
    """Map note id -> {base, title, updated, notebookId} from existing .json sidecars.

    `base` is the sidecar path without extension, so base+".enex" and
    base+"_attachments" locate the note's other files."""
    local = {}
    for path, note in iter_local_notes(out_dir):
        local[_note_id(note)] = {
            "base": path[:-len(".json")],
            "title": note.get("title"),
            "updated": _updated(note),
            "notebookId": _note_nb(note),
            "unreadable": bool(note.get("_unreadable")),
        }
    return local


def notebook_map(nb_list):
    """notebookId -> {label, stack}."""
    return {_nb_id(nb):
            {"label": nb.get("label") or nb.get("name"), "stack": nb.get("stack")}
            for nb in nb_list}


def fetch_note(mcp, hit, nb_map):
    """(note, is_stub) for a listed note. When the server cannot return it, an
    unreadable stub stands in and is recorded in the manifest (US-12)."""
    note = mcp.call(T_NOTE, {"noteId": _note_id(hit)})
    if note is None:
        _record_unreadable(hit, nb_map)
        return _unreadable_stub(hit), True
    if not isinstance(note, dict):
        raise SystemExit(f"unexpected get_note payload "
                         f"({type(note).__name__}): {str(note)[:120]}")
    return note, False


def write_note(mcp, note, nb_map, old_base=None, attachments=True):
    """Write a note's .enex and .json (and attachments) into its stack/notebook
    folder, replacing the copy at `old_base` (it may be renamed or moved).
    Returns the number of attachments saved."""
    gid = note.get("id")
    meta = nb_map.get(_note_nb(note),
                      {"label": "_unknown_notebook", "stack": None})
    stack = _safe(meta["stack"]) if meta["stack"] else "_no_stack"
    folder = os.path.join(get_output_dir(), stack, _safe(meta["label"]))
    if old_base:
        _remove_note_files(old_base)
    os.makedirs(folder, exist_ok=True)
    base = f"{_safe(note.get('title', 'Untitled'))}-{gid[:8]}"
    with open(os.path.join(folder, base + ".enex"), "w", encoding="utf-8") as f:
        f.write(_build_enex(note))
    with open(os.path.join(folder, base + ".json"), "w", encoding="utf-8") as f:
        json.dump(note, f, indent=2, ensure_ascii=False)
    return _download_attachments(mcp, note, folder, base) if attachments else 0


UNREADABLE_FILE = "_manifest/unreadable-notes.json"


def _unreadable_stub(hit):
    """Stand-in sidecar for a note get_note cannot return, built from its search
    hit (the search index still has title, dates and a snippet)."""
    snippet = hit.get("snippet") or ""
    content = ('<!DOCTYPE en-note SYSTEM "http://xml.evernote.com/pub/enml2.dtd"><en-note>'
               '<div>[BODY UNAVAILABLE: get_note returned null on the server. '
               'Snippet from search index below.]</div>'
               f'<div>{_xml(snippet)}</div></en-note>')
    return {"id": _note_id(hit), "title": hit.get("title"),
            "createdAt": hit.get("createdAt"), "updatedAt": hit.get("updatedAt"),
            "notebookId": hit.get("notebookId"), "content": content,
            "_unreadable": True, "_snippet": snippet, "tags": []}


def _record_unreadable(hit, nb_map):
    """Add a note to _manifest/unreadable-notes.json once."""
    path = os.path.join(get_output_dir(), UNREADABLE_FILE)
    entries = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            entries = json.load(f)
    gid = _note_id(hit)
    if any(e.get("noteId") == gid for e in entries):
        return
    entries.append({"noteId": gid, "title": hit.get("title"),
                    "reason": "get_note returned null (server-side unreadable)",
                    "notebook": nb_map.get(hit.get("notebookId"), {}).get("label"),
                    "snippet": hit.get("snippet")})
    _dump(UNREADABLE_FILE, entries)


def _remove_note_files(base):
    for ext in (".json", ".enex"):
        if os.path.exists(base + ext):
            os.remove(base + ext)
    if os.path.isdir(base + "_attachments"):
        shutil.rmtree(base + "_attachments")


def _search_page(mcp, nb_gid, start):
    """One page of a notebook's notes. The server sometimes returns zero hits for
    a notebook that has notes (US-9), so an empty page is re-queried, with a
    growing pause, before it is accepted."""
    def fetch():
        page = mcp.call(T_NOTES, {"query": f'nbGuid:"{nb_gid}"',
                                  "maxResults": 100, "startIndex": start})
        return page, page.get("hits", []) if isinstance(page, dict) else (page or [])

    return _retry(fetch, lambda r: r[1], ENUM_EMPTY_RETRIES, ENUM_RETRY_DELAY)


def list_notes(mcp, nb_list):
    """Every note's search hit, enumerated per notebook (the server caps global
    paging at ~1000), each tagged with its notebookId. Shared by export, update
    and repair_missing.py (US-11); empty pages are retried (US-9)."""
    seen_ids, notes_index = set(), []
    for nb in nb_list:
        nb_gid = _nb_id(nb)
        start, cnt = 0, 0
        while True:
            page, hits = _search_page(mcp, nb_gid, start)
            if not hits:
                break
            for h in hits:
                hid = _note_id(h)
                if hid and hid not in seen_ids:
                    seen_ids.add(hid)
                    h["notebookId"] = nb_gid
                    notes_index.append(h)
                    cnt += 1
            start += len(hits)
            total = page.get("totalResultCount", 0) if isinstance(page, dict) else 0
            is_last = page.get("isLastPage") if isinstance(page, dict) else True
            if is_last or start >= total:
                break
        if cnt >= 1000:
            print(f"  WARNING: {nb.get('label')!r} returned {cnt} (>=1000 cap) "
                  f"-- may be truncated")
        print(f"  {nb.get('label')}: {cnt}  (total {len(notes_index)})")
    return notes_index


def count_notes(mcp, query):
    """Server-side totalResultCount for a search query. A zero is re-queried
    before it is believed, since the server sometimes answers 0 wrongly (US-11)."""
    def fetch():
        r = mcp.call(T_NOTES, {"query": query, "maxResults": 1})
        return r.get("totalResultCount", 0) if isinstance(r, dict) else 0

    return _retry(fetch, bool, ENUM_EMPTY_RETRIES, ENUM_RETRY_DELAY)


def _same_second(a, b):
    ta, tb = _enex_ts(a), _enex_ts(b)
    return ta is not None and ta == tb


def do_export():
    """Full export; a re-run resumes, skipping note ids in the done ledger (US-2/3)."""
    _run_export(update=False)


def do_update(prune=False):
    """Incremental update: fetch only new/changed notes (US-8)."""
    _run_export(update=True, prune=prune)


def _run_export(update, prune=False):
    out_dir = get_output_dir()
    mcp = MCP(get_access_token())
    mcp.initialize()
    os.makedirs(os.path.join(out_dir, "_manifest"), exist_ok=True)

    done = _load_done()             # note ids already fully exported
    tag_nodes = _load_tag_nodes()   # persisted across restarts -> full hierarchy
    if done and not update:
        print(f"Resuming: {len(done)} notes already exported; they will be skipped.")

    nb_list = _fetch_notebooks(mcp)
    nb_map = notebook_map(nb_list)
    _fetch_tags(mcp, tag_nodes)
    notes_index = _load_or_list_notes(mcp, nb_list, use_cache=not update)

    # Full export: every id not in the done ledger (restartable). Update: ids with
    # no local sidecar, or whose updatedAt or notebook differs from it.
    if update:
        local = _scan_local_notes(out_dir)
        todo = _plan_update(mcp, notes_index, local, done, prune)
    else:
        local = {}
        todo = [n for n in notes_index if _note_id(n) not in done]
    print(f"Exporting {len(todo)} notes ({len(done)} already done, "
          f"attachments={'on' if WITH_ATTACHMENTS else 'off'})...")
    written, failed, unreadable, attach = _export_notes(mcp, todo, nb_map, local,
                                                        done, tag_nodes)
    _write_tag_hierarchy(tag_nodes)
    print(f"Done. Written={written} Failed={failed} Unreadable={unreadable} Attachments={attach} "
          f"(total exported={len(done)})\nOutput: {out_dir}")


def _fetch_notebooks(mcp):
    """Notebooks (+ stacks), saved to the manifest."""
    print("Fetching notebooks...")
    nbs = mcp.call(T_NOTEBOOKS, {"query": "", "maxResults": 100})
    nb_list = nbs.get("hits", nbs) if isinstance(nbs, dict) else nbs
    _dump("_manifest/notebooks.json", nb_list)
    print(f"  {len(nb_list)} notebooks")
    return nb_list


def _fetch_tags(mcp, tag_nodes):
    """search_tags gives the complete flat node set (names); per-note get_note
    results carry parentId, aggregated later to rebuild the tree."""
    print("Fetching tags...")
    try:
        tags = mcp.call(T_TAGS, {"query": "", "maxResults": 100})
        tag_list = tags.get("hits", tags) if isinstance(tags, dict) else tags
        _dump("_manifest/tags.json", tag_list)
        for t in tag_list:
            tid = t.get("tagId") or t.get("id")
            tag_nodes.setdefault(tid, {"name": t.get("label") or t.get("name"),
                                       "parentId": None})
    except SystemExit as e:
        print("  (tags fetch skipped:", e, ")")


def _load_or_list_notes(mcp, nb_list, use_cache):
    """Every note's search hit. Cached in notes-index.json so export restarts skip
    enumeration; update always re-enumerates to see new/changed/deleted notes."""
    idx_path = os.path.join(get_output_dir(), "_manifest", "notes-index.json")
    if use_cache and os.path.exists(idx_path):
        with open(idx_path, encoding="utf-8") as f:
            notes_index = json.load(f)
        print(f"Using cached notes-index ({len(notes_index)} notes); "
              f"delete it to re-enumerate.")
        return notes_index
    print("Enumerating notes per notebook...")
    notes_index = list_notes(mcp, nb_list)
    _dump("_manifest/notes-index.json", notes_index)
    print(f"Total notes enumerated: {len(notes_index)}")
    return notes_index


def _check_unlisted(mcp, notes_index, local):
    """A listing can silently miss notes (US-9), so every local note absent from
    it is checked with get_note before it is called deleted. Live ones are added
    back to notes_index. Returns (deleted, unconfirmed), each id -> local entry."""
    listed = {_note_id(n) for n in notes_index}
    deleted, unconfirmed, rescued = {}, {}, 0
    for gid, loc in local.items():
        if gid in listed:
            continue
        try:
            note = mcp.call(T_NOTE, {"noteId": gid})
        except SystemExit:
            note = None
        if not isinstance(note, dict):
            unconfirmed[gid] = loc
        elif note.get("active") is False or note.get("deleted"):
            deleted[gid] = loc
        else:   # still live: the listing missed it
            notes_index.append({"noteId": gid, "title": note.get("title"),
                                "updatedAt": _updated(note),
                                "notebookId": _note_nb(note)})
            rescued += 1
    if rescued:
        print(f"  WARNING: the listing missed {rescued} live notes; "
              f"found them by checking each directly.")
        _dump("_manifest/notes-index.json", notes_index)
    return deleted, unconfirmed


def _plan_update(mcp, notes_index, local, done, prune):
    """The listed notes that are new or changed since the local copy. Reports
    deletions, and with prune removes their local files."""
    deleted, unconfirmed = _check_unlisted(mcp, notes_index, local)
    todo, new, changed, known_unreadable = [], 0, 0, 0
    for n in notes_index:
        loc = local.get(_note_id(n))
        same_time = loc is not None and _same_second(_updated(n), loc["updated"])
        if loc is None:
            new += 1
        elif loc["unreadable"] and same_time:
            known_unreadable += 1   # stub stays until the note changes (US-12)
            continue
        elif not same_time or n.get("notebookId") != loc["notebookId"]:
            changed += 1
        else:
            continue
        todo.append(n)
    print(f"Update: {new} new, {changed} changed, "
          f"{len(notes_index) - new - changed} unchanged, "
          f"{len(deleted)} deleted from the account.")
    if known_unreadable:
        print(f"  ({known_unreadable} known-unreadable notes left as stubs until they "
              f"change; see _manifest/unreadable-notes.json)")
    out_dir = get_output_dir()
    for loc in sorted(unconfirmed.values(), key=lambda loc: loc["base"]):
        print(f"  ? unconfirmed (could not check on the server, kept): "
              f"{loc['title']!r} ({os.path.relpath(loc['base'], out_dir)})")
    for loc in sorted(deleted.values(), key=lambda loc: loc["base"]):
        rel = os.path.relpath(loc["base"], out_dir)
        if prune:
            _remove_note_files(loc["base"])
            print(f"  - removed: {loc['title']!r} ({rel})")
        else:
            print(f"  - deleted in Evernote, kept locally: {loc['title']!r} ({rel})")
    if deleted and prune:
        done -= set(deleted)
        _write_done(done)
    elif deleted:
        print("  (run `update --prune` to remove these local copies)")
    return todo


def _export_notes(mcp, todo, nb_map, local, done, tag_nodes):
    """Fetch and write each note in todo, collecting tag parent edges.
    Returns (written, failed, unreadable, attachments)."""
    written = failed = attach = unreadable = 0
    for i, n in enumerate(todo, 1):
        gid = _note_id(n)
        try:
            note, stub = fetch_note(mcp, n, nb_map)
            for tg in (note.get("tags") or []):
                if isinstance(tg, dict) and tg.get("id"):
                    tag_nodes[tg["id"]] = {"name": tg.get("name") or tg.get("label"),
                                           "parentId": tg.get("parentId")}
            attach += write_note(mcp, note, nb_map,
                                 old_base=local.get(gid, {}).get("base"),
                                 attachments=WITH_ATTACHMENTS and not stub)
            if gid not in done:
                _mark_done(gid)   # ledger only after ALL files for this note are written
            done.add(gid)
            if stub:
                unreadable += 1
                print(f"  ? {gid}: server returned no note; wrote an unreadable stub")
            else:
                written += 1
        except SystemExit as e:
            print(f"  ! {gid}: {e}")
            failed += 1
        if i % 50 == 0:
            _save_tag_nodes(tag_nodes)
            print(f"  {i}/{len(todo)} (ok={written} fail={failed} attach={attach})")
    return written, failed, unreadable, attach


def _write_tag_hierarchy(tag_nodes):
    """Reconstruct the tag hierarchy from aggregated parentId edges."""
    _save_tag_nodes(tag_nodes)
    for node in tag_nodes.values():
        pid = node.get("parentId")
        node["parentName"] = tag_nodes.get(pid, {}).get("name") if pid else None

    def _path(tid, seen=()):
        node = tag_nodes.get(tid)
        if not node or tid in seen:
            return [node["name"]] if node else []
        pid = node.get("parentId")
        return (_path(pid, seen + (tid,)) if pid else []) + [node["name"]]

    _dump("_manifest/tag-hierarchy.json", {
        "flat": tag_nodes,
        "paths": {tid: " / ".join(_path(tid)) for tid in tag_nodes},
        "roots": _build_tree(tag_nodes),
    })
    with_parent = sum(1 for n in tag_nodes.values() if n.get("parentId"))
    print(f"\nTag hierarchy: {len(tag_nodes)} tags, {with_parent} with a parent "
          f"-> _manifest/tag-hierarchy.json")


def _build_tree(nodes):
    """Nested {name, children:[...]} tree from a flat id->{name,parentId} map."""
    children = {}
    for tid, n in nodes.items():
        children.setdefault(n.get("parentId"), []).append(tid)

    def build(tid):
        return {"name": nodes[tid]["name"],
                "children": [build(c) for c in sorted(
                    children.get(tid, []), key=lambda x: (nodes[x]["name"] or ""))]}

    roots = sorted([t for t in nodes if not nodes[t].get("parentId")
                    or nodes[t]["parentId"] not in nodes],
                   key=lambda x: (nodes[x]["name"] or ""))
    return [build(t) for t in roots]


def _dump(rel, obj):
    with open(os.path.join(get_output_dir(), rel), "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)


def do_cleanup():
    """Remove all exported data under the configured output directory."""
    out_dir = get_output_dir()
    if not os.path.exists(out_dir):
        print(f"Cleanup: output dir not found: {out_dir}")
        return

    for entry in os.listdir(out_dir):
        path = os.path.join(out_dir, entry)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    print(f"Removed exported data from {out_dir}")


# ---------------------------------------------------------------------------
def main():
    global WITH_ATTACHMENTS
    args = sys.argv[1:]
    if "--no-attachments" in args:
        WITH_ATTACHMENTS = False
        args.remove("--no-attachments")
    cmd = args[0] if args else ""
    if cmd == "login":
        do_login()
    elif cmd == "tools":
        do_tools()
    elif cmd == "export":
        do_export()
    elif cmd == "update":
        do_update(prune="--prune" in args[1:])
    elif cmd == "cleanup":
        do_cleanup()
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
