# Evernote export

A small, dependency-free toolkit that exports an entire Evernote account to the
local disk through the **official Evernote MCP server** (`https://mcp.evernote.com/mcp`),
then verifies and repairs that export. Everything is stdlib-only Python (3.10+ on
Windows, but nothing here is platform-specific).

This repository is now structured as a proper Python project with:
- an installable console entry point
- environment-based configuration for the token cache and output directory
- automated tests covering security, configuration, and export flows
- no secrets written to source control or exposed in logs

There is no API key or developer waitlist involved: the scripts implement the
MCP OAuth 2.1 flow the server advertises (Dynamic Client Registration +
Authorization Code with PKCE), so the only credential is your normal Evernote
login, granted once in the browser.

## Files

| File | Purpose |
| --- | --- |
| `evernote_export.py` | Main tool: OAuth login, tool discovery, the full export, incremental update, and cleanup. |
| `verify_export.py` | Checks the export for completeness & soundness (local, plus optional live server reconciliation). |
| `repair_missing.py` | Re-fetches any notes/attachments the export missed. Safe to re-run. |
| `convert_export.py` | Converts the export into other formats (currently HTML). Offline, no auth. |
| `evernote-export/` | Default export output location (override with `EVERNOTE_EXPORT_DIR`). |
| `evernote-export-html/` | Default HTML conversion output (override with `EVERNOTE_HTML_DIR`). |

`verify_export.py`, `repair_missing.py`, and `convert_export.py` all
`import evernote_export`, so they must stay in the same directory.

## Setup

Per the repo convention, use a virtual environment. No third-party packages are
required — the venv just keeps the interpreter isolated.

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install -e .           # or -e ".[dev]" to also get pytest for the tests
```

Run the tests with `python -m pytest` (they are offline and need no login).

## Usage

You can run the project either as a console script or directly through the module:

```powershell
.\venv\Scripts\Activate.ps1
evernote-export login
# or
python evernote_export.py login
```

Run in order:

```powershell
# 1. One-time login. Opens a browser, you approve access, the token is cached to
#    ~/.evernote-mcp-token.json (refresh token included; auto-refreshed later).
python evernote_export.py login

# 2. (Optional) Discover the server's tools + argument schemas. Useful if the API
#    changes and the FIELD MAPPING constants in the script need adjusting.
python evernote_export.py tools

# 3. Full export -> ./evernote-export/
python evernote_export.py export
#    Later, to bring an existing export up to date (new + changed notes only):
python evernote_export.py update

# 4. Confirm the export is complete and intact.
python verify_export.py            # local checks only
python verify_export.py --server   # also reconcile counts against the live account

# 5. If verify reports anything missing, repair it (re-runnable).
python repair_missing.py

# 6. (Optional) Convert the export to a browsable HTML tree.
python convert_export.py html            # -> ./evernote-export-html/
python convert_export.py html --index    # also write per-notebook + root index.html

# 7. Remove all generated export data from the configured output directory.
python evernote_export.py cleanup
```

Flag: `python evernote_export.py export --no-attachments` skips downloading
attachment bytes (metadata is still recorded).

### Keeping an existing export current

```powershell
python evernote_export.py update           # fetch only new + changed notes
python evernote_export.py update --prune   # ...and remove local copies of notes deleted in Evernote
```

`update` always re-lists the account (the cached `notes-index.json` is ignored
and rewritten), then compares each note's `updatedAt` and notebook against the
existing `.json` sidecar. Only new or changed notes are fetched; a changed note's
old `.enex`/`.json`/attachments are replaced, so renamed or moved notes leave no
duplicates. Notes deleted in Evernote (confirmed one by one with the server) are
listed, and removed only with `--prune`.
`export`, by contrast, only resumes: it skips any note id already in `_done.txt`,
so it never picks up edits.

The cleanup command removes everything under the configured output directory
(including `_manifest/`, exported `.enex`/`.json` files, and downloaded
attachments). It is useful when you want to start a fresh export without
manually deleting files from disk.

## Configuration

The following environment variables override the defaults:

- `EVERNOTE_MCP_TOKEN_FILE`: path to the cached OAuth token JSON file
- `EVERNOTE_EXPORT_DIR`: directory where the export is written
- `EVERNOTE_HTML_DIR`: directory where the HTML conversion is written

If unset, the token cache defaults to `~/.evernote-mcp-token.json`, the export
output defaults to `./evernote-export/`, and the HTML conversion defaults to
`./evernote-export-html/`, all under the repository root.

## Output layout

Everything lands under the configured output directory (default: `./evernote-export/`):

```
evernote-export/
  _manifest/
    notebooks.json          full notebook list (incl. stacks)
    tags.json               flat tag list as returned by the server
    tag-hierarchy.json      tags + reconstructed parent/child tree + path strings
    notes-index.json        every note's id/title/notebook/updatedAt (the enumeration cache)
    _done.txt               ledger of note ids fully exported (drives restart)
    _tag_nodes.json         persisted tag graph (drives restart)
    unreadable-notes.json   notes the server cannot return (each kept as a stub)
  <stack>/<notebook>/<title>-<id>.enex    one valid ENEX per note
  <stack>/<notebook>/<title>-<id>.json    full structured metadata sidecar (lossless)
  <stack>/<notebook>/<title>-<id>_attachments/<hash8>_<name>   attachment bytes
```

Notes in no stack go under `_no_stack/`. The `.json` sidecar is the lossless
record; the `.enex` is a valid, importable Evernote export (note that ENEX
flattens tags — the hierarchy lives in `tag-hierarchy.json`).

## Convert to other formats

`convert_export.py` reads the lossless per-note `.json` sidecars and writes a
**separate, self-contained output tree** in the target format. It runs entirely
offline — no login or network is needed, since conversion is a pure local
transform of what `export` already downloaded.

```powershell
python convert_export.py html            # convert every note -> HTML
python convert_export.py html --index    # also write per-notebook + root index.html
python convert_export.py html --force    # re-convert even if the .html is up-to-date
```

HTML output mirrors the source layout under `./evernote-export-html/` (override
with `EVERNOTE_HTML_DIR`):

```
evernote-export-html/
  <stack>/<notebook>/<title>-<id>.html                        one self-contained HTML per note
  <stack>/<notebook>/<title>-<id>_attachments/<hash8>_<name>  copied attachment bytes
  <stack>/<notebook>/index.html                               (with --index) per-notebook index
  index.html                                                  (with --index) root index
```

Each note becomes a standalone HTML page with a header (title, created/updated
dates, tags, and source URL when present). Inline Evernote objects are
translated: images (`<en-media>` of an image type) render as `<img>`, other
attachments (PDFs, etc.) render as download links, and checkboxes (`<en-todo>`)
render as disabled checkboxes. Attachments are **copied** into the HTML tree and
linked relatively, so the whole `evernote-export-html/` folder can be zipped and
shared as-is. Re-runs skip notes whose HTML is already up-to-date (use `--force`
to override).

The converter only adds and overwrites; it never deletes. After `update --prune`
or after notes were renamed or moved, pages for the old notes stay behind. For an
exact copy, delete `evernote-export-html/` and convert again.

Like the source export, the converted output is personal data and is git-ignored.
The conversion is format-pluggable (a small `FORMATS` registry in
`convert_export.py`), so additional targets — e.g. Markdown — can be added
alongside `html` without changing the driver.

## How it works (notes for future maintenance)

- **Auth.** `login` does discovery → dynamic client registration → PKCE
  authorization-code → token, caching the result (with refresh token) to
  `~/.evernote-mcp-token.json`. Access tokens auto-refresh; expired-with-no-refresh
  forces a re-`login`.
- **Transport.** A tiny MCP client over Streamable HTTP (JSON-RPC). It throttles
  to `RATE_LIMIT_RPS` (4/s) and backs off on `429`/`5xx` and network hiccups, and
  refreshes the token mid-run on a `401`.
- **Enumeration is per-notebook.** The server caps global `search_notes` paging at
  ~1000 results, so the export pages within each notebook (`nbGuid:"..."`) to avoid
  silently missing notes. The server sometimes returns zero hits for a notebook
  that does have notes, without an error, so an empty page is re-queried up to
  `ENUM_EMPTY_RETRIES` times (pausing 2, 4, 6 s) before it is accepted. This
  listing is one shared function, `list_notes`, used by `export`, `update` and
  `repair_missing.py`; `verify_export.py --server` counts through `count_notes`,
  which likewise re-queries a zero before believing it.
  `export` caches the result to `notes-index.json` and
  reuses it on re-runs (delete it to force re-enumeration); `update` always
  re-enumerates and rewrites it.
- **Restartable.** Completed note ids are appended to `_manifest/_done.txt`, so a
  re-run of `export` skips finished notes and resumes where it stopped. Because it
  keys on id only, `export` never re-fetches a note that was edited later.
- **Incremental update.** `update` scans the existing `.json` sidecars (id,
  `updated`/`updatedAt`, `notebookId`) and compares them with the fresh index,
  timestamps to the second. Only new or differing notes get a `get_note` call; the
  old files of a re-fetched note are removed just before the new ones are written,
  so a failed fetch keeps the old copy. A local note absent from the listing is
  not assumed deleted: it is checked with `get_note`. Trashed → reported, and
  deleted by `--prune` (also dropped from `_done.txt`). Still active → the listing
  missed it; it is added back to the index and handled like any listed note. Check
  failed → reported as unconfirmed and always kept. `update` is also restartable: notes
  already brought up to date compare equal on the next run.
- **Unreadable notes.** For a few notes `get_note` returns null. Instead of a
  failure, the export writes a stub (`.json` with `_unreadable: true`, title,
  dates, notebook and the search snippet; plus an `.enex`) and records the note in
  `_manifest/unreadable-notes.json`. `update` leaves a stub alone until the note's
  `updatedAt` changes, then tries again. `repair_missing.py` writes the same stub.
- **One view of the disk.** `export`/`update`, `repair_missing.py` and
  `verify_export.py` share `iter_local_notes` (which skips `_manifest` and every
  `*_attachments` folder, and corrupt sidecars) and `write_note`, and all honor
  `EVERNOTE_EXPORT_DIR`.
- **Attachments.** `get_attachment` returns either a short-lived signed
  `downloadUrl` (fetched with a plain GET, deliberately without the bearer token)
  or a resource `uri` read via `resources/read`; both are handled. Bytes are
  checked against the resource's MD5 `hash`. `get_attachment` intermittently
  answers with an error message instead of a link, so a failed download is retried
  up to `ATTACH_RETRIES` times (pausing 2, 4, 6 s), each with a fresh link; a hash
  mismatch is not retried. Anything not saved is printed as `! attachment <hash8> on
  <note>: <reason>` (including the server's message, never a URL), and
  `repair_missing.py` can fetch it later.
- **Tag hierarchy** is rebuilt by aggregating `parentId` edges seen across
  individual `get_note` results, then written as both a flat map, path strings, and
  a nested tree.
- **FIELD MAPPING.** Tool names (`search_notebooks`, `search_tags`, `search_notes`,
  `get_note`) are constants near the top of `evernote_export.py`. If the server's
  API changes, run `tools` and adjust them there.
</content>
</invoke>
