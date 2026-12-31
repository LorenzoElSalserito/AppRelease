#!/usr/bin/env bash
#
# fake-gh.sh — The three GitHub CLI commands fetch-releases.sh uses, on a local
# folder with one directory per release (FAKE_GH_RELEASES). FAKE_GH_BREAK names
# a file whose download is always cut short.
#
set -euo pipefail
cd "$FAKE_GH_RELEASES"
case "$1 $2" in
  "release list") find . -mindepth 1 -maxdepth 1 -type d -printf '%P\n' | sort ;;
  "release view") find "$3" -type f -printf '%P\t%s\n' | sort ;;
  "release download")
    [[ "$4" == --dir ]] && mkdir -p "$OLDPWD/$5"
    find "$3" -type f \( -iname '*.deb' -o -iname '*.rpm' \) -exec cp -f -t "$OLDPWD/$5" {} +
    [[ -z "${FAKE_GH_BREAK:-}" || ! -f "$OLDPWD/$5/$FAKE_GH_BREAK" ]] || truncate -s 10 "$OLDPWD/$5/$FAKE_GH_BREAK" ;;
  *) echo "fake-gh: unexpected command: $*" >&2; exit 2 ;;
esac
