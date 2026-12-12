# User Stories

This document is the source of truth for what the toolkit does and why. **Every
change starts here**: add or update a story before writing code (see the workflow
in [CLAUDE.md](../CLAUDE.md)).

Each story follows: _As a **role**, I want **capability**, so that **outcome**._
Acceptance criteria are written so they map directly onto tests.

---

## Epic: Own my Evernote data

### US-1 — Authenticate once

**As an** Evernote user, **I want** to log in through my normal browser session
**so that** I can grant access without an API key, developer waitlist, or storing
a password.

Acceptance criteria:
- `login` runs the MCP OAuth 2.1 flow (Dynamic Client Registration + Authorization
  Code with PKCE) and opens the browser for approval.
- The resulting token (including refresh token) is cached to the configured token
  file; no secret is printed to stdout or logs.
- Access tokens auto-refresh; an expired token with no refresh token forces a
  re-`login` rather than failing silently.

### US-2 — Export everything, losslessly

**As an** Evernote user, **I want** to export every note, notebook, tag, and
attachment to local disk **so that** I have a complete, portable copy I control.

Acceptance criteria:
- Every note is enumerated **per notebook** (to defeat the server's ~1000-result
  global paging cap) and cached to `_manifest/notes-index.json`.
- Each note is written twice: a lossless `.json` sidecar and an importable `.enex`.
- Tag hierarchy is reconstructed from `parentId` edges and written to
  `_manifest/tag-hierarchy.json` (since `.enex` flattens tags).
- Attachment bytes are downloaded unless `--no-attachments` is passed.

### US-3 — Resume an interrupted export

**As an** Evernote user with a large account, **I want** a re-run to skip work
already done **so that** a dropped connection doesn't force me to start over.

Acceptance criteria:
- Completed note ids are appended to `_manifest/_done.txt` and skipped on re-run.
- The tag graph persists across runs via `_manifest/_tag_nodes.json`.
- Transport throttles to `RATE_LIMIT_RPS`, backs off on 429/5xx, and refreshes the
  token mid-run on a 401.

### US-4 — Trust the export is complete

**As an** Evernote user, **I want** to verify the export is complete and intact
**so that** I can trust it before deleting anything from Evernote.

Acceptance criteria:
- `verify_export.py` runs local structural checks with no network.
- `--server` reconciles local counts against the live account.
- Anything missing is reported clearly enough to act on.

### US-5 — Repair gaps

**As an** Evernote user, **I want** to re-fetch only what the export missed
**so that** I can close gaps without a full re-export.

Acceptance criteria:
- `repair_missing.py` fetches only notes/attachments flagged as missing.
- It is safe to re-run (idempotent).

### US-6 — Read my notes without Evernote

**As an** Evernote user, **I want** to convert the export into browsable HTML
**so that** I can read and share my notes offline, without any Evernote software.

Acceptance criteria:
- `convert_export.py html` transforms the `.json` sidecars entirely offline (no
  auth, no network).
- Inline objects translate: images render as `<img>`, other attachments as
  download links, `<en-todo>` as disabled checkboxes.
- Attachments are copied (not linked back to the source) so the output tree is
  self-contained and zippable.
- Re-runs skip up-to-date HTML unless `--force`; `--index` writes per-notebook and
  root index pages.
- New output formats can be added via the `FORMATS` registry without changing the
  driver.

### US-7 — Start fresh

**As an** Evernote user, **I want** to remove all generated export data
**so that** I can start a clean export.

Acceptance criteria:
- `cleanup` removes everything under the configured output directory (manifest,
  `.enex`/`.json`, attachments).

### US-8 — Update an existing export incrementally

**As an** Evernote user with an earlier export, **I want** to download only the
notes that were added or changed since then **so that** keeping my copy current
takes minutes instead of a full re-export.

Acceptance criteria:
- `update` always re-enumerates notes per notebook (ignores the cached
  `notes-index.json`) and writes the fresh index.
- A note is fetched only if it has no local `.json` sidecar, or its `updatedAt`
  (compared to the second) or `notebookId` differs from the sidecar's.
  Unchanged notes cost no `get_note` call.
- When a changed note is re-fetched, its old `.enex`, `.json` and `_attachments/`
  are removed first, so a renamed or moved note leaves no stale duplicate.
- Local notes no longer present in the account are reported; they are removed
  only when `--prune` is passed.
- `update` on an empty output directory behaves like a full export.

### US-9 — Never mistake a flaky listing for deleted notes

**As an** Evernote user, **I want** the tool to double-check before it treats a
note as gone **so that** a server hiccup during listing never makes me lose a
local copy or miss new notes.

Background: the server's `search_notes` sometimes returns zero hits for a
notebook that has notes, with no error.

Acceptance criteria:
- During enumeration (both `export` and `update`), a notebook whose page comes
  back empty is re-queried up to `ENUM_EMPTY_RETRIES` times, with a pause, before
  it is accepted as empty (or as finished, mid-paging).
- In `update`, every local note absent from the listing is checked with
  `get_note` before it is called deleted:
  - trashed on the server (`active` false or `deleted` set) → reported as deleted,
    removed with `--prune`;
  - still active → it is added to the index and handled like any listed note
    (fetched if changed), never reported as deleted or pruned;
  - the check fails → reported as unconfirmed and kept, even with `--prune`.

### US-10 — Download attachments from signed links

**As an** Evernote user, **I want** every attachment saved, whichever way the
server hands it out, **so that** my export holds my PDFs and images, not just
references to them.

Background: `get_attachment` now returns a short-lived signed `downloadUrl`
(5 minutes) instead of a resource `uri`, and the old code skipped it silently.

Acceptance criteria:
- A `downloadUrl` is fetched with a plain GET (no `Authorization` header: the
  bearer token is never sent to the storage host) and its bytes are saved as
  `<hash8>_<name>`.
- The resource `uri` (read via `resources/read`) is still supported.
- Saved bytes must match the resource's MD5 `hash`; a mismatch is not saved.
- Any attachment that is not saved (no link, HTTP error, hash mismatch) is
  reported with the note id, hash prefix and a reason; when the server answered
  with a message instead of a link, the reason includes that message. The signed
  URL itself is never printed.
- `get_attachment` intermittently answers with an error message instead of a
  link, so any failure other than a hash mismatch is retried up to
  `ATTACH_RETRIES` times, with a growing pause, each time with a fresh link.

### US-11 — Every tool sees the same, reliable listing

**As an** Evernote user, **I want** repair and verify to list my notes as
carefully as export does **so that** a server hiccup cannot make repair skip a
missing note or make verify report a false mismatch.

Acceptance criteria:
- Notes are enumerated per notebook by one shared function,
  `evernote_export.list_notes`, used by `export`, `update` and
  `repair_missing.py`; it carries the empty-page retry from US-9.
- Server note counts come from one shared function,
  `evernote_export.count_notes`, used by `verify_export.py --server`; a zero
  count is re-queried up to `ENUM_EMPTY_RETRIES` times before it is believed.
- `repair_missing.py` still finds and fetches a missing note whose notebook
  comes back empty at first.
- `verify_export.py --server` reports no mismatch for a notebook whose count
  comes back zero at first.

### US-12 — Handle notes the server cannot return

**As an** Evernote user with a note the server cannot return, **I want** it
recorded once and then left alone **so that** every update does not report the
same failure, while I still keep what can be known about the note.

Background: for some notes `get_note` returns null. A placeholder ("stub")
sidecar marked `_unreadable: true` stands in for them.

Acceptance criteria:
- When `get_note` returns no note during `export` or `update`, a stub is written:
  a `.json` sidecar with id, title, notebookId, timestamps, the search snippet and
  `_unreadable: true`, plus an `.enex` whose body says the content is unavailable.
  The note is added once to `_manifest/unreadable-notes.json`, counted as
  unreadable (not failed) and marked done.
- `update` leaves a stub alone while its `updatedAt` matches the listing, even if
  the stub has no notebookId, and says how many known-unreadable notes it skipped.
- If an unreadable note's `updatedAt` changes, `update` tries it again; if the
  server now returns it, the real note replaces the stub.

### US-13 — Repair and verify see the export the way export does

**As an** Evernote user, **I want** `repair_missing.py` and `verify_export.py`
to find and write notes exactly as `export`/`update` do **so that** the three
tools never disagree about what is on disk.

Acceptance criteria:
- `verify_export.py` and `repair_missing.py` use the output directory from
  `evernote_export.get_output_dir()`, so `EVERNOTE_EXPORT_DIR` is honored.
- Local notes are found by one shared function that skips `_manifest` and every
  `*_attachments` folder: a `.json` attachment is never counted as a note.
- A note sidecar that is not valid JSON is skipped, not a crash.
- Notes are written by one shared function. When `get_note` returns no note
  during repair, repair writes the same unreadable stub and manifest entry as
  `export` (US-12) instead of only printing a message.
