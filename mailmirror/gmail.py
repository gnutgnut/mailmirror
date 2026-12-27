import base64
import hashlib
import os
import re
import tempfile
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
from google.auth.credentials import AnonymousCredentials
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from .source import Problem

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


# Gmail prepends exactly one folded trace header to messages inserted by API.
TRACE = re.compile(
    rb"Received: from [^\r\n]+\r\n[ \t]+named unknown\r\n"
    rb"[ \t]+by gmailapi\.google\.com\r\n[ \t]+with HTTPREST;"
    rb"[^\r\n]*\r\n(?:[ \t]+[^\r\n]*\r\n)*"
)


def same(raw, digest):
    """Whether Gmail's copy is the original, ignoring only its own header."""
    trace = TRACE.match(raw)
    copies = [raw, raw[trace.end() :]] if trace else [raw]
    return any(hashlib.sha256(x).hexdigest() == digest for x in copies)


def metadata(raw):
    headers = BytesHeaderParser().parsebytes(raw)
    mid = next((v for k, v in headers.raw_items() if k.lower() == "message-id"), None)
    try:
        if len(headers.get_all("date", [])) == 1 and parsedate_to_datetime(
            headers["date"]
        ):
            return mid, "dateHeader"
    except (IndexError, TypeError, ValueError, OverflowError):
        pass
    return mid, "receivedTime"


def save(path, credentials):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(credentials.to_json())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class Gmail:
    def __init__(self, d, path, authorize=False):
        self.path = path
        self.labels = None
        self.api = build(
            "gmail", "v1", credentials=AnonymousCredentials(), static_discovery=True
        ).users()
        try:
            if authorize:
                flow = InstalledAppFlow.from_client_secrets_file(d["client"], SCOPES)
                self.creds = flow.run_local_server(
                    host="127.0.0.1",
                    port=0,
                    prompt="consent",
                    access_type="offline",
                    authorization_prompt_message=None,
                    timeout_seconds=300,
                )
            else:
                self.creds = Credentials.from_authorized_user_file(str(path), SCOPES)
            if not self.creds.refresh_token:
                raise Problem("oauth")
            self.ready(persist=False)
            if (
                self.call(self.api.getProfile(userId="me"))["emailAddress"].casefold()
                != d["email"].casefold()
            ):
                raise Problem("identity", True)
            save(path, self.creds)
        except Problem:
            raise
        except Exception:
            raise Problem("oauth") from None

    def ready(self, persist=True):
        if not self.creds.valid:
            try:
                self.creds.refresh(Request())
                if persist:
                    save(self.path, self.creds)
            except Exception:
                raise Problem("oauth") from None

    def call(self, req, insert=False):
        self.ready()
        # Use the discovery client's serialized request with a single-shot
        # transport. httplib2 can internally replay a dropped POST.
        try:
            with requests.Session() as session:
                session.trust_env = False
                r = session.request(
                    req.method,
                    req.uri,
                    data=req.body,
                    headers={
                        "Authorization": "Bearer " + self.creds.token,
                        "Content-Type": "application/json",
                    },
                    timeout=(10, 60),
                    allow_redirects=False,
                )
            if 200 <= r.status_code < 300:
                return r.json()
        except Exception:
            raise Problem("ambiguous" if insert else "gmail_network") from None
        status = r.status_code
        if status == 401:
            raise Problem("oauth")
        if status in (403, 429):
            raise Problem("quota_or_permission")
        if status in (400, 404, 413, 422):
            raise Problem("gmail_" + str(status), True)
        raise Problem("ambiguous" if insert else "gmail_" + str(status))

    def label_ids(self, path):
        api = self.api.labels()
        if self.labels is None:
            self.labels = {
                x["name"]: x["id"]
                for x in self.call(api.list(userId="me"))["labels"]
                if x["type"] == "user"
            }
        ids = []
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            name = "/".join(parts[:i])
            if name not in self.labels:
                self.labels[name] = self.call(
                    api.create(userId="me", body={"name": name})
                )["id"]
            ids.append(self.labels[name])
        return ids

    def insert(self, raw, mode, ids):
        req = self.api.messages().insert(
            userId="me",
            internalDateSource=mode,
            body={"raw": base64.urlsafe_b64encode(raw).decode(), "labelIds": ids},
        )
        gid = self.call(req, insert=True).get("id")
        if not gid:
            raise Problem("ambiguous")
        return gid

    def attach(self, gid, ids):
        self.call(
            self.api.messages().modify(userId="me", id=gid, body={"addLabelIds": ids})
        )

    def match(self, digest, mid, gid=None):
        api = self.api.messages()
        if gid:
            candidates = [gid]
        elif mid and re.fullmatch(r"<[\w.+%-]+@[\w.-]+>", mid):
            page = self.call(
                api.list(
                    userId="me",
                    q="rfc822msgid:" + mid[1:-1],
                    includeSpamTrash=True,
                    maxResults=20,
                )
            )
            if page.get("nextPageToken"):
                return
            candidates = [x["id"] for x in page.get("messages", [])]
        else:
            return
        hits = []
        for candidate in candidates:
            raw = self.call(api.get(userId="me", id=candidate, format="raw"))["raw"]
            if same(base64.urlsafe_b64decode(raw + "==="), digest):
                hits.append(candidate)
        if len(hits) == 1:
            return hits[0]
