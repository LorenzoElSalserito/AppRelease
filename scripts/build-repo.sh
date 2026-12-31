#!/usr/bin/env bash
#
# build-repo.sh — Builds a signed APT + DNF/YUM repository from a directory of
# packages and lays out a static site ready for GitHub Pages.
#
# Inputs (environment variables):
#   ASSETS_DIR   Directory containing the downloaded release assets. Default: assets
#   OTHER_ASSETS Optional list of release files that were not downloaded, one
#                "<tag>/<name><TAB><size>" per line, as fetch-releases.sh writes
#                it. They are only linked, so it needs RELEASES_BASE_URL.
#   SITE_DIR     Output directory for the static site.            Default: _site
#   BASE_URL     Public base URL of the landing site (GitHub Pages),
#                no trailing slash.                                Required.
#   RELEASES_BASE_URL  Base URL of the GitHub release downloads, e.g.
#                https://github.com/owner/repo/releases/download. When set, the
#                assets that are not .deb/.rpm are linked there instead of being
#                copied into the repository: they are not part of the APT/DNF
#                indexes, so duplicating them only burns storage.
#   PKG_BASE_URL Public base URL of the package storage (Cloudflare R2),
#                no trailing slash. Defaults to BASE_URL, i.e. everything is
#                served from a single host.
#   GPG_KEY_ID   Fingerprint or key id used for signing.          Required.
#   GPG_PASSPHRASE_FILE  Optional file holding the key passphrase.
#   REPO_NAME    Human readable repository name.                  Default: AppRelease
#   APT_SUITE    APT suite/codename.                              Default: stable
#   APT_COMPONENT APT component.                                  Default: main
#
# Besides the site, the build writes $SITE_DIR/.upload-manifest.tsv: one line
# per package file, "<path under SITE_DIR><TAB><fingerprint>". The fingerprint
# is the SHA-256 of the file exactly as published, i.e. for RPMs after signing,
# which is the hash the DNF metadata advertises. The publish step compares it
# with the copy stored next to the packages to decide what to upload, so a
# rebuilt binary is replaced even when its name and size are not.
#
set -euo pipefail

ASSETS_DIR="${ASSETS_DIR:-assets}"
SITE_DIR="${SITE_DIR:-_site}"
REPO_NAME="${REPO_NAME:-AppRelease}"
APT_SUITE="${APT_SUITE:-stable}"
APT_COMPONENT="${APT_COMPONENT:-main}"
: "${BASE_URL:?BASE_URL must be set}"
: "${GPG_KEY_ID:?GPG_KEY_ID must be set}"

BASE_URL="${BASE_URL%/}"
# Package payloads can live on a different host from the landing page: GitHub
# Pages caps a published site at 1 GB, which a repository of desktop
# applications blows through immediately.
PKG_BASE_URL="${PKG_BASE_URL:-$BASE_URL}"
PKG_BASE_URL="${PKG_BASE_URL%/}"

# Short name used for the files a client installs: keyring, pinning, package.
REPO_ID="${REPO_NAME,,}"
KEYRING_NAME="$REPO_ID-archive-keyring"

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

# ---------------------------------------------------------------------------
# GPG helpers
# ---------------------------------------------------------------------------
gpg_args=(--batch --yes --no-tty --armor --local-user "$GPG_KEY_ID")
have_passphrase=0
if [[ -n "${GPG_PASSPHRASE_FILE:-}" && -s "${GPG_PASSPHRASE_FILE:-}" ]]; then
  have_passphrase=1
  gpg_args+=(--pinentry-mode loopback --passphrase-file "$GPG_PASSPHRASE_FILE")
fi

gpg_sign() { gpg "${gpg_args[@]}" "$@"; }

# `rpmsign` drives gpg on its own and offers no way to hand it a passphrase, so
# when the key is protected we cache the passphrase in gpg-agent up front. This
# touches the gpg-agent configuration, hence it only runs when a passphrase file
# was explicitly provided.
preset_passphrase_in_agent() {
  (( have_passphrase )) || return 0

  local home="${GNUPGHOME:-$HOME/.gnupg}"
  local conf="$home/gpg-agent.conf"
  local preset_bin line
  mkdir -p "$home"; chmod 700 "$home"
  touch "$conf"

  for line in allow-loopback-pinentry allow-preset-passphrase \
              "default-cache-ttl 34560000" "max-cache-ttl 34560000"; do
    grep -qxF "$line" "$conf" || printf '%s\n' "$line" >> "$conf"
  done

  gpgconf --kill gpg-agent >/dev/null 2>&1 || true
  gpgconf --launch gpg-agent >/dev/null 2>&1 || true

  preset_bin=$(command -v gpg-preset-passphrase \
    || echo /usr/lib/gnupg/gpg-preset-passphrase)
  if [[ ! -x "$preset_bin" ]]; then
    log "WARNING: gpg-preset-passphrase not found; RPM signing may fail"
    return 0
  fi

  local grip
  while read -r grip; do
    [[ -n "$grip" ]] || continue
    "$preset_bin" --preset --passphrase "$(cat "$GPG_PASSPHRASE_FILE")" "$grip" \
      || log "WARNING: could not preset passphrase for keygrip $grip"
  done < <(gpg --batch --with-colons --with-keygrip --list-secret-keys "$GPG_KEY_ID" \
           | awk -F: '/^grp:/ {print $10}')
}

# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------
rm -rf "$SITE_DIR"
mkdir -p "$SITE_DIR/deb/pool/$APT_COMPONENT" "$SITE_DIR/rpm" "$SITE_DIR/files"

log "Exporting public key"
gpg --batch --yes --armor --export "$GPG_KEY_ID" > "$SITE_DIR/public-key.asc"
# Binary copy, handy for /etc/apt/keyrings and for `rpm --import`.
gpg --batch --yes --export "$GPG_KEY_ID" > "$SITE_DIR/public-key.gpg"
if [[ ! -s "$SITE_DIR/public-key.asc" ]]; then
  echo "ERROR: exported public key is empty — is GPG_KEY_ID correct?" >&2
  exit 1
fi
# The name and the binary form Debian asks third-party repositories to use. It
# is served next to the landing page and at the root of the APT repository.
cp "$SITE_DIR/public-key.gpg" "$SITE_DIR/$KEYRING_NAME.pgp"
cp "$SITE_DIR/public-key.gpg" "$SITE_DIR/deb/$KEYRING_NAME.pgp"

# ---------------------------------------------------------------------------
# Collect assets
# ---------------------------------------------------------------------------
shopt -s nullglob nocaseglob globstar

# Path under SITE_DIR -> content fingerprint. Keyed by destination, so when two
# releases carry the same file name the fingerprint follows the copy that wins.
declare -A upload_fpr
sha256_of() { sha256sum "$1" | cut -d' ' -f1; }

# Where a .deb belongs in the pool, relative to SITE_DIR. The path comes from
# the package's own metadata, laid out as Debian and reprepro do
# (pool/main/d/doku/doku_1.0.0_amd64.deb), so release assets can be named freely.
pool_path() {
  local pkg ver arch src prefix
  pkg="$(dpkg-deb -f "$1" Package)"
  ver="$(dpkg-deb -f "$1" Version)"
  arch="$(dpkg-deb -f "$1" Architecture)"
  src="$(dpkg-deb -f "$1" Source)"
  if [[ -z "$pkg" || -z "$ver" || -z "$arch" ]]; then
    echo "ERROR: $1 lacks Package, Version or Architecture" >&2
    return 1
  fi
  src="${src%% *}"; src="${src:-$pkg}"
  prefix="${src:0:1}"
  [[ "$src" == lib?* ]] && prefix="${src:0:4}"
  printf 'deb/pool/%s/%s/%s/%s_%s_%s.deb\n' \
    "$APT_COMPONENT" "$prefix" "$src" "$pkg" "${ver#*:}" "$arch"
}

# For the landing page: the name each package had in its release, and the
# packages that changed name, "<old><TAB><new>". The packages made here have no
# release name and are not on the page.
origins="$SITE_DIR/.deb-origins.tsv"
renamed="$SITE_DIR/.renamed.tsv"
: > "$origins"
: > "$renamed"

# add_deb FILE [NAME IN THE RELEASE]
add_deb() {
  local f=$1 origin=${2:-} rel sum
  rel="$(pool_path "$f")"
  sum="$(sha256_of "$f")"
  if [[ -n "${upload_fpr[$rel]:-}" && "${upload_fpr[$rel]}" != "$sum" ]]; then
    echo "::warning::$(basename "$rel") is in more than one release with different contents: $f wins. APT expects a new version for every new build."
  fi
  mkdir -p "$SITE_DIR/$(dirname "$rel")"
  # Linked where possible: with a few releases the copies would fill the runner.
  ln -f "$f" "$SITE_DIR/$rel" 2>/dev/null || cp -f "$f" "$SITE_DIR/$rel"
  upload_fpr["$rel"]="$sum"
  [[ -z "$origin" ]] || printf '%s\t%s\n' "$rel" "$origin" >> "$origins"
}

deb_count=0
for f in "$ASSETS_DIR"/**/*.deb; do
  [[ -f "$f" ]] || continue
  add_deb "$f" "$(basename "$f")"
  deb_count=$((deb_count + 1))
done

rpm_count=0
for f in "$ASSETS_DIR"/**/*.rpm "$ASSETS_DIR"/*.rpm; do
  [[ -f "$f" ]] || continue
  cp -f "$f" "$SITE_DIR/rpm/"
  # Fingerprinted after signing, in build_rpm.
  rpm_count=$((rpm_count + 1))
done

# Everything else (AppImage, tarballs, checksums, ...) is not indexed by APT or
# DNF, so there is nothing to gain from re-hosting it. With RELEASES_BASE_URL
# set we only record name and size and link straight back to the GitHub release;
# without it, we fall back to publishing a copy.
other_count=0
other_manifest="$SITE_DIR/.other-assets.tsv"
: > "$other_manifest"
while IFS= read -r -d '' f; do
  rel="${f#"$ASSETS_DIR"/}"
  case "${rel,,}" in
    *.deb|*.rpm) continue ;;
  esac
  printf '%s\t%s\n' "$rel" "$(stat -c %s "$f")" >> "$other_manifest"
  if [[ -z "${RELEASES_BASE_URL:-}" ]]; then
    mkdir -p "$SITE_DIR/files/$(dirname "$rel")"
    cp -f "$f" "$SITE_DIR/files/$rel"
    upload_fpr["files/$rel"]="$(sha256_of "$f")"
  fi
  other_count=$((other_count + 1))
done < <(find "$ASSETS_DIR" -type f -print0 2>/dev/null || true)
if [[ -n "${RELEASES_BASE_URL:-}" && -s "${OTHER_ASSETS:-}" ]]; then
  cat "$OTHER_ASSETS" >> "$other_manifest"
  other_count=$((other_count + $(wc -l < "$OTHER_ASSETS")))
fi

shopt -u nocaseglob globstar

log "Collected: ${deb_count} deb, ${rpm_count} rpm, ${other_count} other file(s)"

# ---------------------------------------------------------------------------
# Keyring package
# ---------------------------------------------------------------------------
# Delivers updates of the signing certificate, such as a later expiry date, to
# the machines that already use the repository. The version is the date of the
# newest signature in the certificate and the archive is not compressed, so the
# same certificate always gives the same file.
build_keyring_package() {
  local stamp ver uid work
  stamp="$(gpg --batch --with-colons --list-sigs "$GPG_KEY_ID" \
           | awk -F: '$1 == "sig" && $6 > t {t = $6} END {print t + 0}')"
  ver="$(date -u -d "@$stamp" +%Y.%m.%d.%H%M%S)"
  uid="$(gpg --batch --with-colons --list-keys "$GPG_KEY_ID" \
         | awk -F: '$1 == "uid" && !u {u = $10} END {print u}')"

  log "Building $KEYRING_NAME $ver"
  work="$(mktemp -d)"
  install -d -m 0755 "$work/root" "$work/root/DEBIAN" "$work/root/usr" \
    "$work/root/usr/share" "$work/root/usr/share/keyrings"
  install -m 0644 "$SITE_DIR/public-key.gpg" "$work/root/usr/share/keyrings/$KEYRING_NAME.pgp"
  cat > "$work/root/DEBIAN/control" <<EOF
Package: $KEYRING_NAME
Version: $ver
Architecture: all
Maintainer: $uid
Section: misc
Priority: optional
Homepage: $BASE_URL
Description: OpenPGP certificate of the $REPO_NAME repository
 The certificate that APT uses to check the packages of $REPO_NAME. Keep this
 package installed to receive updates of the certificate.
EOF
  chmod 0644 "$work/root/DEBIAN/control"
  SOURCE_DATE_EPOCH="$stamp" dpkg-deb -Znone --root-owner-group \
    --build "$work/root" "$work/$KEYRING_NAME.deb" >/dev/null
  add_deb "$work/$KEYRING_NAME.deb"
  rm -rf "$work"
}

# ---------------------------------------------------------------------------
# Packages that changed name
# ---------------------------------------------------------------------------
# DNF follows "Obsoletes" by itself; `apt upgrade` never moves to a package with
# another name. As in Debian, the old name goes on as an empty package, one step
# newer, that depends on the new one. It is made for every .deb whose Conflicts
# or Breaks and Replaces name the old package up to a version, such as
# "nota-desktop (<= 1.1.0)": without the version the two could not be installed
# together, and nothing is made.
build_transitional_packages() {
  local f pkg ver old upto stamp work
  while IFS= read -r f; do
    pkg="$(dpkg-deb -f "$f" Package)"
    ver="$(dpkg-deb -f "$f" Version)"
    while read -r old upto; do
      grep -qxF "$old $upto" < <(dpkg-deb -f "$f" Conflicts Breaks | relations) || continue
      dpkg --compare-versions "$ver.1" gt "$upto" || continue
      grep -qxF "$old"$'\t'"$pkg" "$renamed" || printf '%s\t%s\n' "$old" "$pkg" >> "$renamed"

      log "Building $old $ver.1, which brings $pkg"
      stamp="$(dpkg-deb --ctrl-tarfile "$f" | tar -tv --full-time --utc | awk 'NR == 1 {print $4 " " $5}')"
      work="$(mktemp -d)"
      install -d -m 0755 "$work/root" "$work/root/DEBIAN"
      cat > "$work/root/DEBIAN/control" <<EOF
Package: $old
Version: $ver.1
Architecture: all
Maintainer: $(dpkg-deb -f "$f" Maintainer)
Depends: $pkg (>= $ver)
Section: oldlibs
Priority: optional
Description: transitional package for $pkg
 This package is empty. It brings $pkg, the new name of $old,
 to the computers that have the old one, and can be removed afterwards.
EOF
      chmod 0644 "$work/root/DEBIAN/control"
      SOURCE_DATE_EPOCH="$(date -u -d "$stamp" +%s)" dpkg-deb -Znone --root-owner-group \
        --build "$work/root" "$work/$old.deb" >/dev/null
      add_deb "$work/$old.deb"
      rm -rf "$work"
    done < <(dpkg-deb -f "$f" Replaces | relations)
  done < <(find "$SITE_DIR/deb/pool" -name '*.deb' | LC_ALL=C sort)
}

# "Conflicts: a (<= 1), b" -> "a 1": the relations of a control field that stop
# at a version, one per line.
relations() {
  sed 's/^[A-Za-z]*: //' | tr ',' '\n' | sed -nE 's/^ *([a-z0-9][a-z0-9+.-]+) *\(<= *([^ )]+)\) *$/\1 \2/p'
}

# ---------------------------------------------------------------------------
# APT repository
# ---------------------------------------------------------------------------
build_apt() {
  local root="$SITE_DIR/deb"
  local dist_dir="$root/dists/$APT_SUITE"

  if (( deb_count == 0 )); then
    log "No .deb packages — skipping APT index"
    return 0
  fi

  build_transitional_packages
  build_keyring_package

  log "Building APT index"
  mkdir -p "$dist_dir/$APT_COMPONENT"

  local all_packages
  all_packages="$(mktemp)"
  # MD5 and SHA-1 are left out: APT no longer trusts either.
  ( cd "$root" && apt-ftparchive \
      -o APT::FTPArchive::MD5=false -o APT::FTPArchive::SHA1=false \
      packages "pool/$APT_COMPONENT" ) > "$all_packages"

  # Split the flat Packages file per architecture. Packages marked
  # `Architecture: all` are replicated into every concrete architecture index so
  # that clients always see them, regardless of their APT version.
  local arch_list
  arch_list="$(python3 - "$all_packages" "$dist_dir" "$APT_COMPONENT" <<'PY'
import os, sys

packages_file, dist_dir, component = sys.argv[1], sys.argv[2], sys.argv[3]

with open(packages_file, "r", encoding="utf-8") as fh:
    raw = fh.read()

# Sorted, so the same packages always give the same index: apt-ftparchive lists
# them in the order the file system returns.
stanzas = sorted(s.strip("\n") for s in raw.split("\n\n") if s.strip())

def arch_of(stanza):
    for line in stanza.splitlines():
        if line.lower().startswith("architecture:"):
            return line.split(":", 1)[1].strip()
    return "all"

by_arch = {}
for stanza in stanzas:
    by_arch.setdefault(arch_of(stanza), []).append(stanza)

concrete = sorted(a for a in by_arch if a != "all")
if not concrete:
    concrete = ["all"]

for arch in concrete:
    entries = list(by_arch.get(arch, []))
    if arch != "all":
        entries += by_arch.get("all", [])
    target = os.path.join(dist_dir, component, "binary-" + arch)
    os.makedirs(target, exist_ok=True)
    with open(os.path.join(target, "Packages"), "w", encoding="utf-8") as fh:
        for stanza in entries:
            fh.write(stanza.rstrip("\n") + "\n\n")

print(" ".join(concrete))
PY
)"
  rm -f "$all_packages"

  log "Architectures: $arch_list"

  local arch
  for arch in $arch_list; do
    local bindir="$dist_dir/$APT_COMPONENT/binary-$arch"
    gzip -9 -n -k -f "$bindir/Packages"
    xz -9 -k -f "$bindir/Packages" 2>/dev/null || true
    # Minimal per-component Release file, required by strict APT clients.
    cat > "$bindir/Release" <<EOF
Archive: $APT_SUITE
Component: $APT_COMPONENT
Origin: $REPO_NAME
Label: $REPO_NAME
Architecture: $arch
EOF
  done

  rm -f "$dist_dir/Release" "$dist_dir/Release.gpg" "$dist_dir/InRelease"
  # Written outside dists/ and moved in afterwards: redirecting straight into
  # $dist_dir/Release creates the file before apt-ftparchive scans the
  # directory, and the Release would then list itself with a bogus hash.
  ( cd "$root" && apt-ftparchive \
      -o "APT::FTPArchive::Release::Origin=$REPO_NAME" \
      -o "APT::FTPArchive::Release::Label=$REPO_NAME" \
      -o "APT::FTPArchive::Release::Suite=$APT_SUITE" \
      -o "APT::FTPArchive::Release::Codename=$APT_SUITE" \
      -o "APT::FTPArchive::Release::Architectures=$arch_list" \
      -o "APT::FTPArchive::Release::Components=$APT_COMPONENT" \
      -o "APT::FTPArchive::Release::Description=$REPO_NAME package repository" \
      -o APT::FTPArchive::Release::Acquire-By-Hash=yes \
      -o APT::FTPArchive::MD5=false -o APT::FTPArchive::SHA1=false \
      release "dists/$APT_SUITE" ) > "$root/Release.tmp"
  mv "$root/Release.tmp" "$dist_dir/Release"

  # Every index is also served under its own hash. A client that already holds
  # the previous Release file keeps finding the indexes it describes while a new
  # version is being uploaded, instead of stopping on "Hash Sum mismatch".
  local algo digest name
  while read -r algo digest name; do
    install -D -m 0644 "$dist_dir/$name" \
      "$dist_dir/$(dirname "$name")/by-hash/$algo/$digest"
  done < <(awk '/^[A-Za-z0-9-]+:/ {algo = substr($1, 1, length($1) - 1); next}
                NF == 3 {print algo, $1, $3}' "$dist_dir/Release")

  log "Signing APT Release"
  gpg_sign --detach-sign --output "$dist_dir/Release.gpg" "$dist_dir/Release"
  gpg_sign --clearsign  --output "$dist_dir/InRelease"    "$dist_dir/Release"
}

# ---------------------------------------------------------------------------
# RPM repository
# ---------------------------------------------------------------------------
build_rpm() {
  local root="$SITE_DIR/rpm"

  if (( rpm_count == 0 )); then
    log "No .rpm packages — skipping DNF index"
    return 0
  fi

  log "Signing RPM packages"
  preset_passphrase_in_agent

  # The signature is made deterministic: an OpenPGP signature embeds its
  # creation time, so signing the same package on every run would produce new
  # bytes each time, and DNF metadata would advertise a hash that the copy
  # already on R2 no longer matches. Pinning the time to the package's build
  # time (or just after the newest signing key, which gpg requires) makes the
  # same package + key give the same file, so unchanged RPMs are not uploaded.
  local key_time
  key_time=$(gpg --batch --with-colons --list-secret-keys "$GPG_KEY_ID" \
             | awk -F: '/^(sec|ssb):/ && $6 > t {t = $6} END {print t + 0}')

  # Macros are passed on the command line so that no state is written to
  # $HOME/.rpmmacros; `--addsign` replaces any pre-existing signature, which
  # makes re-running the build safe.
  local f built sig_time
  for f in "$root"/*.rpm; do
    [[ -f "$f" ]] || continue
    built=$(rpm -qp --nosignature --qf '%{BUILDTIME}' "$f" 2>/dev/null || true)
    [[ "$built" =~ ^[0-9]+$ ]] || built=0
    sig_time=$(( built > key_time ? built : key_time + 1 ))
    # Never in the future: verifiers reject signatures made after "now". A key
    # created a moment ago (as in the tests) puts key_time + 1 just ahead of
    # the clock; wait for it instead of clamping, because a clamped time would
    # differ between runs and change the signed bytes. Only a build time far
    # in the future (bad clock on the build machine) is clamped.
    while (( sig_time > $(date +%s) && sig_time - $(date +%s) <= 5 )); do sleep 1; done
    (( sig_time <= $(date +%s) )) || sig_time=$(date +%s)
    rpmsign \
      --define "_signature gpg" \
      --define "_gpg_name $GPG_KEY_ID" \
      --define "_gpg_path ${GNUPGHOME:-$HOME/.gnupg}" \
      --define "__gpg $(command -v gpg)" \
      --define "_gpg_sign_cmd_extra_args --faked-system-time ${sig_time}!" \
      --addsign "$f" >/dev/null
    upload_fpr["rpm/$(basename "$f")"]="$(sha256_of "$f")"
  done

  log "Building DNF metadata"
  createrepo_c --update --database "$root"

  log "Signing repomd.xml"
  rm -f "$root/repodata/repomd.xml.asc"
  gpg_sign --detach-sign --output "$root/repodata/repomd.xml.asc" "$root/repodata/repomd.xml"
}

build_apt
build_rpm

: > "$SITE_DIR/.upload-manifest.tsv"
for rel in "${!upload_fpr[@]}"; do
  printf '%s\t%s\n' "$rel" "${upload_fpr[$rel]}"
done | LC_ALL=C sort > "$SITE_DIR/.upload-manifest.tsv"

# ---------------------------------------------------------------------------
# Client configuration snippets
# ---------------------------------------------------------------------------
log "Writing client configuration files"

# deb822 sources file (Debian 12+/Ubuntu 22.04+ and any modern APT).
cat > "$SITE_DIR/apprelease.sources" <<EOF
Types: deb
URIs: $PKG_BASE_URL/deb
Suites: $APT_SUITE
Components: $APT_COMPONENT
Signed-By: /usr/share/keyrings/$KEYRING_NAME.pgp
EOF

# One-line legacy format, for older APT.
cat > "$SITE_DIR/apprelease.list" <<EOF
deb [signed-by=/usr/share/keyrings/$KEYRING_NAME.pgp] $PKG_BASE_URL/deb $APT_SUITE $APT_COMPONENT
EOF

# Pinning. At priority 100 the applications install and upgrade as usual, but
# this repository can never replace a package of the distribution. It names the
# host, which the user controls, and not a field of the Release file.
pkg_host="${PKG_BASE_URL#*://}"; pkg_host="${pkg_host%%/*}"
cat > "$SITE_DIR/apprelease.pref" <<EOF
Package: *
Pin: origin ${pkg_host%%:*}
Pin-Priority: 100
EOF

cat > "$SITE_DIR/apprelease.repo" <<EOF
[$REPO_NAME]
name=$REPO_NAME
baseurl=$PKG_BASE_URL/rpm
enabled=1
gpgcheck=1
repo_gpgcheck=1
gpgkey=$BASE_URL/public-key.asc
EOF

# ---------------------------------------------------------------------------
# Landing page
# ---------------------------------------------------------------------------
KEY_FPR="$(gpg --batch --with-colons --fingerprint "$GPG_KEY_ID" 2>/dev/null \
  | awk -F: '/^fpr:/ {print $10; exit}')"
BUILT_AT="$(date -u '+%Y-%m-%d %H:%M UTC')"

# The page itself lives in render-landing.py; its fonts and icon in ../site.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cp -R "$SCRIPT_DIR/../site/." "$SITE_DIR/"
python3 "$SCRIPT_DIR/render-landing.py" "$SITE_DIR" "$BASE_URL" "$REPO_NAME" \
        "$APT_SUITE" "$APT_COMPONENT" "${KEY_FPR:-unknown}" "$BUILT_AT" \
        "$PKG_BASE_URL" "${RELEASES_BASE_URL:-}"

# Prevent Jekyll from stripping directories that begin with an underscore.
rm -f "$other_manifest" "$origins" "$renamed"
touch "$SITE_DIR/.nojekyll"

log "Site ready in $SITE_DIR"
