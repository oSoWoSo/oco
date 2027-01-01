# CI guide

Workflow definitions live in `.github/workflows/`. Edit them directly.
`./ocoman -u` updates the package list and refreshes existing Git OSV identities
when a template unambiguously uses a tag archive from the same GitHub repository.
It also refreshes the template evidence (`source_url`) of ecosystem package
identities when the template's distfile moves, without changing the reviewed
OSV identity. Review and commit any changes to `config/osv-identities.json` with
the template update. Ambiguous sources and manually curated identities are not
rewritten.

## Repository layout

| Directory | Contents |
|---|---|
| `.github/workflows/` | GitHub Actions workflows |
| `.github/scripts/` | CI event handling and orchestration |
| `tools/autobump/` | Update planning, version helpers, release validation and merging |
| `tools/build/` | Package builds and XBPS result collection |
| `tools/repository/` | Repository metadata and publication manifests |
| `tools/updates/` | Feed handling, update issues and version detection |
| `tools/website/` | Manual and published-feed generation |
| `tools/community/` | Community repository comparison |
| `lib/` | Shared shell helpers, signing-key handling and website asset allowlist |
| `config/` | Package groups, dependency manifests, blacklists, feeds and OSV identities |
| `website/public/` | Static website assets |
| `website/templates/` | Site-generation templates and fragments |

Local upstream-check state lives in `.cache/oco/`.

## Package updates and builds

1. `feed-update.yml` and `scan.yml` open package-update issues.
2. `bump.yml` plans updates and opens package PRs against `OCO` or `testing`.
3. `build.yml` detects affected packages, lints templates and runs the architecture matrix.
4. The `🏗️ build gate` checks detection, testing-base synchronization, lint and build results.
5. Successful builds can produce a publication request for `write-surfer.yml`.

A package in more than one configured pack uses the first matching pack in
`config/autobump-packs.tsv` for automatic updates. The feed and scan share one
open issue titled after the pack, with a requested version for each member.
The bumper queues requests by pack and base branch. It uses one PR titled after
the pack on `autobump/<pack>` (or `T-autobump/<pack>` for `testing`) and skips
pushing when the open PR already has the same template changes. An open PR on
an older member-named branch is reused until it closes. Pack issues stay open
until all requested versions are satisfied.

The bumper creates package commits in a temporary Git worktree using the target
base's metadata layout. Its workflow checkout stays available to subsequent
steps. The temporary worktree is cleaned up on both success and failure.

PR builds use the exact PR head SHA and never invoke the publication writer.
Same-repository OCO autobump PRs also produce binaries, checksums and provenance
for `autobump-release.yml`. These PRs must contain packages and must not remove
packages. They may add or remove `.patch` and `.diff` files directly under
`srcpkgs/<package>/patches/` when the PR also changes that package's template.
GitHub-detected patch renames are allowed within the same package's patch
directory. The release validator permits root `.gitignore` changes only when
they add literal `!/srcpkgs/<package>` entries for templates changed by the PR.
Only eligible PRs produce a release plan.

`autobump-release.yml` validates the successful PR build and its artifacts,
merges the tested revision and requests publication of the verified binaries.
The resulting OCO push verifies the merged source but delegates publication to
that release run. The build summary links to the release and source PR build.
Check the release run for the publication result.

Testing-targeted autobump PRs are handled by `testing-merge.yml` without a
production release. `sync-testing.yml` synchronizes their base before building.

### Compatibility builds

With automatic runner selection, `build.yml` also cross-builds changed packages
for `i686`, `armv6l`, `armv6l-musl`, `armv7l` and `armv7l-musl` where the templates
allow the target. Templates declared native-only (`nocross`) are left out.
These jobs do not run target-side tests, upload release artifacts or participate
in the build gate. Failures are visible in Actions but do not block publication.
Autobump release and testing merge still start on workflow completion, so they
wait for the compatibility jobs to finish. Explicit runner selections keep
their existing matrix.

### Binary dependencies

Builds from `refs/heads/testing` and PRs targeting `testing` prefer testing binary
dependencies, followed by production OCO and Void repositories. Other builds use
production OCO and Void repositories.

`build-repositories.sh` configures bootstrap/host and cross-target XBPS
repositories, including glibc/musl variants. Local binary repositories retain
higher priority. The CI host's `/etc/xbps.d` is not changed.

Requested package targets still compile and run checks. Missing or incompatible
binary dependencies use normal xbps-src dependency handling. The dependency
channel follows the source branch or PR base, not the publication destination.

### Opt-in WebDAV build mount

For a trusted builder and a **disposable** per-architecture DAV repository,
configure a named `rclone` WebDAV remote pointing at the canary's DAV root.
Run the wrapper with an explicit directory and a dedicated hostdir:

```sh
tools/build/with-webdav-binpkgs.sh canary:x86_64 "$HOME/hostdir-webdav" -- \
  /path/to/void-packages/xbps-src -c webdav -m /path/to/masterdir pkg <package>
```

Set `XBPS_CHROOT_CMD=uunshare` in the build tree's `etc/conf.webdav`. A plain
`uchroot` bind of `/host` does not carry nested mounts. The wrapper supplies
`-H` and `-r webdav`, so do not pass either option again. It mounts at
`<hostdir>/binpkgs/webdav`: XBPS can resolve binaries there and `xbps-src`
writes its packages and repodata directly there. The wrapper requires `rclone`,
FUSE 3, `jq`, and the usual Linux coreutils and util-linux tools. It uses the
caller's rclone configuration, not CI secrets.

Use one trusted writer and dedicate the hostdir to one named remote and
architecture directory. The wrapper drains pending uploads before another
build and waits again before unmounting. `OCO_WEBDAV_UPLOAD_TIMEOUT` sets
the budget for each drain in seconds (default 120, valid range 2–3600).
If the run fails or is interrupted, keep the cache and retry with the same
hostdir and remote after correcting the error reported in `.webdav-rclone.log`.
Do not repoint the remote or delete the cache while writes may still be pending.

This mount doesn't sign, promote, or guarantee that clients never see an
intermediate index. Don't point it at either shared channel; use the serialized
publisher there. The local integration test runs with
`OCO_TEST_WEBDAV_MOUNT=1 python3 tests/test_webdav_binpkgs.py` on a host with
FUSE, rclone, and XBPS tools.

## Publication

Production and testing are separate destinations:

- Production: `https://repo.osowoso.org/<architecture>/`
- Testing: `https://repo.osowoso.org/testing/<architecture>/`

All request producers use `tools/repository/surfer-publish.py --create` to create
and validate a `surfer-publication` manifest. Requests can contain package
binaries and results, package removals, or site-update instructions.

`write-surfer.yml` is the shared remote writer. It checks destination and source
restrictions, validates the request before and after checking out its source,
and queues writes per destination with `concurrency.queue: max`. Preserve this
queue so pending publications cannot be discarded.

Production normally requires a trusted OCO source; the exception is an explicit
`workflow_dispatch` with `publish_target: production`, which may publish from an
autobump or feature branch. Such non-OCO publications are sparse and skip
orphan pruning and canonical-tip validation of build artifacts. The queue
orders writers, not commits.
Before pruning, the writer fetches the destination branch (`OCO` or `testing`)
without changing the validated source checkout. Only a matching tip may prune
orphans. Older builds still publish their binaries, but skip automatic pruning
and drop named removals that are present again at the tip. Dispatch stale
automatic cleanup requests again from the current tip. If the fetch fails, the
writer stops before signing or uploading. Sparse testing publications continue
to skip pruning. Removal-only requests do not update the build feed.

Automatic build removals are separate from orphan pruning. A new non-OCO
branch compares against its common ancestor with `origin/OCO`, not the moving
OCO tip. Existing pushes use the event's before/after commits. If the detector
cannot establish a base, it builds the current packages without inferring any
removals. Before applying named build removals, the writer checks the live
destination branch even for sparse builds and drops names that still exist
there. The explicit `cleanup.yml` operation remains separate.

An older build's checkout also cannot know which packages the branch added or
dropped meanwhile, so the writer validates every artifact against the tip with
`tools/build/check-publish-sources.py` and discards the ones whose `sourcepkg`
has no template there, whose subpackage the template no longer declares, or
whose version it has since superseded. That is what keeps a slow build from
resurrecting a removed package.

`ocoman` requires the remote index to match the uploaded index byte for byte
before it deletes any package or signature. Old-version garbage collection
only removes versions strictly older than the version the index advertises.
Cleanup deletes each signature before its archive so a failed deletion leaves
the archive discoverable. If cleanup fails after a verified index update,
the writer fails the run; retry the publication from a current source to
finish cleanup.

The ordinary publication chain uses `!cancelled()` and explicit successful
dependency results. Keep these conditions: `sync-testing` is intentionally
skipped outside testing-targeted builds, and GitHub's implicit `success()` can
otherwise skip dependent publication jobs. Publication requires a successful
build gate.

### Package publication transport

Package and purge publication (`ocoman -p` in `write-surfer.yml`) uses direct
WebDAV by default. The transport is fixed when the package step starts and does
not change during the transaction. Two GitHub repository variables can select
the previous REST transport for rollback, independently per destination:

| Variable | Destination |
|---|---|
| `OCO_TESTING_PACKAGE_TRANSPORT` | `testing` |
| `OCO_PRODUCTION_PACKAGE_TRANSPORT` | `production` |

Set one to `surfer` to restore the legacy REST CLI for that destination only.
Leave it empty or unset to use the default `webdav` transport; setting it to
`webdav` is equivalent. Any other value fails the package step before signing
or uploading. These variables hold transport names only, never credentials;
`SURFER_USER`, `SURFER_TOKEN` and `PRIV_KEY` remain GitHub secrets. The override
is attached only to `Publish package and purge operations`; the main-index,
architecture-page and RSS steps are not given it.

Canary rollout order:

1. Before deploying or exercising DAV on testing, pin production to the legacy
   transport:
   ```sh
   gh variable set OCO_PRODUCTION_PACKAGE_TRANSPORT --body surfer
   ```
2. Leave testing at its default (or set `OCO_TESTING_PACKAGE_TRANSPORT=webdav`)
   and perform the deployed-server canary: confirm the server revision or use a
   disposable DAV export to prove that downloads during an index replacement see
   only complete old or new bytes. Then publish a purpose-named fixture to the
   testing channel and verify the public signed index, archive and signature.
   Submit a named fixture purge and verify the public signed index excludes it
   before the package and signature disappear. Preserve unrelated packages and
   the production channel.
3. Only after those checks pass, clear the production override (or set it to
   `webdav`):
   ```sh
   gh variable delete OCO_PRODUCTION_PACKAGE_TRANSPORT
   ```
   If the deployed DAV server does not prove complete-file replacement and
   correct purge behavior, leave production on `surfer` and report the blocker.

To roll back one destination, set its variable to `surfer`. The change applies
to a newly queued publication, not to a run already in progress; never switch
transport inside an active run. A green build, merge, or REST-backed run does
not prove the WebDAV production path—inspect the writer log for the selected
transport and verify the public files below. These deployment checks are
documented for separate authorization; the workflow tests perform no live
operation.

Verify a publication from the public URL (run from the repository checkout;
substitute the destination base, architecture, package name and version):

```sh
base=https://repo.osowoso.org/testing/x86_64   # production: https://repo.osowoso.org/x86_64
arch=x86_64
pkg=fixture
version=1.0_1
fixture="$pkg-$version"

root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
mkdir -p "$root/var/db/xbps/keys" "$root/var/cache/xbps"
# Fingerprint filename documented in README; trusts the OCO repository key.
install -m 0644 oco-repo-key.plist \
  "$root/var/db/xbps/keys/df:ec:10:ef:5c:03:e9:e0:9e:86:77:08:c2:b5:a8:cb.plist"

# Signed index entry (ignore host repository configuration).
xbps-query --rootdir="$root" --repository="$base" -R -M -i -S "$pkg"
# Download-only fetch verifies the archive signature against the trusted key.
xbps-install --rootdir="$root" --cachedir="$root/var/cache/xbps" \
  --repository="$base" -M -i -D -y "$pkg"

# Independent check of the public archive and detached signature.
curl -fsS "$base/$fixture.$arch.xbps" -o "$root/$fixture.$arch.xbps"
curl -fsS "$base/$fixture.$arch.xbps.sig2" -o "$root/$fixture.$arch.xbps.sig2"
python3 tools/repository/verify-xbps-signature.py oco-public.pem \
  "$root/$fixture.$arch.xbps.sig2" "$root/$fixture.$arch.xbps"
```

`xbps-query -S` must resolve the package from the signed index.
`xbps-install -D` must download the archive and its `.sig2` and report
`verifying RSA signature...` using the trusted OCO key in `$root`; it fails if
that keyring entry is missing or wrong. Both `curl` commands must succeed and
the verifier must exit 0. After a purge, repeat `xbps-query -S "$pkg"` to confirm
the package no longer resolves, and confirm both package URLs return 404 only
after the new index is visible.

### Website files

`lib/website.sh` allows these static files for staging and root website uploads:
`favicon.ico`, `main.js`, `manual.css`, `manual.js`, `style.css` and `testing.html`.
The site builder adds `index.html`, `manual.html`, `Manual.md` and architecture
pages. Package publication updates `feed.xml` as requested by the manifest.

Scripts, configuration, signing secrets, generation templates and development
documentation are not website payloads. Neither the source tree nor `docs/` is
uploaded as a directory. Remote cleanup requires an explicit review of paths;
package repositories, signing metadata and public documents must be preserved.

## Workflows

| Workflow | Responsibility |
|---|---|
| `build.yml` | Detect, lint, compile, gate and request publication |
| `bump.yml` | Package, issue and group update PRs |
| `autobump-release.yml` | Validate PR artifacts, merge and release |
| `testing-merge.yml` | Merge successful testing-targeted autobump PRs |
| `sync-testing.yml` | Synchronize testing bases before lint/build |
| `write-surfer.yml` | Serialized package and website publication |
| `cleanup.yml` | Request named purges or orphan reconciliation |
| `update.yml` | Regenerate metadata and request a main-index refresh |
| `tooling.yml` | Helper tests, symlink lint, JavaScript and workflow syntax checks |
| `check-workflows.yml` | Audit external action versions |
| `feed-update.yml` | Create and maintain feed-driven update issues |
| `scan.yml` | Check upstream versions directly |
| `vur-check.yml` | Manual template checks using external VUR CI |
| `mirror.yml` | PR mirroring and build-result reporting |
| `sync.yml` | Outbound branch mirrors |
| `sync-codeberg-to-github.yml` | Inbound fast-forward synchronization with explicit force opt-in |

PR mirror jobs check out trusted default/base revisions, not PR heads. The
webhook relay dispatches `codeberg_pr` and `codeberg_push` events. Never execute
PR-controlled scripts with forge or publishing tokens. Automatic deletion of
`autobump/*` branches is prohibited by repository rules.

## Validation before merge

For tooling or CI changes, include a package update in the same PR. Use a
template we actually want to update, or bump the revision of `srcpkgs/vbm/template`
as a build probe. Inspect the resulting package build to verify that the changed
workflows and tooling work together before merging. Local tests complement this
PR build; they do not replace it. PR builds do not publish to production, so
publication-specific changes also require destination-appropriate verification.

### Local checks

Install the `zstd` and `bats` command-line tools, then run:

```sh
python3 -m venv /tmp/oco-tests
/tmp/oco-tests/bin/pip install -r tests/requirements.txt
PATH="/tmp/oco-tests/bin:$PATH" sh tests/run.sh

actionlint -shellcheck= -pyflakes=
```

The test runner includes shell, Python, JavaScript and Bats suites. Bats covers
branch/worktree operations, update detection and VUR overlays. Missing Bats is
an error.

`tests/test_paths.py` checks repository-owned file references, Python `Path`
joins, directory boundaries and local website links. Optional inputs and test
fixtures have scoped exceptions. Dynamic paths, XBPS builds and remote
publication also need integration testing.

Tooling CI uses actionlint 1.7.12. `.github/actionlint.yaml` exempts only its
unsupported `concurrency.queue` diagnostic in the three queued workflows.
