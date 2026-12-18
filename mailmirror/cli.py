import argparse
import fcntl
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests

from . import engine as e
from . import source
from .gmail import Gmail
from .source import Problem


def emit(event, **fields):
    print(json.dumps(dict(time=e.now(), event=event, **fields)), flush=True)


def metrics(port, cache):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path != "/metrics":
                self.send_error(404)
                return
            lines = [
                f'mailmirror_{k}{{source="{key}"}} {v}\n'
                for key, s in cache.copy().items()
                for k, v in s.items()
                if isinstance(v, (int, float))
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.end_headers()
            self.wfile.write("".join(lines).encode())

    server = HTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def alert(c, reason):
    if not c.get("webhook_file"):
        return
    try:
        url = Path(c["webhook_file"]).read_text().strip()
        if not url.startswith("https://"):
            raise ValueError
        with requests.Session() as session:
            session.trust_env = False
            with session.post(
                url,
                json={"service": "mailmirror", "event": reason},
                timeout=5,
                allow_redirects=False,
                stream=True,
            ) as r:
                if not 200 <= r.status_code < 300:
                    raise ValueError
    except Exception:
        emit("alert_failed")


def preview(key, s, c, dry):
    count = sample = large = estimate = 0
    with source.connect(s) as client:
        for i, (name, label) in enumerate(source.folders(client, s), 1):
            source.select(client, name)
            uids = source.search(client, s)
            count += len(uids)
            emit(
                "folder",
                source=key,
                index=i,
                count=len(uids),
                **(
                    {"folder": name, "target": s["label"] + "/" + label}
                    if c.get("show")
                    else {}
                ),
            )
            if dry:
                for start in range(0, len(uids), 200):
                    chunk = uids[start : start + 200]
                    sizes = client.fetch(chunk, ["RFC822.SIZE"])
                    for uid in chunk:
                        if uid not in sizes:
                            raise Problem("preview_changed")
                        size = sizes[uid][b"RFC822.SIZE"]
                        estimate += size
                        large += int(size > c["max_bytes"])
                for uid in sorted(uids, reverse=True)[: c["batch"] - sample]:
                    try:
                        source.fetch(client, uid, c["max_bytes"])
                    except Problem as p:
                        if p.code != "oversize":
                            raise

                    sample += 1
    emit(
        "preview",
        source=key,
        discovered=count,
        estimated_raw_bytes=estimate if dry else None,
        sampled=sample,
        oversize=large,
        gmail_writes=0,
    )
    return bool(large)


def run(args, c):
    cmd = args.command
    keys = [args.source] if args.source else list(c["sources"])
    if not set(keys) <= set(c["sources"]):
        raise Problem("invalid_source")
    if (args.job or args.gmail_id) and (
        cmd != "reconcile" or not args.source or not args.job
    ):
        raise Problem("invalid_selection")
    if cmd == "validate-config":
        emit("valid")
        return 0
    if cmd in ("discover", "dry-run"):
        c["show"] = args.show_folders
        return int(
            any([preview(k, c["sources"][k], c, cmd == "dry-run") for k in keys])
        )
    state = Path(c["state"])
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if cmd not in ("status", "health"):
        lock = (state / "writer.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = e.database(state / "mirror.db")
    if cmd in ("status", "health"):
        bad = False
        for key in keys:
            info = e.stats(db, key)
            emit("status", source=key, **info)
            bad |= bool(
                info["error"]
                or info["failed"]
                or info["ambiguous"]
                or e.now() - (info["heartbeat"] or 0) > max(600, 3 * c["poll_seconds"])
            )
        return int(cmd == "health" and bad)
    cache = {}
    if cmd == "daemon" and c["metrics_port"]:
        metrics(c["metrics_port"], cache)
    authorized = set()
    while True:
        bad = False
        for key in keys:
            s = c["sources"][key]
            dst = s["destination"]
            d = c["destinations"][dst]
            token = state / (dst + ".json")
            if cmd == "auth":
                if dst not in authorized:
                    Gmail(d, token, True)
                    authorized.add(dst)
                    emit("authorized", source=key)
                continue
            e.bind(db, key, s, d)
            if cmd == "retry-failed":
                with db:
                    n = db.execute(
                        "UPDATE jobs SET status='queued',due=0,attempts=0,error=NULL,updated=? WHERE src=? AND status='failed' AND error NOT IN ('uid_reset','gone')",
                        (e.now(), key),
                    ).rowcount
                emit("requeued", source=key, count=n)
                continue
            error = None
            try:
                gmail = Gmail(d, token)
                if cmd == "reconcile":
                    e.reconcile(db, key, gmail, args.job, args.gmail_id)
                else:
                    with source.connect(s) as client:
                        if cmd == "doctor":
                            list(source.folders(client, s))
                            emit("connected", source=key)
                            continue
                        last = time.monotonic()
                        errors = e.scan(db, key, s, client)
                        while e.batch(db, key, client, gmail, c):
                            emit("progress", source=key, **e.stats(db, key))
                            if cmd != "backfill":
                                break
                            if time.monotonic() - last >= c["poll_seconds"]:
                                last = time.monotonic()
                                errors = e.scan(db, key, s, client) or errors
                        if errors:
                            error = "imap_scan"
            except sqlite3.Error:
                raise
            except Exception as exc:
                error = exc.code if isinstance(exc, Problem) else "imap_or_adapter"
            info = e.stats(db, key)
            error = error or ("unresolved" if info["errors"] else None)
            bad |= bool(error)
            if cmd in ("backfill", "daemon", "sync"):
                with db:
                    db.execute(
                        """UPDATE accounts SET heartbeat=?,error=?,
                     good=CASE WHEN ? IS NULL THEN ? ELSE good END,
                     failures=CASE WHEN ? IS NULL THEN 0 ELSE failures+1 END WHERE src=?""",
                        (e.now(), error, error, e.now(), error, key),
                    )
                info = e.stats(db, key)
                if (
                    (error in ("oauth", "identity") and info["failures"] == 1)
                    or info["failures"] == 3
                    or (info["failures"] and info["failures"] % 288 == 0)
                ):
                    alert(
                        c,
                        "authorization"
                        if error in ("oauth", "identity")
                        else "persistent_failure",
                    )
            cache[key] = info
            emit("result", source=key, operation_error=error, **info)
        if cmd != "daemon":
            return int(bad)
        time.sleep(c["poll_seconds"])


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices="init auth discover validate-config dry-run backfill sync daemon status retry-failed reconcile doctor health".split(),
    )
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--source")
    parser.add_argument("--show-folders", action="store_true")
    parser.add_argument("--job", type=int)
    parser.add_argument("--gmail-id")
    args = parser.parse_args()
    try:
        if args.command == "init":
            with open(args.config, "x") as f:
                f.write(Path(__file__).with_name("example.yaml").read_text())
            return 0
        try:
            c = source.load(args.config)
        except Exception:
            raise Problem("invalid_config") from None
        return run(args, c)
    except Exception as exc:
        emit(
            "error",
            code=exc.code if isinstance(exc, Problem) else "local_or_connection_error",
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
