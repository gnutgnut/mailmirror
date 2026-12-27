import os
import re
import ssl
from contextlib import contextmanager
from datetime import date
from fnmatch import fnmatchcase
from pathlib import Path

import yaml
from imapclient import IMAPClient


class Problem(Exception):
    def __init__(self, code, terminal=False):
        self.code, self.terminal = code, terminal


def check(condition):
    if not condition:
        raise ValueError("config")


def string(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        check(len(mapping) == len(node.value))
        return mapping


def load(path):
    c = yaml.load(Path(path).read_text(), Loader=UniqueLoader)
    check(
        set(c)
        <= set(
            "state poll_seconds batch max_bytes webhook_file metrics_port destinations sources".split()
        )
    )
    check(string(c["state"]))
    if "webhook_file" in c:
        check(string(c["webhook_file"]))
    for key, default, lo, hi in [
        ("poll_seconds", 300, 5, 86400),
        ("batch", 50, 1, 10000),
        ("max_bytes", 25000000, 1, 100000000),
        ("metrics_port", 0, 0, 65535),
    ]:
        v = c.setdefault(key, default)
        check(type(v) is int and lo <= v <= hi)
    for group in ["sources", "destinations"]:
        check(
            isinstance(c[group], dict)
            and c[group]
            and all(re.fullmatch("[a-zA-Z0-9_-]+", k) for k in c[group])
        )
    accounts = set()
    for d in c["destinations"].values():
        check(
            set(d) == {"email", "client"}
            and string(d["client"])
            and re.fullmatch(r"[^@\s]+@[^@\s]+", d["email"])
        )
        check(d["email"].lower() not in accounts)
        accounts.add(d["email"].lower())
    pairs = set()
    for s in c["sources"].values():
        check(
            set(s)
            <= set(
                "host port user password_file password_env destination label include exclude exclude_standard since before".split()
            )
        )
        check(
            s["destination"] in c["destinations"]
            and string(s["label"])
            and all(s["label"].split("/"))
        )
        check(
            re.fullmatch(r"[^@\s]+@[^@\s]+", s["user"])
            and string(s.setdefault("host", "mail.livemail.co.uk"))
        )
        pair = (s["host"].lower(), s["user"], s["destination"])
        check(pair not in pairs)
        pairs.add(pair)
        check(type(s.setdefault("port", 993)) is int and 1 <= s["port"] <= 65535)
        check(("password_file" in s) ^ ("password_env" in s))
        check(string(s.get("password_file", s.get("password_env"))))
        check(type(s.setdefault("exclude_standard", True)) is bool)
        for key, default in [("include", ["*"]), ("exclude", [])]:
            rules = s.setdefault(key, default)
            check(isinstance(rules, list) and all(map(string, rules)))
        for key in ["since", "before"]:
            if key in s:
                s[key] = date.fromisoformat(str(s[key]))
        check(s.get("since", date.min) < s.get("before", date.max))
    return c


def folders(client, s):
    listing = client.list_folders()
    if client.has_capability("SPECIAL-USE") and client.has_capability("LIST-EXTENDED"):
        # IMAPClient has no public RETURN options. Fixed command, no user arguments.
        im = client._imap
        typ, data = im._simple_command("LIST", '""', '"*"', "RETURN", "(SPECIAL-USE)")
        if typ == "OK":
            listing = client._proc_folder_list(
                im._untagged_response(typ, data, "LIST")[1]
            )
    for flags, delimiter, name in listing:
        flags = {x.decode().lower().lstrip(chr(92)) for x in flags}
        if flags & {"noselect", "nonexistent"}:
            continue
        parts = name.split(delimiter.decode()) if delimiter else [name]
        path = "/".join(parts)
        if not any(fnmatchcase(path, p) for p in s["include"]) or any(
            fnmatchcase(path, p) for p in s["exclude"]
        ):
            continue
        blocked = {
            "draft",
            "drafts",
            "spam",
            "junk",
            "junk email",
            "junk e-mail",
            "trash",
            "deleted",
            "deleted items",
            "deleted messages",
            "bin",
        }
        if s["exclude_standard"] and (
            flags & blocked or any(p.casefold() in blocked for p in parts)
        ):
            continue
        role = next((r for r in ["sent", "archive", "inbox"] if r in flags), None)
        if not role and (
            len(parts) == 1 or (len(parts) == 2 and parts[0].upper() == "INBOX")
        ):
            role = {
                "sent items": "sent",
                "sent mail": "sent",
                "sent": "sent",
                "archive": "archive",
                "inbox": "inbox",
            }.get(parts[-1].casefold())
        yield name, role.title() if role else path


@contextmanager
def connect(s):
    secret = (
        Path(s["password_file"]).read_text().rstrip("\r\n")
        if "password_file" in s
        else os.environ[s["password_env"]]
    )
    with IMAPClient(
        s["host"],
        port=s["port"],
        ssl=True,
        ssl_context=ssl.create_default_context(),
        timeout=40,
        use_uid=True,
    ) as client:
        client.login(s["user"], secret)
        yield client


def select(client, name):
    return int(client.select_folder(name, readonly=True)[b"UIDVALIDITY"])


def search(client, s):
    criteria = ["ALL"]
    for key in ("since", "before"):
        if key in s:
            criteria.extend([key.upper(), s[key]])
    return client.search(criteria)


def fetch(client, uid, limit):
    meta = client.fetch([uid], ["RFC822.SIZE"]).get(uid)
    if meta is None:
        raise Problem("gone", True)
    size = meta[b"RFC822.SIZE"]
    if size > limit:
        raise Problem("oversize", True)
    raw = body(client, uid)
    # Exchange reports an estimated RFC822.SIZE, so a mismatch alone does not
    # prove corruption. Accept it only if a second fetch is byte-identical.
    if not raw or (len(raw) != size and body(client, uid) != raw):
        raise Problem("size_mismatch")
    if len(raw) > limit:
        raise Problem("oversize", True)
    return raw


def body(client, uid):
    msg = client.fetch([uid], ["BODY.PEEK[]"]).get(uid)
    if msg is None:
        raise Problem("gone", True)
    return msg[b"BODY[]"]
