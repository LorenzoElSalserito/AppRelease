#!/usr/bin/env bash
#
# publish-flow.sh — End-to-end tests for the release -> R2 publish path.
#
# Every run goes through the real code: scripts/build-repo.sh builds and signs
# the repository, and the "Publish packages to Cloudflare R2" step is extracted
# verbatim from .github/workflows/publish-repo.yml. Only the AWS CLI is replaced,
# by tests/fake-aws.py, which keeps the bucket in a local directory.
#
# After each scenario the bucket is checked the way a client would see it:
# tests/check-bucket.py compares every index entry with the stored object, gpg
# verifies the signatures, and apt-get (unprivileged, pointed at the bucket)
# downloads each package and must get exactly the binary of the current
# release. RPM scenarios run when rpmbuild and createrepo_c are installed, and
# are reported as skipped otherwise.
#
# Usage: tests/publish-flow.sh        (no root needed, no network)
#
set -euo pipefail
export LC_ALL=C

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/publish-flow.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

export GNUPGHOME="$WORK/gnupg"
BUCKET="$WORK/bucket"
RELEASES="$WORK/releases"   # one directory per published GitHub release
SRC="$WORK/src"             # pristine copy of every binary, to compare against
AWS_LOG="$WORK/aws.log"
mkdir -p "$GNUPGHOME" "$BUCKET" "$RELEASES" "$SRC" "$WORK/bin" "$WORK/runner"
chmod 700 "$GNUPGHOME"

passed=0; failed=0; skipped=0
pass() { printf '  \033[32mok\033[0m   %s\n' "$*"; passed=$((passed + 1)); }
fail() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; failed=$((failed + 1)); }
skip() { printf '  \033[33mskip\033[0m %s\n' "$*"; skipped=$((skipped + 1)); }
scenario() { printf '\n\033[1m%s\033[0m\n' "$*"; : > "$AWS_LOG"; }

have_rpm=0
if command -v rpmbuild >/dev/null && command -v createrepo_c >/dev/null; then
  have_rpm=1
fi

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
new_key() {
  gpg --batch --passphrase '' --quick-gen-key "AppRelease test $1 <test@example.invalid>" \
      ed25519 sign 1d 2>/dev/null
  gpg --batch --with-colons --list-secret-keys "AppRelease test $1" \
    | awk -F: '/^fpr:/ {print $10; exit}'
}
KEY="$(new_key one)"

# The publish step, exactly as the workflow runs it.
python3 - "$ROOT/.github/workflows/publish-repo.yml" "$WORK/publish-step.sh" <<'PY'
import sys, yaml
wf = yaml.safe_load(open(sys.argv[1]))
steps = [s for s in wf["jobs"]["build"]["steps"] if s.get("name") == "Publish packages to Cloudflare R2"]
assert len(steps) == 1, "publish step not found in the workflow"
open(sys.argv[2], "w").write(steps[0]["run"])
PY
printf '#!/bin/sh\nexec python3 "%s" "$@"\n' "$ROOT/tests/fake-aws.py" > "$WORK/bin/aws"
chmod +x "$WORK/bin/aws"

# payload SEED: 8 KiB of bytes derived from SEED. Same length for every seed,
# so two builds of the same package differ in content but not in size.
payload() { python3 -c "import random,sys; sys.stdout.buffer.write(random.Random('$1').randbytes(8192))"; }

# make_deb TAG NAME VERSION SEED
make_deb() {
  local tag=$1 name=$2 ver=$3 seed=$4 d="$WORK/build/deb-$2-$4"
  rm -rf "$d"; mkdir -p "$d/DEBIAN" "$d/usr/share/$name" "$RELEASES/$tag"
  payload "$seed" > "$d/usr/share/$name/data.bin"
  printf 'Package: %s\nVersion: %s\nArchitecture: amd64\nMaintainer: Test <test@example.invalid>\nDescription: test package\n' \
    "$name" "$ver" > "$d/DEBIAN/control"
  find "$d" -exec touch -h -d @1700000000 {} +
  SOURCE_DATE_EPOCH=1700000000 dpkg-deb -Znone --root-owner-group --build "$d" \
    "$RELEASES/$tag/${name}_${ver}_amd64.deb" >/dev/null
  cp "$RELEASES/$tag/${name}_${ver}_amd64.deb" "$SRC/${name}_${ver}_amd64.deb"
}

# make_rpm TAG NAME VERSION SEED
make_rpm() {
  (( have_rpm )) || return 0
  local tag=$1 name=$2 ver=$3 seed=$4 top="$WORK/build/rpm-$2-$4"
  rm -rf "$top"; mkdir -p "$top/SOURCES" "$top/SPECS" "$RELEASES/$tag"
  payload "$seed" > "$top/SOURCES/data.bin"
  cat > "$top/SPECS/$name.spec" <<EOF
Name: $name
Version: $ver
Release: 1
Summary: test package
License: MIT
BuildArch: x86_64
Source0: data.bin
%description
test package
%install
install -D -m 0644 %{SOURCE0} %{buildroot}/usr/share/$name/data.bin
%files
/usr/share/$name/data.bin
EOF
  SOURCE_DATE_EPOCH=1700000000 rpmbuild -bb --quiet \
    --define "_topdir $top" --define "_binary_payload w0.ufdio" \
    --define "use_source_date_epoch_as_buildtime 1" --define "_buildhost test" \
    --define "debug_package %{nil}" --define "_build_id_links none" \
    "$top/SPECS/$name.spec" >/dev/null 2>&1
  cp "$top/RPMS/x86_64/$name-$ver-1.x86_64.rpm" "$RELEASES/$tag/"
}

delete_release() { rm -rf "$RELEASES/$1"; }

# publish [force] — one workflow run over the releases that exist right now.
# Returns the exit status of the publish step.
publish() {
  local force=${1:-false} run="$WORK/run"
  rm -rf "$run"; mkdir -p "$run/assets"
  cp -R "$RELEASES/." "$run/assets/"
  ( cd "$run" && ASSETS_DIR=assets SITE_DIR=_site BASE_URL=https://example.invalid/AppRelease \
      PKG_BASE_URL=https://pkg.example.invalid \
      RELEASES_BASE_URL=https://github.com/example/AppRelease/releases/download \
      GPG_KEY_ID="$KEY" "$ROOT/scripts/build-repo.sh" ) > "$WORK/build.log" 2>&1 \
    || { cat "$WORK/build.log"; return 90; }
  ( cd "$run" && PATH="$WORK/bin:$PATH" FAKE_S3_ROOT="$BUCKET" FAKE_AWS_LOG="$AWS_LOG" \
      R2_BUCKET=apprelease R2_ENDPOINT=https://r2.invalid RUNNER_TEMP="$WORK/runner" \
      FORCE_UPLOAD="$force" bash "$WORK/publish-step.sh" ) > "$WORK/publish.log" 2>&1
}

puts() { grep -cE "^PUT (deb/pool|rpm/[^r]|files/)" "$AWS_LOG" || true; }

# ---------------------------------------------------------------------------
# Client-side verification
# ---------------------------------------------------------------------------
apt_opts() {
  local a="$WORK/apt"
  printf '%s\n' -o "Dir::Etc::SourceList=$a/sources.list" -o Dir::Etc::SourceParts=/nonexistent \
    -o "Dir::State::Lists=$a/lists" -o "Dir::State::status=$a/status" -o "Dir::Cache=$a/cache" \
    -o Debug::NoLocking=1 -o APT::Architecture=amd64 -o APT::Architectures::=amd64 \
    -o "APT::Sandbox::User=$(id -un)" -q
}

# verify EXPECTED_FILE... — the bucket as a client sees it. "-" means empty.
verify() {
  local what="$1"; shift
  local ok=1 out
  if ! out=$(python3 "$ROOT/tests/check-bucket.py" "$BUCKET" "$@"); then
    printf '%s\n' "$out"; ok=0
  fi
  if [[ -f "$BUCKET/deb/dists/stable/InRelease" ]] \
     && ! gpg --batch --verify "$BUCKET/deb/dists/stable/InRelease" >/dev/null 2>&1; then
    echo "  FAIL InRelease signature does not verify"; ok=0
  fi
  if [[ -f "$BUCKET/rpm/repodata/repomd.xml" ]] \
     && ! gpg --batch --verify "$BUCKET/rpm/repodata/repomd.xml.asc" "$BUCKET/rpm/repodata/repomd.xml" >/dev/null 2>&1; then
    echo "  FAIL repomd.xml signature does not verify"; ok=0
  fi

  # apt-get downloads every expected .deb and must get the current binary.
  local a="$WORK/apt" f name ver
  local -a opts; mapfile -t opts < <(apt_opts)
  rm -rf "$a"; mkdir -p "$a/lists/partial" "$a/cache/archives/partial" "$a/dl"; : > "$a/status"
  gpg --batch --armor --export > "$a/key.asc"
  echo "deb [signed-by=$a/key.asc] file://$BUCKET/deb stable main" > "$a/sources.list"
  for f in "$@"; do
    [[ "$f" == *.deb ]] || continue
    if [[ ! -f "$a/lists/updated" ]]; then
      if ! apt-get "${opts[@]}" update > "$a/update.log" 2>&1 || grep -qE '^(W|E):' "$a/update.log"; then
        sed 's/^/  apt: /' "$a/update.log"; echo "  FAIL apt-get update"; ok=0; break
      fi
      touch "$a/lists/updated"
    fi
    IFS=_ read -r name ver _ <<< "$f"
    if ! ( cd "$a/dl" && apt-get "${opts[@]}" download "$name=$ver" ) > "$a/dl.log" 2>&1; then
      sed 's/^/  apt: /' "$a/dl.log"; echo "  FAIL apt-get download $name=$ver"; ok=0
    elif ! cmp -s "$a/dl/$f" "$SRC/$f"; then
      echo "  FAIL apt-get downloaded a $f that is not the current release binary"; ok=0
    fi
  done

  # rpm: the stored package must verify against the signing key.
  if (( have_rpm )); then
    local db="$WORK/rpmdb"; rm -rf "$db"; mkdir -p "$db"
    gpg --batch --armor --export "$KEY" > "$WORK/key-current.asc"
    rpmkeys --dbpath "$db" --import "$WORK/key-current.asc"
    for f in "$@"; do
      [[ "$f" == *.rpm ]] || continue
      if ! rpmkeys --dbpath "$db" -K "$BUCKET/rpm/$f" >/dev/null 2>&1; then
        echo "  FAIL $f does not verify against the current signing key"; ok=0
      fi
    done
  fi

  if (( ok )); then pass "$what"; else fail "$what"; fi
}

expect_puts() {
  local want=$1 got; got=$(puts)
  if [[ "$got" == "$want" ]]; then pass "$2 ($got upload)"; else fail "$2: $got upload, attesi $want"; fi
}

# Package files a release of NAME VERSION produces.
pkgs() {
  printf '%s\n' "${1}_${2}_amd64.deb"
  (( have_rpm )) && printf '%s\n' "$1-$2-1.x86_64.rpm"
  return 0
}
npkgs=$(( 1 + have_rpm ))

(( have_rpm )) || echo "rpmbuild o createrepo_c assenti: scenari rpm saltati (girano in CI)."

# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------
scenario "1. Prima pubblicazione su bucket vuoto"
make_deb doku-v1.0.0 doku 1.0.0 a; make_rpm doku-v1.0.0 doku 1.0.0 a
publish && pass "run riuscita" || fail "run fallita: $(tail -3 "$WORK/publish.log")"
verify "bucket coerente, apt scarica il binario della release" $(pkgs doku 1.0.0)
expect_puts "$npkgs" "caricati tutti i pacchetti"

scenario "2. Run senza cambiamenti"
publish || fail "run fallita"
expect_puts 0 "nessun pacchetto ricaricato"
verify "bucket ancora coerente" $(pkgs doku 1.0.0)

scenario "3. Cancello la release (unica rimasta)"
delete_release doku-v1.0.0
publish && pass "run riuscita" || fail "run fallita: $(tail -3 "$WORK/publish.log")"
verify "pacchetti e indici rimossi da R2" -

scenario "4. Ricreo la release: binari diversi, stesso nome e stessa dimensione"
cp "$SRC/doku_1.0.0_amd64.deb" "$WORK/old.deb"
make_deb doku-v1.0.0 doku 1.0.0 b; make_rpm doku-v1.0.0 doku 1.0.0 b
if [[ $(stat -c %s "$WORK/old.deb") == $(stat -c %s "$SRC/doku_1.0.0_amd64.deb") ]] \
   && ! cmp -s "$WORK/old.deb" "$SRC/doku_1.0.0_amd64.deb"; then
  pass "precondizione: .deb con stessa dimensione e contenuto diverso"
else
  fail "precondizione: i due .deb dovrebbero avere stessa dimensione e contenuto diverso"
fi
publish && pass "run riuscita" || fail "run fallita: $(tail -3 "$WORK/publish.log")"
verify "apt scarica il binario nuovo" $(pkgs doku 1.0.0)

scenario "5. Cancello e ricreo prima che la run parta (le due run si fondono)"
# Stato su R2: binari 'b'. La run della cancellazione viene sostituita da
# quella della pubblicazione, quindi ne parte una sola con i binari 'c'.
cp "$SRC/doku_1.0.0_amd64.deb" "$WORK/old.deb"
delete_release doku-v1.0.0
make_deb doku-v1.0.0 doku 1.0.0 c; make_rpm doku-v1.0.0 doku 1.0.0 c
[[ $(stat -c %s "$WORK/old.deb") == $(stat -c %s "$SRC/doku_1.0.0_amd64.deb") ]] \
  && pass "precondizione: stessa dimensione della copia su R2" \
  || fail "precondizione: dimensione diversa"
publish && pass "run riuscita" || fail "run fallita: $(tail -3 "$WORK/publish.log")"
expect_puts "$npkgs" "i pacchetti cambiati sono ricaricati"
verify "apt scarica il binario nuovo" $(pkgs doku 1.0.0)

scenario "6. Nuova versione al posto della vecchia, in una sola run"
delete_release doku-v1.0.0
make_deb doku-v1.1.0 doku 1.1.0 d; make_rpm doku-v1.1.0 doku 1.1.0 d
publish && pass "run riuscita" || fail "run fallita: $(tail -3 "$WORK/publish.log")"
verify "solo la 1.1.0 su R2, la 1.0.0 è sparita" $(pkgs doku 1.1.0)

scenario "7. Più app: ne aggiorno una sola"
make_deb lumen-v0.9.0 lumen 0.9.0 e; make_rpm lumen-v0.9.0 lumen 0.9.0 e
publish || fail "run fallita"
verify "due app pubblicate" $(pkgs doku 1.1.0) $(pkgs lumen 0.9.0)
delete_release lumen-v0.9.0
make_deb lumen-v0.9.0 lumen 0.9.0 f; make_rpm lumen-v0.9.0 lumen 0.9.0 f
: > "$AWS_LOG"
publish || fail "run fallita"
expect_puts "$npkgs" "ricaricata solo l'app cambiata"
grep -q "^PUT .*doku" "$AWS_LOG" && fail "doku ricaricato senza motivo" || pass "doku non toccato"
verify "entrambe coerenti" $(pkgs doku 1.1.0) $(pkgs lumen 0.9.0)

scenario "8. Upload interrotto a metà, poi run successiva"
cp "$BUCKET/.upload-manifest.tsv" "$WORK/manifest-before"
delete_release doku-v1.1.0
make_deb doku-v1.1.0 doku 1.1.0 g; make_rpm doku-v1.1.0 doku 1.1.0 g
if FAKE_AWS_FAIL_ON=doku publish; then fail "la run doveva fallire"; else pass "la run fallisce (niente deploy di Pages)"; fi
cmp -s "$BUCKET/.upload-manifest.tsv" "$WORK/manifest-before" \
  && pass "manifest su R2 invariato: la run dopo riprova" || fail "manifest aggiornato da una run fallita"
publish && pass "run successiva riuscita" || fail "run successiva fallita"
verify "R2 recuperato, apt scarica il binario nuovo" $(pkgs doku 1.1.0) $(pkgs lumen 0.9.0)

scenario "9. Oggetto cancellato a mano dal bucket"
rm "$BUCKET/deb/pool/main/doku_1.1.0_amd64.deb"
publish || fail "run fallita"
verify "il pacchetto mancante viene ripristinato" $(pkgs doku 1.1.0) $(pkgs lumen 0.9.0)

scenario "10. force_upload"
publish true || fail "run fallita"
expect_puts $(( 2 * npkgs )) "ricaricati tutti i pacchetti"
verify "bucket coerente" $(pkgs doku 1.1.0) $(pkgs lumen 0.9.0)

scenario "11. Rotazione della chiave di firma"
if (( have_rpm )); then
  KEY="$(new_key two)"
  publish || fail "run fallita"
  expect_puts "$npkgs" "ricaricati solo gli rpm (i .deb non contengono la firma)"
  grep -q '^PUT .*\.deb$' "$AWS_LOG" && fail ".deb ricaricati senza motivo" || pass ".deb non toccati"
  verify "rpm firmati con la chiave nuova" $(pkgs doku 1.1.0) $(pkgs lumen 0.9.0)
else
  skip "serve rpmbuild + createrepo_c"
fi

scenario "12. Cancello tutte le release"
delete_release doku-v1.1.0; delete_release lumen-v0.9.0
publish && pass "run riuscita" || fail "run fallita: $(tail -3 "$WORK/publish.log")"
verify "bucket vuoto, nessun indice orfano" -

printf '\n%d ok, %d falliti, %d saltati\n' "$passed" "$failed" "$skipped"
(( failed == 0 ))
