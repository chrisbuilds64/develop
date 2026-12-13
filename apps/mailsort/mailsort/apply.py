"""Stage 3: carry out the sorting of one inbox. Rules only (stage a); what no rule decides stays.

    python -m mailsort.apply --account me@example.com --folder _Benachrichtigungen [--domain github.com] [--limit 50]
    python -m mailsort.apply ... --execute

Without --execute it only lists what it would do. With it, for every message:

1. the message is appended to the target folder in the target account, with its flags and date;
2. only when that append is confirmed, the original is moved to `Sortiert` in its own account.

Nothing is deleted. A message whose Message-ID is already in the target folder is not appended twice,
so an interrupted run can simply be started again. Every action is one line in the log (jsonl), which is
what an undo works from. When source and target are the same account, the message is moved directly.
"""

import argparse
import base64
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import config, imap, rules

DONE_FOLDER = "Sortiert"
LOCAL_FOLDER = "Junk"  # stays in its own account, moved directly
LOG_DIR = Path("~/ChrisBuilds64/tmp/mailsort/apply-log").expanduser()


def encode_folder(name: str) -> str:
    """str to IMAP modified UTF-7 (RFC 3501)."""
    out, buf = [], []

    def flush():
        if buf:
            b64 = base64.b64encode("".join(buf).encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
            out.append("&" + b64 + "-")
            buf.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def ensure_folder(conn, name: str, execute: bool) -> None:
    existing = {f["name"] for f in imap.folders(conn)}
    if name in existing:
        return
    print(f"  folder missing, {'creating' if execute else 'would create'}: {name}")
    if execute:
        typ, data = conn.create(imap.quote(encode_folder(name)))
        if typ != "OK":
            sys.exit(f"cannot create {name}: {data}")


def select_rw(conn, name: str) -> None:
    typ, data = conn.select(imap.quote(encode_folder(name)), readonly=False)
    if typ != "OK":
        sys.exit(f"cannot select {name}: {data}")


def already_there(conn, message_id: str) -> bool:
    """True when the selected folder holds this Message-ID, so an interrupted run can be started again."""
    typ, data = conn.uid("SEARCH", None, "HEADER", "Message-ID", imap.quote(message_id))
    return typ == "OK" and bool(data and data[0] and data[0].split())


def fetch_full(conn, uid: str) -> tuple[bytes, str, str]:
    typ, data = conn.uid("FETCH", uid, "(FLAGS INTERNALDATE BODY.PEEK[])")
    if typ != "OK" or not data or not isinstance(data[0], tuple):
        raise RuntimeError(f"fetch failed for uid {uid}: {data}")
    meta = data[0][0].decode(errors="replace")
    flags = re.search(r"FLAGS \(([^)]*)\)", meta)
    date = re.search(r'INTERNALDATE "([^"]+)"', meta)
    keep = " ".join(f for f in (flags.group(1).split() if flags else []) if f != "\\Recent")
    return data[0][1], f"({keep})", f'"{date.group(1)}"' if date else None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--account", required=True, help="source account address")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--folder", help="target folder, as decided by rules.toml")
    g.add_argument("--kind", help="every folder of this kind in rules.toml (e.g. source)")
    g.add_argument("--map", type=Path, help="JSON {sender domain: target}; target Junk stays in the source account")
    p.add_argument("--domain", action="append", default=[], help="only these sender domains")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--keep", action="append", default=[], help="subject keyword: such a message stays in the inbox")
    p.add_argument("--execute", action="store_true")
    a = p.parse_args(argv)

    target_addr, accounts = config.load()
    by_addr = {x.address: x for x in accounts}
    src, dst = by_addr[a.account], by_addr[target_addr]
    folders, _, fallback = rules.load()

    with imap.connect(src) as sc:
        select_rw(sc, "INBOX")
        mapping = json.loads(a.map.read_text()) if a.map else {}
        wanted = {a.folder} if a.folder else {f.path for f in folders if f.kind == a.kind}
        if a.kind == "newsletter" and fallback:
            wanted.add(fallback)
        picked = []
        for uid, h in imap.fetch_headers(sc, imap.all_uids(sc)):
            if a.domain and h["domain"] not in a.domain:
                continue
            if any(k.lower() in h["subject"].lower() for k in a.keep):
                continue
            if mapping:
                target = mapping.get(h["domain"])
                wanted = {target} if target else set()
            else:
                target = rules.classify(h, folders, fallback).folder
            if target in wanted:
                picked.append((uid, h, target))
        if a.limit:
            picked = picked[:a.limit]
        print(f"{a.account} INBOX -> {target_addr}: {len(picked)} messages")
        for t, n in Counter(t for _, _, t in picked).most_common():
            print(f"  {n:5}  {t}")
        for uid, h, t in picked[:10]:
            print(f"  {h['date'][:10] if h['date'] else '?'}  {h['from'][:35]:35}  {h['subject'][:50]}  -> {t}")
        if len(picked) > 10:
            print(f"  ... and {len(picked) - 10} more")
        if not a.execute or not picked:
            if not a.execute:
                print("dry run, nothing changed. Add --execute to carry it out.")
            return

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log = open(LOG_DIR / f"{datetime.now():%Y-%m-%d}.jsonl", "a")
        same = src.address == dst.address
        moved = appended = skipped = 0

        local = [x for x in picked if same or x[2] == LOCAL_FOLDER]
        picked = [x for x in picked if x not in local]
        if local:
            for t in {t for _, _, t in local}:
                ensure_folder(sc, t, True)
            select_rw(sc, "INBOX")
            for uid, h, t in local:
                typ, data = sc.uid("MOVE", uid, imap.quote(encode_folder(t)))
                ok = typ == "OK"
                log.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "action": "move",
                                      "account": src.address, "uid": uid, "message_id": h["message_id"],
                                      "to": t, "ok": ok}) + "\n")
                moved += ok
            print(f"moved within {src.address}: {moved} of {len(local)}")
            moved = 0
            log.flush()
        if not picked:
            return

        with imap.connect(dst) as dc:
            ensure_folder(sc, DONE_FOLDER, True)
            for t in {t for _, _, t in picked}:
                ensure_folder(dc, t, True)
            select_rw(sc, "INBOX")
            selected = None
            for uid, h, t in sorted(picked, key=lambda x: x[2]):
                if t != selected:
                    imap.select(dc, encode_folder(t))
                    selected = t
                entry = {"ts": datetime.now().isoformat(timespec="seconds"), "account": src.address, "uid": uid,
                         "message_id": h["message_id"], "to": f"{dst.address}:{t}",
                         "subject": h["subject"][:80]}
                if h["message_id"] and already_there(dc, h["message_id"]):
                    entry["append"] = "already there"
                    skipped += 1
                else:
                    raw, flags, date = fetch_full(sc, uid)
                    typ, data = dc.append(imap.quote(encode_folder(t)), flags, date, raw)
                    if typ != "OK":
                        entry["append"] = f"failed: {data}"
                        log.write(json.dumps(entry) + "\n")
                        print(f"  append failed, original stays: {h['subject'][:60]}")
                        continue
                    m = re.search(rb"APPENDUID (\d+) (\d+)", data[0] or b"")
                    entry["append"] = "ok"
                    entry["target_uid"] = m.group(2).decode() if m else None
                    appended += 1
                typ, data = sc.uid("MOVE", uid, imap.quote(DONE_FOLDER))
                entry["original"] = f"moved to {DONE_FOLDER}" if typ == "OK" else f"move failed: {data}"
                moved += typ == "OK"
                log.write(json.dumps(entry) + "\n")
                log.flush()
        print(f"appended {appended}, already there {skipped}, originals moved to {DONE_FOLDER}: {moved} "
              f"of {len(picked)}. Log: {log.name}")


if __name__ == "__main__":
    main()
