# Default WebDAV transport for package publication

## Goal and scope

Use direct HTTPS WebDAV by default for `ocoman -p` and the package and purge step of the existing serialized writer. Keep the public XBPS URLs, the production and testing destinations, the per-destination writer queue, the manifest and canonical-tip checks, and XBPS signing. This change does not enable the FUSE build mount in CI, give builders write access, or migrate architecture pages, the main index, or the already-WebDAV RSS job.

## Transport choice

Use a package-only transport boundary for directory listing and creation, reads, uploads, and deletes. The WebDAV implementation uses the authenticated `/_webdav/` endpoint directly; no mount or rclone service is needed. A decision at the start of the package publication fixes its transport for the entire transaction. `SURF_PACKAGE_TRANSPORT` defaults to `webdav`; `surfer` explicitly selects the current REST transport for rollback. Reject any other value. The CI package step may set the override independently for testing and production; it does not change the remaining publication steps. Never switch transport automatically on an error, particularly after any write has succeeded.

Surfer's upstream `src/routes/webdav.js` and `src/files.js` at `03325f8bcb573e2d1a91142f31c6faf97d4d74ed` support direct PUT and route writes through a temporary file followed by rename. The live endpoint returned HTTP 401 to an unauthenticated OPTIONS request; that confirms the authentication boundary, not the backend revision or atomic replacement behavior. Direct PUT to the canonical filename depends on that replacement behavior. Verify it against the deployed server in an isolated canary before enabling production. Do not paper over a failing canary with a FUSE mount or a delete-then-upload sequence.

## Request and failure contract

- Keep the production origin fixed to the current HTTPS Surfer origin. Map the existing destination prefix once, then encode path components; do not follow redirects or credential-bearing URLs returned by the server. Pass existing Cloudron app credentials without placing them on the process command line, writing persistent config, or logging secrets. A loopback test may override the endpoint only in its isolated transport harness.
- List an architecture directory with `PROPFIND` at `Depth: 1`. Parse `DAV:` XML by namespace and accept only direct package-file children of that directory. A well-formed empty listing is empty. A confirmed missing directory may be created with `MKCOL` and then checked again; auth, transport and malformed-response failures are not equivalent to empty or missing. Reject ambiguous listing data rather than pruning from it.
- Read by GET, distinguish a missing file from any other read failure, and validate repodata with the existing parser. PUT publishes only a completed local file. DELETE is idempotent on a confirmed missing file. Bound request time and retry transient failures; stop on authentication failures. If delivery is uncertain, operations must be safe to repeat and no cleanup may be inferred from a failed response.

## Publication transaction

1. Acquire the existing writer queue slot, validate the artifact and destination, and apply the existing canonical-tip checks and sparse-build purge restrictions.
2. Load the remote package list and repodata. Build, strip and sign the candidate index in scratch; a purge-only request still signs. Exclude all expressly purged names from staged build and repair artifacts, as today.
3. Upload packages and signatures before the signed index. A failure in either upload stops before changing the index. Commit the index without deleting the prior file first.
4. Fetch the newly uploaded index from the destination and require byte-for-byte equality with the candidate before cleanup. A stale, failed or malformed read-back leaves all old package files intact. Then run the existing version-safe and explicit cleanup, deleting signatures before archives so failed cleanup can be retried. A failed cleanup makes the run fail without undoing an already verified index update.

## Verification and rollout

- Exercise real HTTP DAV operations against a disposable server, including listing/path isolation, missing and empty directories, retryable and terminal response codes, interrupted PUT, replacement of an existing index, and idempotent DELETE. Verify that a reader observes the old complete index or the new complete index, never a partial or missing one, during a replacement. Run server-specific compatibility checks in addition to the generic loopback test.
- Run the real publisher and real XBPS signing and index tools against disposable data. Verify a successful publish, a purge-only publish, an idempotent retry, an unavailable or stale read-back, a failure between signature and archive deletes, and preservation of unrelated packages and the other channel. Verify the default path does not invoke `surfer` and that the explicitly selected fallback still works. Run the full tooling suite and workflow lint.
- No push, workflow dispatch, or live write is part of implementation. For an authorized rollout, use a dedicated disposable export on the deployed DAV server first, then a purpose-named package in the testing destination. Verify the public testing URL serves the signed index, package and signature, then run a named fixture purge and verify the payloads disappear only after the new index is visible. Keep production on its explicit `surfer` override until those checks pass. Roll back by setting the affected destination's override to `surfer` for a new queued run, not by retrying an in-flight write with a different transport.
