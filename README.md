# MailMirror

An append-only IMAP archive for personal Gmail. Python 3.13, IMAPClient, Google OAuth and Gmail API, SQLite, one worker. No inbound mail service, DNS, MX, client, forwarding or delivery changes. Nothing is sent. Gmail receives the original mail under user labels such as External/Flexcom/Inbox, Sent, Archive and Projects/2024. MailMirror requests neither INBOX nor UNREAD. Existing labels stay in place when source messages move or disappear.

**Start with the preview.** Gmail writes persist. Keep the state directory for the life of the mirror. Read [the design and failure model](ARCHITECTURE.md) before any live run. Offline tests cannot establish provider behavior.

## 1. Prepare a private directory

On Linux as a dedicated non-root user with Python 3.13 and Docker Compose v2, unpack and enter MailMirror. Run all commands from here. Paths are relative to the working directory. For headless hosts do the interactive authorization on a trusted Linux desktop with the same config and client, then securely copy just the resulting token into the host's state directory. Never replace an established database with a desktop copy.

```sh
umask 077
python3.13 -m venv .venv
. .venv/bin/activate
pip install .
mailmirror init
mkdir -p secrets state
chmod 700 secrets state
printf 'MM_UID=%s\nMM_GID=%s\n' "$(id -u)" "$(id -g)" > .env
```

init creates config.yaml once from [the example](mailmirror/example.yaml). Edit it locally. Use opaque account keys since they appear in JSON logs. The expected layout is

```
config.yaml              private YAML
secrets/flexcom          source password alone, no quotes
secrets/desktop.json     Google Desktop client download
secrets/hook             optional private HTTPS webhook URL
state/personal.json      generated Google token, includes client secret
state/mirror.db          generated sensitive metadata plus WAL sidecars
.env                     numeric Compose UID and GID
```

Create secrets with a private editor or secret manager. Use file mode 0600. Do not put secrets on command lines or in Git. The sample uses Fasthosts mail.livemail.co.uk over verified TLS on 993 with the full address as user. For environment injection replace password_file with password_env and pass that specific variable through Compose environment. File mounts avoid Docker environment inspection. The example binds directories so atomic token replacement works. Ensure the host owner matches the effective nonzero container UID/GID, including user namespace remapping. Keep config and secrets read-only to the container. Use local encrypted storage and restrict backups.

## 2. Review the route and preview

Keep one source and one destination for commissioning. Set the destination email to the exact primary address Google returns. Configure source credentials. Discover contacts only the configured IMAP host. The optional flag displays private folder names and target paths, so use a private terminal.

```sh
mailmirror validate-config
mailmirror discover --source flexcom --show-folders
```

[Fasthosts advertises IMAP4 for Hosted Exchange](https://www.fasthosts.co.uk/email-hosting/exchange-email) and [distinguishes it from standard IMAP](https://www.fasthosts.co.uk/blog/you-can-now-migrate-your-mailbox-for-free/). Confirm the product, configured IMAP endpoint and login support separately for each mailbox. Use read-only discovery and compare a known recent sent message in the provider’s server-side Sent folder with the client copy. Confirm it appears in the included IMAP Sent folder using a read-only viewer and check the archive after expansion. Local-only Sent items cannot be mirrored. Treat coverage as unverified until each mailbox passes.

For the first test set include to ["INBOX"] or one exact discovered path without glob characters, batch to 1 and since/before to quoted ISO dates covering a small known sample. Since is inclusive and before exclusive. Use a folder and interval with exactly one known message. Standard exclusions cover common drafts, spam, junk and deleted names and server flags. Add local names to exclude. Setting exclude_standard to false disables this protection. Check the actual preview.

```sh
mailmirror dry-run --source flexcom --show-folders
```

Dry-run sums RFC822.SIZE for every included occurrence in chunks of 200 (estimated_raw_bytes). This estimate counts copies multiple times and excludes future mail and Gmail overhead. A changing mailbox may require another preview. **Before the pilot and again before full backfill, check available storage on each destination** and allow generous headroom above the sum of its source estimates for normal delivery, Drive, Photos and growth. Monitor free space during operation. Stop if tight. There is no automatic quota guard. [Full storage can stop real Gmail delivery](https://support.google.com/mail/answer/6374270).

Dry-run counts all matching UIDs and reads at most one batch of complete messages across folders for size and fetch checks. It creates no queue, token or Gmail client. It cannot predict Gmail acceptance, labels, duplication or storage. **Stop until Jay approves the source, folder, date range, count and destination.** Repeat preview after any change.

## 3. Authorize after approval

1. In [Google Cloud Console](https://console.cloud.google.com/) create or choose your own project and enable Gmail API. Stay on the [Standard Tier](https://developers.google.com/workspace/guides/quota-pricing), which requires no billing account and enforces quotas. Under Google Auth Platform set Branding and support contacts, Audience External for personal Gmail, and add your account as a test user if Testing.
2. Under Data Access request only https://www.googleapis.com/auth/gmail.modify. Create a Desktop app OAuth client under Clients and save its JSON as secrets/desktop.json. Use a dedicated client. [Desktop OAuth](https://developers.google.com/identity/protocols/oauth2/native-app) uses a local browser callback, never a public callback or pasted password.
3. Run the following on a trusted machine with a browser. Choose the configured Gmail account. The command requests offline consent, checks users.getProfile before saving, and writes state/personal.json atomically. Every Gmail session rechecks identity. A refresh token is mandatory.

```sh
mailmirror auth --source flexcom
mailmirror doctor --source flexcom
```

Doctor checks token refresh as needed, profile, IMAP login and folder listing. It may update local token/state files. [Message label modification](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/modify) requires gmail.modify for ordinary personal access. Insert-only and label management scopes cannot attach labels to existing messages. This restricted [scope](https://developers.google.com/workspace/gmail/api/auth/scopes) inherently allows reading, sending and trashing mail. It excludes immediate permanent deletion. The application implements no sending, trashing or removal operations. Protect the token accordingly. External Testing refresh tokens for this scope [expire after seven days](https://developers.google.com/identity/protocols/oauth2#expiration). For ongoing use review Google's publishing and verification requirements before switching to In production. Revocation and account policy can still invalidate tokens. Stop the writer and repeat auth to reauthorize.

## 4. Bounded live smoke test

Only with the approved one-message preview and an empty initial queue, repeat dry-run immediately before proceeding. Ensure one included folder, one matching UID, one destination and batch 1. Keep the daemon stopped.

```sh
mailmirror sync --source flexcom
mailmirror status --source flexcom
```

Sync processes at most one batch. Verify one import, zero unresolved rows and no additional Gmail copy. In Gmail inspect All Mail, parent and child labels, read state, original headers, date, MIME and any attachments. Check the source's flags against their prior state without opening unread mail. Stop on discrepancies or ambiguous results. After confirming the UID set is unchanged, repeat sync and verify the import count stays one. Never delete state to repeat the test. After this approved import, use the intended ChatGPT Gmail connector with the same destination account to find the known pilot message by a distinctive harmless phrase or Message-ID. Check that it retrieves the archived copy without relying on Inbox. Allow indexing time and verify connector access before expanding.

## 5. Expand and deploy

Remove both temporary bounds for ongoing full history, restore include ["*"], tune exclusions and batch (default 50), then validate and review a fresh preview before approving expansion. Add routes by copying YAML entries under unique keys, with separate destination clients/tokens as needed. Run auth once per destination. Keep IDs stable. Omitting --source selects all configured sources. Stop the daemon before other writer commands.

```sh
docker compose config -q
docker compose build
docker compose run --rm mailmirror doctor
docker compose run --rm mailmirror backfill
docker compose run --rm mailmirror status
docker compose up -d
docker compose logs --tail=30
docker compose exec mailmirror status
```

Backfill drains eligible batches, periodically checking for new arrivals. Resume with the same command and state after interruption. Deferred retries may remain. Investigate nonzero exits. Daemon polls every 300 seconds by default plus processing time. Enable Docker startup on your host. Compose restarts exited workers unless stopped. Docker marks unhealthy containers but does not restart solely for that reason. Native alternatives are mailmirror backfill and mailmirror daemon. Run only one writer per state directory.

## Operations and recovery

* JSON status uses Unix seconds. good is the last successful sync pass, heartbeat tracks worker activity, lag_seconds is age since the oldest queued discovery. discovered counts UID occurrences across generations. imported counts acknowledged inserts, dedup counts linked occurrences. remaining includes queued, failed and ambiguous. progress_pct is resolved occurrences divided by discovered, an estimate that changes during discovery. A good poll may still have backlog. health exits nonzero on errors, holds, failures or stale heartbeat. A long scan can exceed the threshold.
* Optional metrics_port exposes numeric gauges on 127.0.0.1 at /metrics in the worker's network namespace. Disabled by default. No published ports. Optional webhook_file points to an HTTPS URL file. Only fixed service/event codes are posted on first authorization failure, third consecutive bad pass and each 288th bad pass. No addresses, labels, IDs, exception strings or message data. Default logs omit folder names. Treat state and explicit discovery output as private.
* oauth or identity means check the primary address, consent status and token ownership. For quota_or_permission check API enablement, scope, storage and rate limits. Reduce batch or increase poll_seconds. gmail_400 may mean an invalid label or message. gmail_404 can mean an externally removed Gmail object. Never assume a missing object permits replay. For oversize the default raw cap is 25,000,000 bytes. Allow memory for raw, base64 and JSON copies. The configured ceiling cannot override provider limits. imap_scan or imap_or_adapter warrants checking TLS, login, availability and folder rights. local_or_connection_error can indicate a writer lock, file permissions or connection problem.
* After correction stop the daemon, run mailmirror retry-failed --source flexcom, then sync or backfill. This only requeues eligible failures. Restore correct folder rules first. gone and uid_reset remain historical gaps. Compare new UID generations and any independent backup. MailMirror never recovers unavailable source bytes by guessing.
* **Ambiguous insert** — stop the writer, back up state, wait for indexing, then run mailmirror reconcile --source flexcom. This can add labels to exact matches. Review held_jobs in status. For a missing or malformed Message-ID identify the candidate privately in Gmail, obtain its Gmail API message ID (not the RFC header or thread ID), then use mailmirror reconcile --source flexcom --job 42 --gmail-id ID. The same strict byte check applies. Reconcile processes up to 50 holds per call. Repeat for copies. If no exact match exists leave it held for manual investigation. Search absence cannot prove failure. There is no force replay or automatic reset.
* **Backup** — docker compose stop, ensure no native writer, then securely snapshot the whole state directory including WAL files, config and secrets. Encrypt and test restores offline. Restore a consistent set while stopped, preserve ownership and modes, run SQLite integrity_check on a private copy, then status, doctor and reconcile. A stale or lost database can omit successful inserts and their reservations. Do not start automatic sync until the missing interval has been audited against Gmail. Reconciliation only knows recorded holds. Keep the original snapshot. Never run two restored writers.

## Development

Use a fresh Python 3.13 virtual environment, pip install -e . pytest ruff, then pytest -q and ruff check . from the project directory. Tests use synthetic mail and mocked services. Dependencies have compatible version ranges. Record and audit your resolved versions before production rollout. See [maintenance rules](AGENTS.md). MIT licensed.
