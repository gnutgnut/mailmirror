import hashlib
import json
import sqlite3
import time

from . import source
from .gmail import metadata
from .source import Problem


def now():
    return int(time.time())


def database(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS accounts(
      src TEXT PRIMARY KEY, dst TEXT, identity TEXT, good INTEGER, heartbeat INTEGER,
      error TEXT, failures INTEGER DEFAULT 0, generation INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS jobs(
      id INTEGER PRIMARY KEY, src TEXT,dst TEXT,folder TEXT,validity INTEGER,uid INTEGER,
      path TEXT, generation INTEGER, created INTEGER, updated INTEGER,
      status TEXT DEFAULT 'queued',attempts INTEGER DEFAULT 0,due INTEGER DEFAULT 0,
      error TEXT,mid TEXT,digest TEXT,gid TEXT,mode TEXT,
      UNIQUE(src,dst,folder,validity,uid));
    CREATE INDEX IF NOT EXISTS queue ON jobs(src,status,due);
    CREATE INDEX IF NOT EXISTS content ON jobs(src,dst,digest);
    CREATE TABLE IF NOT EXISTS objects(
      src TEXT,dst TEXT,digest TEXT,gid TEXT,owner INTEGER,created INTEGER,
      PRIMARY KEY(src,dst,digest));
    """)
    return db


def bind(db, key, s, d):
    dst = s["destination"]
    identity = hashlib.sha256(
        json.dumps([s["host"], s["port"], s["user"], dst, d["email"].lower()]).encode()
    ).hexdigest()
    with db:
        db.execute(
            "INSERT OR IGNORE INTO accounts(src,dst,identity) VALUES(?,?,?)",
            (key, dst, identity),
        )
        if (
            db.execute("SELECT identity FROM accounts WHERE src=?", (key,)).fetchone()[
                0
            ]
            != identity
        ):
            raise Problem("config_identity", True)


def scan(db, key, s, client):
    generation = db.execute(
        "SELECT generation+1 FROM accounts WHERE src=?", (key,)
    ).fetchone()[0]
    with db:
        db.execute("UPDATE accounts SET generation=? WHERE src=?", (generation, key))
    db.execute("CREATE TEMP TABLE IF NOT EXISTS active(id INTEGER PRIMARY KEY)")
    with db:
        db.execute("DELETE FROM active")
    errors = False
    seen = set()
    for folder, label in source.folders(client, s):
        seen.add(folder)
        try:
            validity = source.select(client, folder)
            uids = source.search(client, s)
        except Exception:
            errors = True
            continue
        stamp = now()
        with db:
            db.execute(
                """UPDATE jobs SET status='failed',error='uid_reset',updated=?
              WHERE src=? AND folder=? AND validity!=? AND status='queued'""",
                (stamp, key, folder, validity),
            )
            db.executemany(
                """INSERT OR IGNORE INTO jobs(src,dst,folder,validity,uid,path,generation,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    (
                        key,
                        s["destination"],
                        folder,
                        validity,
                        uid,
                        s["label"] + "/" + label,
                        generation,
                        stamp,
                        stamp,
                    )
                    for uid in uids
                ),
            )
            db.executemany(
                """INSERT OR IGNORE INTO active SELECT id FROM jobs
              WHERE src=? AND dst=? AND folder=? AND validity=? AND uid=? AND status='queued'""",
                ((key, s["destination"], folder, validity, uid) for uid in uids),
            )
            db.execute("UPDATE accounts SET heartbeat=? WHERE src=?", (stamp, key))
        # Under date filters a missing UID may simply be out of range.
        missing = db.execute(
            """SELECT id,uid FROM jobs WHERE src=? AND folder=?
          AND validity=? AND status='queued' AND id NOT IN active""",
            (key, folder, validity),
        ).fetchall()
        if missing:
            present = (
                set(client.search(["ALL"]))
                if ("since" in s or "before" in s)
                else set()
            )
            with db:
                for row in missing:
                    reason = "outside_bounds" if row["uid"] in present else "gone"
                    db.execute(
                        "UPDATE jobs SET status='failed',error=?,updated=? WHERE id=?",
                        (reason, now(), row["id"]),
                    )
    with db:
        for row in db.execute(
            "SELECT DISTINCT folder FROM jobs WHERE src=? AND status='queued'", (key,)
        ).fetchall():
            if row[0] not in seen:
                db.execute(
                    "UPDATE jobs SET status='failed',error='folder_unavailable',updated=? WHERE src=? AND folder=? AND status='queued'",
                    (now(), key, row[0]),
                )
    return errors


def fail(db, row, problem):
    n = row["attempts"] + 1
    status = "failed" if problem.terminal or n >= 6 else "queued"
    with db:
        db.execute(
            "UPDATE jobs SET status=?,attempts=?,due=?,error=?,updated=? WHERE id=?",
            (
                status,
                n,
                now() + min(3600, 30 * 2 ** min(n, 7)),
                problem.code,
                now(),
                row["id"],
            ),
        )


def finish(db, row, gid, status):
    db.execute(
        "UPDATE jobs SET status=?,gid=?,error=NULL,updated=? WHERE id=?",
        (status, gid, now(), row["id"]),
    )


def process(db, row, client, gmail, limit):
    if source.select(client, row["folder"]) != row["validity"]:
        raise Problem("uid_reset", True)
    raw = source.fetch(client, row["uid"], limit)
    digest = hashlib.sha256(raw).hexdigest()
    mid, mode = metadata(raw)
    key = row["src"], row["dst"], digest
    with db:
        db.execute(
            "UPDATE jobs SET mid=?,digest=?,mode=?,updated=? WHERE id=?",
            (mid, digest, mode, now(), row["id"]),
        )
    obj = db.execute(
        "SELECT gid FROM objects WHERE src=? AND dst=? AND digest=?", key
    ).fetchone()
    if obj and not obj[0]:
        with db:
            db.execute(
                "UPDATE jobs SET status='ambiguous',error='ambiguous',updated=? WHERE id=?",
                (now(), row["id"]),
            )
        return
    ids = gmail.label_ids(row["path"])
    if obj:
        gmail.attach(obj[0], ids)
        with db:
            finish(db, row, obj[0], "dedup")
        return
    gmail.ready()
    # Commit intent BEFORE crossing the network. Crash at any later
    # instruction leaves a durable fence against automatic replay.
    with db:
        db.execute(
            "INSERT INTO objects VALUES(?,?,?,NULL,?,?)", (*key, row["id"], now())
        )
        db.execute(
            "UPDATE jobs SET status='ambiguous',error='ambiguous',updated=? WHERE id=?",
            (now(), row["id"]),
        )
    try:
        gid = gmail.insert(raw, mode, ids)
    except Problem as p:
        if p.code != "ambiguous":
            with db:
                db.execute(
                    "DELETE FROM objects WHERE src=? AND dst=? AND digest=?", key
                )
                fail(db, row, p)
        return
    with db:
        db.execute(
            "UPDATE objects SET gid=? WHERE src=? AND dst=? AND digest=?", (gid, *key)
        )
        finish(db, row, gid, "imported")


def batch(db, key, client, gmail, c):
    # Reserve one slot for the oldest pending job when possible.
    params = (key, now())
    query = "SELECT * FROM jobs WHERE src=? AND status='queued' AND due<=? AND id IN active ORDER BY "
    rows = db.execute(
        query + "generation DESC,uid DESC,id LIMIT ?", (*params, c["batch"])
    ).fetchall()
    if len(rows) > 1:
        oldest = db.execute(query + "id LIMIT 1", params).fetchone()
        if oldest["id"] not in {x["id"] for x in rows}:
            rows[-1] = oldest
    for row in rows:
        try:
            process(db, row, client, gmail, c["max_bytes"])
        except sqlite3.Error:
            raise
        except Exception as exc:
            state = db.execute(
                "SELECT status FROM jobs WHERE id=?", (row["id"],)
            ).fetchone()[0]
            if state == "ambiguous":
                raise Problem("ambiguous") from None
            p = exc if isinstance(exc, Problem) else Problem("imap_or_adapter")
            fail(db, row, p)
            if not p.terminal:
                raise p from None
        with db:
            db.execute("UPDATE accounts SET heartbeat=? WHERE src=?", (now(), key))
        error = db.execute(
            "SELECT error FROM jobs WHERE id=?", (row["id"],)
        ).fetchone()[0]
        if error in ("oauth", "quota_or_permission"):
            raise Problem(error)
    return len(rows)


def reconcile(db, key, gmail, job=None, gid=None):
    rows = db.execute(
        """SELECT * FROM jobs WHERE src=? AND status='ambiguous'
       AND (? IS NULL OR id=?) ORDER BY updated,id LIMIT 50""",
        (key, job, job),
    ).fetchall()
    if job and not rows:
        raise Problem("unknown_job")
    for row in rows:
        objkey = key, row["dst"], row["digest"]
        known = db.execute(
            "SELECT gid FROM objects WHERE src=? AND dst=? AND digest=?", objkey
        ).fetchone()[0]
        match = known or gmail.match(row["digest"], row["mid"], gid)
        if match:
            gmail.attach(match, gmail.label_ids(row["path"]))
            with db:
                db.execute(
                    "UPDATE objects SET gid=? WHERE src=? AND dst=? AND digest=?",
                    (match, *objkey),
                )
                finish(db, row, match, "reconciled")
        else:
            with db:
                db.execute("UPDATE jobs SET updated=? WHERE id=?", (now(), row["id"]))


def stats(db, key):
    a = db.execute(
        "SELECT good,heartbeat,error,failures FROM accounts WHERE src=?", (key,)
    ).fetchone()
    result = (
        dict(a)
        if a
        else dict(good=None, heartbeat=None, error="uninitialized", failures=0)
    )
    counts = dict.fromkeys(
        ["queued", "imported", "dedup", "reconciled", "failed", "ambiguous"], 0
    )
    counts.update(
        dict(
            db.execute(
                "SELECT status,count(*) FROM jobs WHERE src=? GROUP BY status", (key,)
            )
        )
    )
    total = sum(counts.values())
    remaining = sum(counts[k] for k in ["failed", "ambiguous", "queued"])
    oldest = db.execute(
        "SELECT min(created) FROM jobs WHERE src=? AND status='queued'", (key,)
    ).fetchone()[0]
    errors = dict(
        db.execute(
            "SELECT error,count(*) FROM jobs WHERE src=? AND error IS NOT NULL GROUP BY error",
            (key,),
        )
    )
    holds = [
        x[0]
        for x in db.execute(
            "SELECT id FROM jobs WHERE src=? AND status='ambiguous' LIMIT 20", (key,)
        )
    ]
    return dict(
        **result,
        **counts,
        discovered=total,
        remaining=remaining,
        progress_pct=round(100 * (total - remaining) / total, 2) if total else 100,
        lag_seconds=now() - (oldest or now()),
        errors=errors,
        held_jobs=holds,
    )
