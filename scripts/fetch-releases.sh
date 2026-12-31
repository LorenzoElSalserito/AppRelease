#!/usr/bin/env bash
#
# fetch-releases.sh — Downloads the .deb and .rpm of every published GitHub
# release, and lists the other files without downloading them.
#
# Inputs (environment variables):
#   ASSETS_DIR    Where the packages go, one folder per release.  Default: assets
#   OTHER_ASSETS  List of the other files (AppImage, dmg, ...), one line each:
#                 "<tag>/<name><TAB><size>".           Default: other-assets.tsv
#   GH_TOKEN, GH_REPO  Read by the GitHub CLI.
#
# A package that is missing or cut short stops the run: the publish step drops
# from the repository whatever is not here, so an incomplete download would
# withdraw packages that are still published.
#
set -euo pipefail

ASSETS_DIR="${ASSETS_DIR:-assets}"
OTHER_ASSETS="${OTHER_ASSETS:-other-assets.tsv}"
mkdir -p "$ASSETS_DIR"
: > "$OTHER_ASSETS"

# Drafts have no public assets; skip them. Pre-releases are included so that
# beta packages are still installable.
tags=$(gh release list --limit 500 --json tagName,isDraft \
       --jq '.[] | select(.isDraft == false) | .tagName')

if [[ -z "$tags" ]]; then
  echo "No published releases found — the site will be built empty."
  exit 0
fi

# complete DIR LIST — every package of LIST is in DIR with its full size.
complete() {
  local name size
  while IFS=$'\t' read -r name size; do
    [[ -f "$1/$name" && "$(stat -c %s "$1/$name")" == "$size" ]] || return 1
  done <<< "$2"
}

while IFS= read -r tag; do
  echo "::group::$tag"
  files=$(gh release view "$tag" --json assets --jq '.assets[] | [.name, .size] | @tsv')
  packages=$(grep -iE $'\\.(deb|rpm)\t' <<< "$files" || true)
  { grep -ivE $'\\.(deb|rpm)\t' <<< "$files" || true; } \
    | awk -v tag="$tag" 'NF { print tag "/" $0 }' >> "$OTHER_ASSETS"

  if [[ -n "$packages" ]]; then
    for attempt in 1 2 3; do
      gh release download "$tag" --dir "$ASSETS_DIR/$tag" --clobber \
        --pattern '*.[dD][eE][bB]' --pattern '*.[rR][pP][mM]' || true
      complete "$ASSETS_DIR/$tag" "$packages" && break
      if (( attempt == 3 )); then
        echo "::error::The packages of $tag did not download completely: nothing is published."
        exit 1
      fi
      sleep "${RETRY_PAUSE:-10}"
    done
  fi
  echo "::endgroup::"
done <<< "$tags"

find "$ASSETS_DIR" -type f | sort
