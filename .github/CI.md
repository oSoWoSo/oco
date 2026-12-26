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
pruning and canonical-tip validation. The queue orders writers, not commits.
Before pruning, the writer fetches the destination branch (`OCO` or `testing`)
without changing the validated source checkout. Only a matching tip may prune
orphans. Older builds still publish their binaries, but skip automatic pruning
and drop named removals that are present again at the tip. Dispatch stale
automatic cleanup requests again from the current tip. If the fetch fails, the
writer stops before signing or uploading. Sparse testing publications continue
to skip pruning. Removal-only requests do not update the build feed.

An older build's checkout also cannot know which packages the branch added or
dropped meanwhile, so the writer validates every artifact against the tip with
`tools/build/check-publish-sources.py` and discards the ones whose `sourcepkg`
has no template there, whose subpackage the template no longer declares, or
whose version it has since superseded. That is what keeps a slow build from
resurrecting a removed package.

`ocoman` never deletes a remote file by package name alone: old-version
garbage collection only removes files strictly older than the version being
published (`pkg_version_is_older`), so a late build cannot delete the binary the
live index still advertises.

The ordinary publication chain uses `!cancelled()` and explicit successful
dependency results. Keep these conditions: `sync-testing` is intentionally
skipped outside testing-targeted builds, and GitHub's implicit `success()` can
otherwise skip dependent publication jobs. Publication requires a successful
build gate.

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
