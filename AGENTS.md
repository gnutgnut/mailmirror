# MailMirror maintenance

Keep this a Python 3.13 single-writer process. Read ARCHITECTURE.md before changing the SQLite protocol. Use parameterized SQL, short durable transactions and backwards-compatible migrations. Keep adapters separate from scheduling. Format with Ruff, run pytest and exercise the installed CLI from a fresh directory. Verify the Docker health check and non-root file ownership on a Docker host.

* Never contact live services in tests. Use synthetic RFC 822 bytes. No credentials, personal metadata or state in Git, fixtures, build contexts, diagnostics or webhook payloads.
* The IMAP allowlist is login over verified TLS, capabilities, list, EXAMINE, UID search, size and BODY.PEEK fetch, logout. Never change flags, expunge or write to the source.
* Gmail may read profile, messages and labels, create user labels, insert raw messages and add labels. Never send, trash, delete, remove labels, change system flags, process calendar events or rewrite mail.
* Preserve the committed ambiguous-insert fence, scoped SHA-256 identity and exact raw reconciliation (ignoring only the one leading Received header Gmail itself adds). No automatic retry of an uncertain POST. Test process death on both sides of the network boundary. Keep dry-run independent of the Gmail adapter.
