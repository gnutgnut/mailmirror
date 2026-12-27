import base64
import hashlib
import os
import subprocess
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from unittest.mock import Mock

import pytest

from mailmirror import engine as e
from mailmirror import gmail, source
from mailmirror.source import Problem


def message(subject="Résumé", mid="<test@example.org>"):
    m = EmailMessage(policy=SMTP)
    m["Subject"] = subject
    m["From"] = "Alice <alice@example.org>"
    m["To"] = "bob@example.org"
    m["Bcc"] = "hidden@example.org"
    m["Date"] = "Tue, 1 Jan 2019 00:00:00 +0100"
    if mid:
        m["Message-ID"] = mid
    m.set_content("héllo")
    m.add_alternative("<b>你好</b>", subtype="html")
    m.add_attachment(
        b"\x00\xff", maintype="application", subtype="octet-stream", filename="café"
    )
    return m.as_bytes()


class Client:
    version = 1

    def __init__(self):
        self.data = {"INBOX": {1: message()}}

    def list_folders(self):
        return [([], b".", x) for x in self.data]

    def has_capability(self, c):
        return False

    def select_folder(self, name, readonly):
        assert readonly
        self.name = name
        return {b"UIDVALIDITY": self.version}

    def search(self, criteria):
        return list(self.data[self.name])

    def fetch(self, ids, items):
        uid = ids[0]
        if uid not in self.data[self.name]:
            return {}
        raw = self.data[self.name][uid]
        if items == ["RFC822.SIZE"]:
            return {uid: {b"RFC822.SIZE": len(raw)}}
        assert items == ["BODY.PEEK[]"]
        return {uid: {b"BODY[]": raw}}


@pytest.fixture
def env(tmp_path):
    db = e.database(tmp_path / "db")
    c = source.load(Path(source.__file__).with_name("example.yaml"))
    s = c["sources"]["flexcom"]
    e.bind(db, "one", s, c["destinations"]["personal"])
    client = Client()
    g = Mock()
    g.insert.return_value = "g1"
    g.label_ids.side_effect = lambda x: [x]

    def cycle():
        assert not e.scan(db, "one", s, client)
        e.batch(db, "one", client, g, c)
        return e.stats(db, "one")

    return db, c, s, client, g, cycle


def test_copy_reset_and_raw(env):
    db, c, s, i, g, cycle = env
    raw = i.data["INBOX"][1]
    assert cycle()["imported"] == 1
    g.insert.assert_called_once_with(raw, "dateHeader", ["External/Flexcom/Inbox"])
    i.data["Projects.日本"] = {2: raw}
    assert cycle()["dedup"] == 1
    g.attach.assert_called_with("g1", ["External/Flexcom/Projects/日本"])
    i.version = 2
    assert cycle()["dedup"] == 3
    assert g.insert.call_count == 1


@pytest.mark.parametrize("mid", [None, "bad", "<duplicate@test>"])
def test_mid(env, mid):
    db, c, s, i, g, cycle = env
    i.data["INBOX"] = {1: message("A", mid), 2: message("B", mid)}
    assert cycle()["imported"] == 2
    assert g.insert.call_count == 2


@pytest.mark.parametrize("raw", [b"Date: bad\r\n\r\nx", b"\r\nx"])
def test_dates(raw):
    assert gmail.metadata(raw) == (None, "receivedTime")


@pytest.mark.parametrize(
    "code,terminal,status",
    [
        ("quota_or_permission", False, "queued"),
        ("gmail_400", True, "failed"),
        ("oauth", False, "queued"),
        ("ambiguous", False, "ambiguous"),
    ],
)
def test_failures(env, code, terminal, status):
    db, c, s, i, g, cycle = env
    g.insert.side_effect = Problem(code, terminal)
    if status == "queued":
        with pytest.raises(Problem):
            cycle()
        assert db.execute("select due from jobs").fetchone()[0] > e.now()
    else:
        cycle()
    assert e.stats(db, "one")[status] == 1
    cycle()
    assert g.insert.call_count == 1


def test_crash(env):
    db, c, s, i, g, cycle = env
    g.insert.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        cycle()
    path = db.execute("pragma database_list").fetchone()[2]
    db.close()
    db = e.database(path)
    i.data["Sent"] = {3: i.data["INBOX"][1]}
    e.scan(db, "one", s, i)
    e.batch(db, "one", i, g, c)
    assert e.stats(db, "one")["ambiguous"] == 2
    g.match.return_value = None
    e.reconcile(db, "one", g)
    assert e.stats(db, "one")["ambiguous"] == 2
    g.match.return_value = "verified"
    e.reconcile(db, "one", g)
    assert e.stats(db, "one")["reconciled"] == 2
    assert g.insert.call_count == 1


def test_isolation(env):
    db, c, s, i, g, cycle = env
    cycle()
    other = dict(s, destination="two")
    e.bind(db, "two", other, {"email": "other@example.org"})
    e.scan(db, "two", other, i)
    e.batch(db, "two", i, g, c)
    assert g.insert.call_count == 2
    with pytest.raises(Problem):
        e.bind(db, "one", other, {"email": "other@example.org"})


def test_priority(env):
    db, c, s, i, g, cycle = env
    c["batch"] = 1
    i.data["INBOX"][2] = message()
    assert cycle()["queued"] == 1
    i.data["Sent"] = {1: message()}
    cycle()
    assert g.insert.call_args.args[0] == i.data["Sent"][1]


def test_disappeared(env):
    db, c, s, i, g, cycle = env
    e.scan(db, "one", s, i)
    i.data["INBOX"].clear()
    e.batch(db, "one", i, g, c)
    assert e.stats(db, "one")["errors"] == {"gone": 1}


def test_oversize(env):
    db, c, s, i, g, cycle = env
    c["max_bytes"] = 10
    assert cycle()["errors"] == {"oversize": 1}
    g.insert.assert_not_called()


def test_filter(env):
    db, c, s, i, g, cycle = env
    i.list_folders = lambda: [
        ([b"\\Junk"], b".", "Unknown"),
        ([], b".", "Trash.Sub"),
        ([b"\\Sent"], b".", "Enviados"),
    ]
    assert list(source.folders(i, s)) == [("Enviados", "Sent")]


def test_cli(tmp_path):
    def invoke(*args):
        return subprocess.run(
            ["mailmirror", *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONPATH=str(tmp_path)),
        )

    assert invoke("init").returncode == 0
    assert invoke("validate-config").returncode == 0
    (tmp_path / "sitecustomize.py").write_text("""
from contextlib import nullcontext
from mailmirror import cli
class Fake:
    def has_capability(self,c): return False
    def list_folders(self): return [([],b'/', 'private')]
    def select_folder(self,name,readonly):
        assert readonly
        return {b'UIDVALIDITY':1}
    def search(self,c): return [1]
    def fetch(self,ids,x):
        return {1:{b'RFC822.SIZE':3,b'BODY[]':b'abc'}}
cli.source.connect=lambda s:nullcontext(Fake())
def forbidden(*a,**k): raise AssertionError()
cli.Gmail=forbidden
""")
    p = invoke("dry-run", "--source", "flexcom")
    assert (
        p.returncode == 0
        and '"sampled": 1' in p.stdout
        and '"estimated_raw_bytes": 3' in p.stdout
        and "private" not in p.stdout
    )
    assert not (tmp_path / "state").exists()
    with (tmp_path / "config.yaml").open("a") as f:
        f.write("unknown: yes\n")
    assert invoke("validate-config").returncode != 0


def test_adapter(monkeypatch):
    g = gmail.Gmail.__new__(gmail.Gmail)
    g.api = gmail.build("gmail", "v1", credentials=gmail.AnonymousCredentials()).users()
    g.creds = Mock(valid=True, token="fake")
    raw = message()
    transport = Mock(return_value=Mock(status_code=200, json=lambda: {"id": "ok"}))
    monkeypatch.setattr(gmail.requests.Session, "request", transport)
    assert g.insert(raw, "dateHeader", ["X"]) == "ok"
    import json

    body = json.loads(transport.call_args.kwargs["data"])
    assert base64.urlsafe_b64decode(body["raw"]) == raw and body["labelIds"] == ["X"]
    assert "internalDateSource=dateHeader" in transport.call_args.args[1]
    g.attach("ok", ["Y"])
    assert json.loads(transport.call_args.kwargs["data"]) == {"addLabelIds": ["Y"]}
    transport.return_value.status_code = 503
    with pytest.raises(Problem) as exc:
        g.insert(raw, "dateHeader", [])
    assert exc.value.code == "ambiguous" and transport.call_count == 3


def test_refresh():
    g = gmail.Gmail.__new__(gmail.Gmail)
    g.creds = Mock(valid=False)
    g.creds.refresh.side_effect = ValueError("sensitive")
    with pytest.raises(Problem) as exc:
        g.ready()
    assert exc.value.code == "oauth"


@pytest.mark.parametrize("reason", ["gone", "folder_unavailable", "outside_bounds"])
def test_missing_between_polls(env, reason):
    db, c, s, i, g, cycle = env
    e.scan(db, "one", s, i)
    if reason == "gone":
        i.data["INBOX"].clear()
    if reason == "folder_unavailable":
        i.data.clear()
    if reason == "outside_bounds":
        s["since"] = "2020-01-01"
        i.search = lambda criteria: [1] if criteria == ["ALL"] else []
    assert cycle()["errors"] == {reason: 1}
    g.insert.assert_not_called()


def test_identity(monkeypatch, tmp_path):
    token = tmp_path / "t"
    monkeypatch.setattr(
        gmail.Credentials,
        "from_authorized_user_file",
        Mock(return_value=Mock(valid=True)),
    )
    monkeypatch.setattr(
        gmail.Gmail, "call", lambda *args: {"emailAddress": "wrong@example.org"}
    )
    with pytest.raises(Problem) as exc:
        gmail.Gmail({"email": "right@example.org"}, token)
    assert exc.value.code == "identity" and not token.exists()


def test_strict_match():
    g = gmail.Gmail.__new__(gmail.Gmail)
    g.api = Mock()
    g.call = Mock(
        side_effect=[
            {"messages": [{"id": "1"}, {"id": "2"}]},
            {"raw": "YQ=="},
            {"raw": "Yg=="},
        ]
    )
    assert g.match(hashlib.sha256(b"b").hexdigest(), "<id@test>") == "2"
    g.call = Mock(return_value={"raw": "YQ=="})
    assert not g.match(hashlib.sha256(b"b").hexdigest(), None, "1")
    assert not g.match("abc", None)


def test_sync_cli(env, tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext

    from mailmirror import cli

    db, c, s, i, g, cycle = env
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(source, "connect", lambda s: nullcontext(i))
    monkeypatch.setattr(cli, "Gmail", lambda d, path: g)
    for command in ["init", "sync", "sync", "health", "status"]:
        monkeypatch.setattr("sys.argv", ["mailmirror", command])
        assert cli.main() == 0
    assert g.insert.call_count == 1
    output = capsys.readouterr().out
    assert (
        "example.org" not in output
        and "INBOX" not in output
        and '"imported": 1' in output
    )


def test_special_use(env):
    db, c, s, i, g, cycle = env
    i.has_capability = lambda c: True
    i._imap = Mock()
    i._imap._simple_command.return_value = ("OK", [])
    i._imap._untagged_response.return_value = ("OK", [b'(\\Sent) "/" "Enviados"'])
    i.folder_encode = True
    i._proc_folder_list = lambda data: source.IMAPClient._proc_folder_list(i, data)
    assert list(source.folders(i, s)) == [("Enviados", "Sent")]


def test_retry_limit(env):
    db, c, s, i, g, cycle = env
    g.label_ids.side_effect = Problem("gmail_network")
    for _ in range(6):
        with db:
            db.execute("UPDATE jobs SET due=0")
        with pytest.raises(Problem):
            cycle()
    assert cycle()["failed"] == 1
    g.insert.assert_not_called()


@pytest.mark.parametrize(
    "size,bodies,limit,code",
    [
        (3, [b"abc"], 10, None),
        (9, [b"abc", b"abc"], 10, None),
        (9, [b"abc", b"abd"], 10, "size_mismatch"),
        (9, [b""], 10, "size_mismatch"),
        (2, [b"abcdef", b"abcdef"], 5, "oversize"),
    ],
)
def test_estimated_size(size, bodies, limit, code):
    client = Mock()
    client.fetch.side_effect = [{1: {b"RFC822.SIZE": size}}] + [
        {1: {b"BODY[]": b}} for b in bodies
    ]
    if code:
        with pytest.raises(source.Problem) as caught:
            source.fetch(client, 1, limit)
        assert caught.value.code == code
    else:
        assert source.fetch(client, 1, limit) == bodies[0]
    assert client.fetch.call_count == 1 + len(bodies)


def test_gmail_trace_header():
    trace = (
        b"Received: from 123456\r\n\tnamed unknown\r\n\tby gmailapi.google.com\r\n"
        b"\twith HTTPREST;\r\n\tMon, 6 Jan 2014 20:20:15 +0000\r\n"
    )
    original = b"Received: from relay\r\n\tby host\r\nSubject: x\r\n\r\nbody"
    digest = hashlib.sha256(original).hexdigest()
    assert gmail.same(original, digest)
    assert gmail.same(trace + original, digest)
    assert not gmail.same(trace + original + b"!", digest)
    assert not gmail.same(trace + trace + original, digest)
    assert not gmail.same(b"X-Other: 1\r\n" + trace + original, digest)
    assert not gmail.same(b"Received: from other\r\n\tby host\r\n" + original, digest)
