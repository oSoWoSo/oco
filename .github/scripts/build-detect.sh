#!/usr/bin/env bash
set -euo pipefail
. lib/pkg-helpers.sh
packages=""
removed=""

# Debug output
echo "DEBUG: INPUT_ALL=$INPUT_ALL"
echo "DEBUG: INPUT_TEMPLATE=$INPUT_TEMPLATE"
echo "DEBUG: EVENT_NAME=$EVENT_NAME"
echo "DEBUG: CURRENT_BRANCH=$CURRENT_BRANCH"
echo "DEBUG: PUSH_BEFORE=$PUSH_BEFORE"
echo "DEBUG: PUSH_AFTER=$PUSH_AFTER"

# Auto-merged autobump PRs are published from their successful PR
# artifacts by autobump-release.yml. This only controls publication:
# OCO pushes must still compile and report their own build result.
publish_from_pr=false
skip_push_pr=false
if [ "$EVENT_NAME" = push ] && [ "$GITHUB_REF" = refs/heads/OCO ]; then
	_message=$(git log -1 --format=%B "$PUSH_AFTER" 2>/dev/null || true)
	if printf '%s\n' "$_message" | grep -Eq '^OCO-Autobump-Run: [0-9]+$'; then
		_associated=''
		for _try in 1 2 3 4 5; do
			_associated=$(
				gh api "repos/${GITHUB_REPOSITORY}/commits/${PUSH_AFTER}/pulls?per_page=100" |
					jq -r --arg repo "$GITHUB_REPOSITORY" \
						'.[] | select(.merged_at != null and .base.ref == "OCO" and .head.repo.full_name == $repo and (.user.login == "oSoWoSo-bot" or .user.login == "zen0bit" or .user.login == "zenobit") and (.head.ref | startswith("autobump/"))) | .number'
			) && [ -n "$_associated" ] && break
			sleep 3
		done
		if [ -z "$_associated" ]; then
			echo "::error::Autobump merge marker present, but no matching merged PR was verified"
			exit 1
		fi
		echo "Autobump merge #${_associated} publishes PR artifacts; OCO build remains required"
		_pr_run=$(printf '%s\n' "$_message" | sed -n 's/^OCO-Autobump-Run: //p' | head -n1)
		{
			echo '### Publication runs separately'
			echo
			echo 'This autobump merge is rebuilt here, but its tested PR binaries are published by the autobump release workflow. Skipped publish jobs in this run are expected; they are not an upload failure.'
			echo
			echo "- [Autobump release runs](${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/workflows/autobump-release.yml)"
			echo "- [Source PR build #${_pr_run}](${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${_pr_run})"
			echo
		} >> "$GITHUB_STEP_SUMMARY"
		publish_from_pr=true
	fi
fi
echo "publish_from_pr=$publish_from_pr" >>"$GITHUB_OUTPUT"

# Fail closed: only ordinary OCO pushes publish production implicitly. An
# explicit manual dispatch requesting production is honored from any ref
# (autobump/feature branches may need it); repository_dispatch and all other
# builds stay on testing.
publish_target=testing
if [ "$GITHUB_REF" = "refs/heads/OCO" ] && [ "$EVENT_NAME" = push ]; then
	publish_target=production
elif [ "$EVENT_NAME" = workflow_dispatch ] && [ "$INPUT_PUBLISH_TARGET" = production ]; then
	publish_target=production
fi
repository_prefix=testing
[ "$publish_target" = production ] && repository_prefix=''
echo "publish_target=$publish_target" >>"$GITHUB_OUTPUT"
echo "repository_prefix=$repository_prefix" >>"$GITHUB_OUTPUT"

# A publication prunes and tip-validates against the checked-out templates.
# That is only safe for branches that represent the canonical package set:
# OCO for production and the testing branch (OCO + testing templates). A
# sparse feature branch publishing to either destination must not strip every
# package it lacks, including an explicit production dispatch from a feature
# branch.
canonical_publish=false
if { [ "$publish_target" = production ] && [ "$GITHUB_REF" = "refs/heads/OCO" ]; } ||
	{ [ "$publish_target" = testing ] && [ "${CURRENT_BRANCH:-}" = testing ]; }; then
	canonical_publish=true
fi
echo "canonical_publish=$canonical_publish" >>"$GITHUB_OUTPUT"

ZERO_SHA="0000000000000000000000000000000000000000"
all_packages() {
	list_srcpkgs srcpkgs | tr '\n' ' ' | sed 's/ $//'
}

if [ "$INPUT_ALL" = "true" ]; then
	packages=$(all_packages)
elif [ -n "$INPUT_TEMPLATE" ]; then
	packages="$INPUT_TEMPLATE"
elif [ -n "$INPUT_TEMPLATES" ]; then
	packages=$(printf '%s ' $INPUT_TEMPLATES | sed 's/ $//')
elif [ "$EVENT_NAME" = "push" ] || [ "$EVENT_NAME" = "pull_request" ]; then
	BASE_SHA=""
	HEAD_SHA=""
	if [ "$EVENT_NAME" = "pull_request" ]; then
		BASE_SHA="$PR_BASE_SHA"
		HEAD_SHA="$PR_HEAD_SHA"
	else
		HEAD_SHA="$PUSH_AFTER"
		BASE_SHA="$PUSH_BEFORE"
		# Every existing branch uses the immutable push range, including
		# force-pushes. Never replace a missing before commit with HEAD^.
		if [ -n "$BASE_SHA" ] && [ "$BASE_SHA" != "$ZERO_SHA" ]; then
			if ! git cat-file -e "$BASE_SHA" 2>/dev/null; then
				git fetch --no-tags origin "$BASE_SHA" >/dev/null 2>&1 || true
			fi
		elif [ "$CURRENT_BRANCH" != "OCO" ]; then
			# A new feature branch has no before SHA. Compare actual Git trees:
			# the generated .gitignore inventory can lag package renames/removals.
			echo "No push before SHA; comparing against origin/OCO tree"
			BASE_SHA=$(git rev-parse --verify 'origin/OCO^{commit}' 2>/dev/null || true)
		fi
	fi
	echo "DEBUG: BASE_SHA=$BASE_SHA"
	echo "DEBUG: HEAD_SHA=$HEAD_SHA"
	if [ -z "$BASE_SHA" ] || [ "$BASE_SHA" = "$ZERO_SHA" ] ||
		! git cat-file -e "$BASE_SHA" 2>/dev/null; then
		echo "::warning::No usable diff base; building all packages without inferring removals"
		packages=$(all_packages)
	else
		_diff=$(git diff --name-status "$BASE_SHA" "$HEAD_SHA" -- 'srcpkgs/*')
		packages=$(printf '%s\n' "$_diff" |
			awk '$1 ~ /^[ACDMR]/ { print $2; if ($1 ~ /^[CR]/) print $3 }' |
			cut -d/ -f2 | sort -u |
			while IFS= read -r _pkg; do
				[ -n "$_pkg" ] || continue
				# Deleted patches still change a surviving package, but a
				# removed package itself must not become a build target.
				[ ! -d "srcpkgs/$_pkg" ] || printf '%s\n' "$_pkg"
			done | tr '\n' ' ' | sed 's/ $//')
		removed=$(printf '%s\n' "$_diff" |
			awk '$1=="D"{print $2} $1~/^R/{print $2}' |
			cut -d/ -f2 | sort -u |
			while IFS= read -r _pkg; do
				[ -z "$_pkg" ] && continue
				# A deletion of a file INSIDE a still-present package
				# (e.g. a removed patch) is a modification, not a
				# package removal. Only report the package as removed
				# when its srcpkgs directory is actually gone.
				[ -d "srcpkgs/$_pkg" ] || printf '%s\n' "$_pkg"
			done |
			tr '\n' ' ' | sed 's/ $//')
	fi
else
	packages=$(all_packages)
fi

# A push to a branch that already has an open pull request will be built by the
# pull_request (synchronize) event, which runs the same shared build matrix.
# Skip the redundant push-event build so a branch with a PR only runs CI once.
if [ "$EVENT_NAME" = "push" ] && [ -n "$CURRENT_BRANCH" ] && [ "$CURRENT_BRANCH" != "OCO" ]; then
	if [ -n "${GH_TOKEN:-}" ] && command -v jq >/dev/null 2>&1 && command -v gh >/dev/null 2>&1; then
		_branch_pr=""
		for _try in 1 2 3 4 5; do
			_prs=$(gh api "repos/${GITHUB_REPOSITORY}/pulls?state=open&head=${GITHUB_REPOSITORY%%/*}:${CURRENT_BRANCH}&per_page=100" 2>/dev/null || true)
			_branch_pr=$(printf '%s\n' "$_prs" | jq -r --arg base "OCO" '.[]? | select(.base.ref == $base) | .number' 2>/dev/null | head -n1 || true)
			[ -n "$_branch_pr" ] && break
			sleep 3
		done
		if [ -n "$_branch_pr" ]; then
			echo "::notice::Branch ${CURRENT_BRANCH} has open PR #${_branch_pr}; skipping push-build (run by pull_request synchronize)"
			skip_push_pr=true
			packages=""
			removed=""
		fi
	fi
fi

_filtered=""
for _pkg in $packages; do
	if [ -L "srcpkgs/$_pkg" ]; then
		echo "::warning::$_pkg is an alias for $(basename "$(readlink "srcpkgs/$_pkg")"), skipping"
		continue
	fi
	_filtered="$_filtered $_pkg"
done
packages="${_filtered# }"

echo "skip_push_pr=$skip_push_pr" >>"$GITHUB_OUTPUT"
echo "Packages: ${packages:-<none>}"
echo "Removed: ${removed:-<none>}"
echo "packages=$packages" >>"$GITHUB_OUTPUT"
echo "removed=$removed" >>"$GITHUB_OUTPUT"
repo="${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}"
ref="${GITHUB_REF_NAME//\//%2F}"
echo "| Package | version | template |" >>"$GITHUB_STEP_SUMMARY"
echo "|---------|---------|----------|" >>"$GITHUB_STEP_SUMMARY"
for pkg in $packages; do
	version=$(grep '^version=' "srcpkgs/${pkg}/template" 2>/dev/null | cut -d '=' -f2 || true)
	echo "| $pkg | $version | [template](${repo}/blob/${ref}/srcpkgs/${pkg}/template) |" >>"$GITHUB_STEP_SUMMARY"
done

# Estimate from dependencies explicitly declared in templates only. This is
# not the resolved or observed build order: XBPS build styles can autodetect
# dependencies, and subpackages share their parent template.
_topo_pkg_deps() {
	local _pkg="$1" _tpl="srcpkgs/$1/template" _field _line _dep _dep_name
	[ -f "$_tpl" ] || return 0
	for _field in hostmakedepends makedepends depends; do
		_line=$(grep -m1 "^${_field}=" "$_tpl" 2>/dev/null || true)
		_line="${_line#*=}"
		_line="${_line#\"}"
		_line="${_line%\"}"
		_line="${_line#\'}"
		_line="${_line%\'}"
		for _dep in $_line; do
			_dep_name="${_dep%%[><=]*}"
			[ -z "$_dep_name" ] && continue
			case " $packages " in *" $_dep_name "*) echo "$_dep_name" ;; esac
		done
	done
}
_topo_visited=""
_topo_sorted=""
_topo_visit() {
	local _v="$1"
	case " $_topo_visited " in *" $_v "*) return ;; esac
	_topo_visited="$_topo_visited $_v"
	for _d in $(_topo_pkg_deps "$_v"); do _topo_visit "$_d"; done
	_topo_sorted="$_topo_sorted $_v"
}
for _p in $packages; do _topo_visit "$_p"; done
echo "" >>"$GITHUB_STEP_SUMMARY"
echo "### Template-declared dependency estimate (not actual build order)" >>"$GITHUB_STEP_SUMMARY"
echo "" >>"$GITHUB_STEP_SUMMARY"
_ord=1
for _p in $_topo_sorted; do
	# Subpackage template-symlinks are reported under their parent below;
	# skip them here unless their parent is not in the detected set.
	if [ -L "srcpkgs/$_p" ]; then
		_p_parent=$(readlink "srcpkgs/$_p")
		case " $_topo_sorted " in *" $_p_parent "*) continue ;; esac
	fi
	_deps=$(_topo_pkg_deps "$_p" | sort -u | tr '\n' ' ' | sed 's/ $//')
	if [ -n "$_deps" ]; then
		echo "${_ord}. **${_p}** ← ${_deps}" >>"$GITHUB_STEP_SUMMARY"
	else
		echo "${_ord}. **${_p}**" >>"$GITHUB_STEP_SUMMARY"
	fi
	_ord=$((_ord + 1))
done

# Subpackages = symlinks in srcpkgs/ pointing at a listed package's template dir,
# grouped under their parent package.
_sub_parents=""
for _p in $_topo_sorted; do
	[ -L "srcpkgs/$_p" ] && continue
	for _sp in srcpkgs/*; do
		[ -L "$_sp" ] || continue
		[ "$(readlink "$_sp")" = "$_p" ] && {
			_sub_parents="$_sub_parents $_p"
			break
		}
	done
done
if [ -n "$_sub_parents" ]; then
	echo "" >>"$GITHUB_STEP_SUMMARY"
	echo "### subpackages" >>"$GITHUB_STEP_SUMMARY"
	echo "" >>"$GITHUB_STEP_SUMMARY"
	for _p in $_sub_parents; do
		_children=""
		for _sp in srcpkgs/*; do
			[ -L "$_sp" ] || continue
			[ "$(readlink "$_sp")" = "$_p" ] && _children="$_children ${_sp##*/}"
		done
		echo "**${_p}**:" >>"$GITHUB_STEP_SUMMARY"
		for _c in $_children; do
			echo "- $_c" >>"$GITHUB_STEP_SUMMARY"
		done
	done
fi

if [ -n "$removed" ]; then
	echo "" >>"$GITHUB_STEP_SUMMARY"
	echo "### Removed" >>"$GITHUB_STEP_SUMMARY"
	echo "" >>"$GITHUB_STEP_SUMMARY"
	for pkg in $removed; do
		echo "$pkg" >>"$GITHUB_STEP_SUMMARY"
	done
fi

arch_needed() {
	local target="$1" candidates="${2-$packages}"
	for pkg in $candidates; do
		pkg_arch_ok "$pkg" "$target" && return 0
	done
	return 1
}

needs_cross() {
	local target="$1"
	_cnc_visited=""
	local any_nocross=0
	for pkg in $packages; do
		local template="srcpkgs/${pkg}/template"
		[ -f "$template" ] || continue
		pkg_arch_ok "$pkg" "$target" || continue
		_check_nocross_chain "$pkg" && any_nocross=1
	done
	[ "$any_nocross" = 0 ] && arch_needed "$target"
}

needs_native() {
	local target="$1"
	_cnc_visited=""
	for pkg in $packages; do
		local template="srcpkgs/${pkg}/template"
		[ -f "$template" ] || continue
		_check_nocross_chain "$pkg" || continue
		pkg_arch_ok "$pkg" "$target" && return 0
	done
	return 1
}

add_cfg() {
	[ -n "$matrix_configs" ] && matrix_configs="${matrix_configs},"
	matrix_configs="${matrix_configs}{\"arch\":\"$1\",\"host\":\"$2\",\"runner\":\"$3\",\"platform\":\"$4\",\"test\":$5,\"native\":$6}"
}

_RUNNER="${INPUT_RUNNER:-auto}"
case "$_RUNNER" in
amd64)
	_amd64=$(arch_needed "x86_64" && echo 1 || echo 0)
	_musl=$(arch_needed "x86_64-musl" && echo 1 || echo 0)
	matrix_configs=""
	[ "$_amd64" = 1 ] && add_cfg "x86_64" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	[ "$_musl" = 1 ] && add_cfg "x86_64-musl" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	if [ -z "$matrix_configs" ]; then
		echo "Warning: no packages for amd64 archs, defaulting to x86_64" >>"$GITHUB_STEP_SUMMARY"
		add_cfg "x86_64" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	fi
	;;
arm64)
	_arm_native=$(arch_needed "aarch64" && echo 1 || echo 0)
	_arm_musl=$(arch_needed "aarch64-musl" && echo 1 || echo 0)
	matrix_configs=""
	[ "$_arm_native" = 1 ] && add_cfg "aarch64" "aarch64" "ubuntu-24.04-arm" "linux/arm64" 1 true
	[ "$_arm_musl" = 1 ] && add_cfg "aarch64-musl" "aarch64-musl" "ubuntu-24.04-arm" "linux/arm64" 1 true
	if [ -z "$matrix_configs" ]; then
		echo "Warning: no packages for arm64 archs, defaulting to x86_64" >>"$GITHUB_STEP_SUMMARY"
		add_cfg "x86_64" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	fi
	;;
nocross)
	matrix_configs=""
	arch_needed "x86_64" && add_cfg "x86_64" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	arch_needed "aarch64" && add_cfg "aarch64" "aarch64" "ubuntu-24.04-arm" "linux/arm64" 1 true
	arch_needed "x86_64-musl" && add_cfg "x86_64-musl" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	arch_needed "aarch64-musl" && add_cfg "aarch64-musl" "aarch64-musl" "ubuntu-24.04-arm" "linux/arm64" 1 true
	arch_needed "i686" && add_cfg "i686" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	if [ -z "$matrix_configs" ]; then
		echo "Warning: no packages for any arch, defaulting to x86_64" >>"$GITHUB_STEP_SUMMARY"
		add_cfg "x86_64" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	fi
	;;
self-hosted)
	matrix_configs=""
	arch_needed "x86_64" && add_cfg "x86_64" "x86_64" "self-hosted" "linux/amd64" 1 false
	needs_cross "aarch64" && add_cfg "aarch64" "x86_64" "self-hosted" "linux/amd64" 0 false
	arch_needed "x86_64-musl" && add_cfg "x86_64-musl" "x86_64" "self-hosted" "linux/amd64" 1 false
	needs_cross "aarch64-musl" && add_cfg "aarch64-musl" "x86_64" "self-hosted" "linux/amd64" 0 false
	needs_native "aarch64" && add_cfg "aarch64" "aarch64" "self-hosted" "linux/arm64" 1 true
	needs_native "aarch64-musl" && add_cfg "aarch64-musl" "aarch64-musl" "self-hosted" "linux/arm64" 1 true
	if [ -z "$matrix_configs" ]; then
		echo "Warning: no arch matched package list, defaulting to x86_64" >>"$GITHUB_STEP_SUMMARY"
		add_cfg "x86_64" "x86_64" "self-hosted" "linux/amd64" 1 false
	fi
	;;
auto | *)
	matrix_configs=""
	arch_needed "x86_64" && add_cfg "x86_64" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	needs_cross "aarch64" && add_cfg "aarch64" "x86_64" "ubuntu-latest" "linux/amd64" 0 false
	arch_needed "x86_64-musl" && add_cfg "x86_64-musl" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	needs_cross "aarch64-musl" && add_cfg "aarch64-musl" "x86_64" "ubuntu-latest" "linux/amd64" 0 false
	needs_native "aarch64" && add_cfg "aarch64" "aarch64" "ubuntu-24.04-arm" "linux/arm64" 1 true
	needs_native "aarch64-musl" && add_cfg "aarch64-musl" "aarch64-musl" "ubuntu-24.04-arm" "linux/arm64" 1 true
	arch_needed "i686" && add_cfg "i686" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	if [ -z "$matrix_configs" ]; then
		echo "Warning: no arch matched package list, defaulting to x86_64" >>"$GITHUB_STEP_SUMMARY"
		add_cfg "x86_64" "x86_64" "ubuntu-latest" "linux/amd64" 1 false
	fi
	;;
esac
echo "matrix={\"config\":[${matrix_configs}]}" >>"$GITHUB_OUTPUT"

# Keep unshipped targets out of the required matrix and autobump release plan.
compatibility_matrix=""
compatibility_packages=""
if [ "$_RUNNER" = auto ]; then
	for pkg in $packages; do
		grep -q '^nocross=' "srcpkgs/$pkg/template" && continue
		compatibility_packages="${compatibility_packages:+$compatibility_packages }$pkg"
	done
	matrix_configs=""
	for arch in armv6l armv6l-musl armv7l armv7l-musl; do
		arch_needed "$arch" "$compatibility_packages" || continue
		add_cfg "$arch" "x86_64" "ubuntu-latest" "linux/amd64" 0 false
	done
	if [ -n "$matrix_configs" ]; then
		compatibility_matrix="{\"config\":[${matrix_configs}]}"
	fi
fi
printf 'compatibility_matrix=%s\ncompatibility_packages=%s\n' \
	"$compatibility_matrix" "$compatibility_packages" >>"$GITHUB_OUTPUT"
