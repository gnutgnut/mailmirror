# Design and failure model

One Linux process uses flock on the state directory's writer.lock. SQLite uses WAL and synchronous FULL on a local disk. Jobs identify a source, destination, exact mailbox name, UIDVALIDITY and UID. A fingerprint binds the source key to its login, host, port and destination identity. Keep those keys stable. Separate source keys define separate deduplication domains even when destinations coincide. Multiple sources can share a destination. Configure a distinct source entry for each route.

## Read path

IMAPClient decodes modified UTF-7. LIST returns the delimiter and any special-use attributes. Where both extensions are advertised we request RETURN (SPECIAL-USE) via a small internal API bridge. Folder inclusion uses case-sensitive shell globs on slash-normalized names before role mapping. Asterisk includes descendants. Exclusion wins. Standard exclusions use flags and common English path components. Check localized names, shared folders, aliases and separator collisions with discover. Distinct names can map to the same Gmail path. Only selectable mailboxes participate. No per-message read flags are mirrored.

Each pass enumerates all matching UIDs via read-only EXAMINE and UID SEARCH, including newly listed folders. Bounds use server INTERNALDATE calendar days. A temporary active set limits work to the current scan. Each folder's durable queue transaction precedes payload fetches. Re-examine before each UID fetch and fail closed on generation mismatch. Fetch size before the full BODY.PEEK[] literal and reject inconsistent lengths. An expunged UID or invalidated generation cannot always be recovered. Explicit failures stay visible. A rename looks like a new mailbox. Mail arriving and disappearing between polls can be missed.

Full scans cost O(mailbox size) per pass and memory proportional to the largest UID list plus message serialization. This favors modest mailboxes. Batch limits processing, not discovery. New generations sort first, then descending UID (only a local ordering within a mailbox). With batch above one an oldest slot limits starvation. Backfill refreshes discovery between batches after the poll interval. Accounts run serially, so use separate backfill invocations for scheduling control. The daemon processes one batch per source then sleeps. Poll time adds to work time. Interruptions discard the temporary set and rescan safely.

## Gmail writes

[Insert](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/insert) is append-like and bypasses most scanning and classification. [Import](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/import) runs delivery classification and offers calendar processing. Neither sends mail. We use insert, no Calendar requests, no system labels, no filter or forwarding changes. Treat imported attachments as untrusted. Independent Google features and mailbox policies are outside this program's control.

Base64url encodes the exact source literal. We never regenerate Sender, To, Cc, Bcc, Message-ID, MIME parts, attachments, plain text, HTML or reply headers. Missing Bcc cannot be reconstructed. Gmail may normalize bytes, classify mail, reject a message or group it differently. We supply no invented threadId. [Explicit threading](https://developers.google.com/workspace/gmail/api/guides/threads) requires a Gmail thread ID and matching reply headers and subject. A single Python-parseable Date requests [dateHeader](https://developers.google.com/workspace/gmail/api/reference/rest/v1/InternalDateSource). Gmail makes the final validity decision. Absent, repeated or unparseable Date requests receivedTime (insertion time). No arbitrary IMAP INTERNALDATE override.

The discovery client builds requests. A single-shot Requests transport disables redirects and implicit transport retries for Gmail. Each path component is created as needed and the message gets all ancestor labels. Repeated raw bytes within the route produce only addLabelIds on the known Gmail ID. A modified header or line ending changes the hash. Identical bytes collapse even if intentionally delivered twice. No automatic relabel of already completed rows after configuration edits or user actions.

## Durable states

1. Queue a UID. Read the original bytes, store the first raw Message-ID value for hints, date mode and SHA-256. Only metadata persists.
2. For new content commit an objects row with null Gmail ID and mark the job ambiguous. Same-hash arrivals now wait. Then issue one insert.
3. On an ID, atomically record it and finish. On explicit rejection (400, 401, 403, 404, 413, 422, 429), atomically clear the reservation and record failure or backoff. Other uncertain responses, timeouts or process death leave the fence intact, even if no request went out. No exactly-once claim.
4. Reconciliation searches at most 20 candidates per simple Message-ID including spam/trash, or checks an explicit Gmail API ID. Only one exact raw SHA-256 match permits adoption. Search is eventually indexed. Missing IDs, indexing gaps, canonicalization, pagination and multiple matches can prevent automatic recovery. An existing identical Gmail message can satisfy the content requirement without proving provenance. No tracking headers are added.
5. Retryable item errors back off from 60 seconds with a six-attempt ceiling. Session failures reconnect on future polls. Label adds are idempotent. No source or destination cleanup job exists.

Protocol references include [IMAP4rev1](https://www.rfc-editor.org/rfc/rfc3501), [special-use](https://www.rfc-editor.org/rfc/rfc6154) and [LIST extensions](https://www.rfc-editor.org/rfc/rfc5258).
