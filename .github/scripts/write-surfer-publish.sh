#!/usr/bin/env bash
set -euo pipefail

: "${DESTINATION:?DESTINATION must be set}"
ARCHES=${ARCHES:-}
PURGES=${PURGES:-}
AUTO_DETECT_PURGE=${AUTO_DETECT_PURGE:-false}

export PATH="/opt/xbps/usr/bin:$PATH"
case "$DESTINATION" in
	production) branch=OCO; export SURF_PATH_PREFIX='' ;;
	testing) branch=testing; export SURF_PATH_PREFIX=testing ;;
	*) echo "::error::Unsupported destination: $DESTINATION"; exit 1 ;;
esac

if [[ ${SKIP_PRUNE:-false} == true ]]; then
	export SURF_SKIP_PRUNE=1
else
	git -C extra fetch --quiet --depth=1 --no-tags origin "refs/heads/$branch"
	source_sha=$(git -C extra rev-parse HEAD)
	tip=$(git -C extra rev-parse FETCH_HEAD)
dropped=$(python3 tools/build/check-publish-sources.py \
	--git-dir extra --rev "$tip" --packages "$GITHUB_WORKSPACE/publication/packages") || {
	echo "::error::Could not verify publication artifacts against ${branch}"; exit 1; }
if [[ -n $dropped ]]; then
	while IFS= read -r path; do
		echo "::notice::Not publishing stale artifact ${path##*/}"
		rm -f -- "$path" "$path.sig2"
	done <<< "$dropped"
fi
	if [[ $source_sha != "$tip" ]]; then
		if [[ $AUTO_DETECT_PURGE == true ]]; then
			echo "::error::Stale cleanup request; dispatch again from the current $branch tip"
			exit 1
		fi
		echo "::notice::Skipping orphan pruning: source $source_sha differs from $branch tip $tip"
		export SURF_SKIP_PRUNE=1
		pending=()
		for pkg in $PURGES; do
			entry=$(git -C extra ls-tree --name-only "$tip:srcpkgs" -- "$pkg")
			if [[ -n $entry ]]; then
				echo "::notice::Skipping purge of $pkg: present on $branch"
			else
				pending+=("$pkg")
			fi
		done
		PURGES="${pending[*]}"
	fi
fi
export SURF_PURGE_PACKAGES="$PURGES"
. extra/lib/oco-key.sh
oco_key_write /tmp/private.pem
for arch in $ARCHES; do
	export ARCH="$arch" XBPS_ARCH="$arch" XBPS_TARGET_ARCH="$arch"
	dir="$GITHUB_WORKSPACE/publication/packages/$arch"
	shopt -s nullglob
	packages=("$dir"/*."${ARCH}".xbps)
	shopt -u nullglob
	if ((${#packages[@]})); then
		xbps-rindex -S --privkey /tmp/private.pem "${packages[@]}"
	fi
	(cd extra && BUILDDIR="$dir" ./ocoman -p)
done
if [[ -n $PURGES || $AUTO_DETECT_PURGE == true ]]; then
	mkdir -p "$RUNNER_TEMP/empty"
	for arch in x86_64 x86_64-musl aarch64 aarch64-musl; do
		export ARCH="$arch" XBPS_ARCH="$arch" XBPS_TARGET_ARCH="$arch"
		(cd extra && BUILDDIR="$RUNNER_TEMP/empty" ./ocoman -p)
	done
fi
