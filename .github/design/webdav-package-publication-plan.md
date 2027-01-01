# Default WebDAV Package Publication Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make WebDAV the default transport in the signed, serialized package publisher and retain explicit per-destination REST rollback.

**Architecture:** Keep `ocoman` in charge of the publication transaction. A package-only adapter maps the existing relative paths and uses a small streaming HTTPS WebDAV helper or, by explicit selection, the current CLI. Builds, website updates, the manifest, and the publication queue retain their existing roles.

**Tech Stack:** POSIX shell, Python 3 standard library (`http.client`, `ssl`, `xml.etree.ElementTree`), XBPS, GitHub Actions.

**Spec:** `.github/design/webdav-package-publication.md` (`d6e848a1`).

## Global Constraints

- `SURF_PACKAGE_TRANSPORT` defaults to `webdav`; `surfer` explicitly selects the current REST transport for rollback. Reject any other value.
- Keep the production origin fixed to the current HTTPS Surfer origin. Map the existing destination prefix once, then encode path components; do not follow redirects or credential-bearing URLs returned by the server.
- Preserve the queue, manifest/tip policy, package and signature uploads before the index, and exact read-back before deletes. Never switch transport automatically on an error.
- No new third-party dependencies on the production path. No push, workflow dispatch, or live write is part of implementation. Do not edit or merge PR #2032; the maintainer owns it.

## Review Focus

1. A response lost after a PUT committed is not permission to delete or switch transports. Retry the same bytes and read back the index (tasks 1–2).
2. An empty listing, a 404, a missing parent, and a 401/403 or bad DAV response must take different paths. Never turn auth or parse failure into an empty repository (task 1).
3. An absolute or escaped DAV href must not escape the selected architecture or destination; credentials must never be forwarded to a URL from a response (task 1).
4. Index reconstruction must read from the chosen transport and not publish a depleted result after a failed package download (task 2).
5. A new compatibility issue must not affect builds, website steps, or both destinations at once. Roll back one destination without changing the level of serialization or touching a live index manually (task 3).

## Task 1: Streaming WebDAV transport with strict HTTP results

**Files:** Create `tools/repository/webdav-transport.py` and `tests/test_webdav_transport.py`; modify `tests/run.sh` to run the transport tests without XBPS.

**Interfaces:** `python3 tools/repository/webdav-transport.py list REMOTE`, `get REMOTE FILE`, `put FILE REMOTE`, and `delete REMOTE`. `REMOTE` is already prefix-mapped, root-relative, and constrained to an architecture directory or a package/repodata/signature file within it. `list` emits one `.xbps` basename per line and no status text to stdout. Exit 0 means success, 1 means a confirmed missing GET, 2 means all other failures. Missing list directories yield an empty result only on confirmed HTTP 404. Missing DELETE is success. Credentials come from `SURFER_USER` and `SURFER_TOKEN` in the inherited environment. Keep the production origin constant in the helper; tests inject their loopback connection through its Python API, not a workflow secret or runtime production URL override.

- [ ] Write `test_list_is_architecture_scoped` for a 207 response with mixed XML prefixes, percent-encoded names, the collection itself, and a directory ending in `.xbps`. Assert only the valid direct package file is returned. Add `test_list_fails_closed` for malformed XML, ambiguous hrefs, hrefs pointing at another channel, per-entry failure, 401/403, and 5xx. Test `test_missing_collection_is_empty` for a plain 404. Run `python3 tests/test_webdav_transport.py -v` and observe RED.
- [ ] Write `test_get_reports_confirmed_missing_without_a_file` and `test_put_retries_without_exposing_partial_index`: seed an existing index, interrupt a replacement, and poll during the successful retry. Assert the retry sends the entire original payload and readers see only the full old or new content. Add `test_put_creates_missing_collections`, `test_delete_is_idempotent`, and `test_auth_failure_and_redirect_are_not_retried`; assert the latter never sends a request to the redirect destination or exposes Authorization in output. Run the new cases for RED. The fixture uses a loopback HTTP server, not a browser or a mount.
- [ ] Implement a streaming `WebDAVTransport` for those four commands. Use one request timeout and a bounded retry deadline honoring `SURF_CONNECT_TIMEOUT`, `SURF_MAX_TIME`, `SURF_DEADLINE`, `SURF_BACKOFF`, and `SURF_BACKOFF_MAX`; fail permanently on authorization, invalid responses and redirects. For a `409` caused by a missing parent, create only the validated channel/architecture ancestors under `/_webdav/` and replay the upload. Treat `MKCOL` 405 as success only after confirming the path is already the expected collection. Reopen local upload data for each retry; use a scratch file and replace the requested local download destination only on success. Auth, timeouts, parse errors and missing paths must not share an exit status. Use HTTPS/TLS verification by default and report only sanitized status and method/path information.
- [ ] Run `python3 tests/test_webdav_transport.py -v` and the helper suite; verify the transport tests run on the non-XBPS tooling environment. Commit `feat(repo): add direct WebDAV package transport`.

## Task 2: Preserve publisher ordering while switching the default

**Files:** Modify `ocoman`, `tests/test_ocoman_publish.py` and any necessary existing call-sequence assertions in `tests/run.sh`. Reuse the loopback HTTP fixture from task 1.

**Interfaces:** Introduce package-only helpers in `ocoman`: `package_transport_init`, `package_list DIRECTORY`, `package_get REMOTE OUTPUT`, `package_fetch_repodata REMOTE OUTPUT`, `package_put FILE DIRECTORY`, and `package_delete REMOTE`. They call the helper from task 1 or the existing REST functions. Preserve the established `fetch_repodata` return conventions, especially 1 for confirmed absence and 2 for failure. Keep `upload_file` and `surf_auth_check` as the website/REST path, never as an implicit fallback for package writes.

- [ ] Extend the real XBPS publisher fixture with `test_default_webdav_publish_and_purge`, which runs with no transport override, asserts that `surfer` is not executed, proves packages and signatures arrive before the signed index, and proves removal-only publishes read the exact index before any delete. Adapt existing signed fixture cases to explicitly select `surfer` for the older path. Add DAV cases for `test_stale_readback_leaves_archive_and_signature`, `test_read_failure_in_index_repair_stops_publication`, `test_failed_archive_delete_can_retry`, and `test_publication_does_not_change_other_channel`; assert the old index or the unrelated destination is unchanged where applicable and verify the resulting local XBPS index with `xbps-query`. Run `python3 tests/test_ocoman_publish.py -v` to see the new cases fail.
- [ ] Route only the `do_upload` transaction, its repair downloads, and old/orphan cleanup through the selected package transport. Keep sign, candidate index creation, artifact integrity, purge and shrink checks, and exact read-back in their current order. Consolidate only the duplicate depleted-index repair blocks if needed to ensure both branches cannot silently accept an incomplete package download. On any failure fetching an archive needed for repair, stop before index upload. A missing signature for an older repair candidate is handled under the existing policy; do not treat a transport or auth failure as a missing signature. Reject an unknown backend before signing or network requests.
- [ ] Run `python3 tests/test_ocoman_publish.py -v` with real XBPS tools, `sh -n ocoman`, baseline `shellcheck` comparison, and `sh tests/run.sh` with the tooling dependencies. Confirm both transports, no token in argv/logs, no shared-channel access, and no new workflow dependency. Commit `feat(repo): default signed package publishing to WebDAV`.

## Task 3: Wire per-destination rollback and document the release gate

**Files:** Modify `.github/workflows/write-surfer.yml`, `.github/CI.md`, and `tests/test_surfer_publish.py`. Change `.github/scripts/write-surfer-publish.sh` only if a transport-selection assertion requires an explicit pass-through.

**Interface:** Repository variables `OCO_TESTING_PACKAGE_TRANSPORT` and `OCO_PRODUCTION_PACKAGE_TRANSPORT` apply only to the package and purge step of the matching destination. Empty or unset means the normal `webdav` package default. During first rollout set the production variable explicitly to `surfer` before enabling testing on the deployed server. Variables do not contain credentials.

- [ ] Add a workflow contract test showing the package step gets the correct destination-scoped override, the main/arch-page and RSS steps do not get it, and `concurrency` still uses the per-destination queue with no cancellation. Verify the current YAML fails the override assertion.
- [ ] Add the destination-scoped environment mapping in the package step only. Document default, explicit rollback, canary-first rollout, and how to verify the public index, `.xbps` and `.sig2` after publication. If the deployed DAV server does not prove complete-file replacement and correct purge behavior, leave live production on `surfer` and report the blocker.
- [ ] Run `python3 tests/test_surfer_publish.py -v`, `actionlint -shellcheck= -pyflakes=`, `sh tests/run.sh`, and `git diff --check`; review the actual changed files before committing `ci: select package transport per publication destination`. There is no live operation in these tests.

## Acceptance on the deployed server (separate authorization)

Confirm the server revision or otherwise exercise its replacement behavior through direct DAV on a disposable export. Verify that downloads during an index replacement see only complete old or new bytes. In the testing channel, publish a uniquely named fixture and verify the public signed index, archive and signature; submit a named purge and verify the public signed index excludes it before the files disappear. Preserve unrelated packages and the production channel. Replace the production override only after these checks pass. Roll back by setting the affected channel back to `surfer` for a newly queued publication, not by switching an active run.

PR #2032 is a separate real-package removal signal. Its reviewed file list drops `socket-activate`, adds `standalone-socket-activate` and updates `oco-removed-packages`. The observed public x86_64 baseline still advertises `socket-activate-0.2_1` and did not list `standalone-socket-activate`. After the maintainer's merge, the writer log must establish which transport it actually used, and the public index and binary/signature availability must establish the purge outcome. A green PR build, merge alone, or a REST-backed run is not proof of the WebDAV production transport.
