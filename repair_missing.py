#!/usr/bin/env python3
"""Repair pass: fetch notes/attachments that the main export missed.

Re-enumerates active notes per notebook and compares to what's on disk:
  - any active note not on disk -> fetch + write enex/json/attachments
  - any existing note with attachment files missing -> re-fetch its attachments

Safe to re-run; it only adds/overwrites the specific missing items.
"""
import glob
import json
import os

import evernote_export as E


def main():
    out_dir = E.get_output_dir()
    mcp = E.MCP(E.get_access_token())
    mcp.initialize()
    with open(os.path.join(out_dir, "_manifest", "notebooks.json"),
              encoding="utf-8") as handle:
        nbs = json.load(handle)
    nb_map = E.notebook_map(nbs)
    disk = {E._note_id(d): (p, d) for p, d in E.iter_local_notes(out_dir)}

    # ---- 1. missing notes ----
    print("[notes] listing notes per notebook...")
    hits = E.list_notes(mcp, nbs)
    missing = [h for h in hits if E._note_id(h) not in disk]
    print(f"[notes] server active={len(hits)} disk={len(disk)} "
          f"missing={len(missing)}")
    for hit in missing:
        hid = E._note_id(hit)
        try:
            note, stub = E.fetch_note(mcp, hit, nb_map)
        except SystemExit as e:
            print(f"   ! {hid}: {e}")
            continue
        n = E.write_note(mcp, note, nb_map, attachments=not stub)
        if stub:
            print(f"   unreadable, wrote a stub: {note.get('title')!r} ({hid[:8]})")
        else:
            print(f"   fetched: {note.get('title')!r} ({hid[:8]}) +{n} attachments")

    # ---- 2. missing attachments on existing notes ----
    fixed = 0
    for nid, (p, d) in disk.items():
        res = d.get("resources") or []
        if not res:
            continue
        base = os.path.splitext(p)[0]
        adir = base + "_attachments"
        miss = [r for r in res if r.get("hash")
                and not glob.glob(os.path.join(glob.escape(adir), r["hash"][:8] + "_*"))]
        if miss:
            got = E._download_attachments(mcp, d, os.path.dirname(p),
                                          os.path.basename(base))
            print(f"   re-fetch {d.get('title')!r} ({nid[:8]}): "
                  f"{len(miss)} were missing -> downloaded {got}/{len(res)} total")
            fixed += 1
    print(f"[attachments] notes repaired: {fixed}")
    print("DONE")


if __name__ == "__main__":
    main()
