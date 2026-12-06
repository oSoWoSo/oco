#!/usr/bin/env bash
set -euo pipefail

# The writer checks out this SHA from the remote in a separate job. Generated
# metadata is local scratch state: amending HEAD would name an unpublished commit.
source_sha=$(git rev-parse HEAD)
if [[ -n ${GITHUB_OUTPUT:-} ]]; then
  echo "source_sha=$source_sha" >> "$GITHUB_OUTPUT"
else
  echo "source_sha=$source_sha"
fi

publication_dir="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/surfer-publication"
run_id="${RUN_ID:-0}"
python3 tools/repository/surfer-publish.py "$publication_dir" --create --destination production \
  --source-sha "$source_sha" --source-run-id "$run_id" --update-main-index
