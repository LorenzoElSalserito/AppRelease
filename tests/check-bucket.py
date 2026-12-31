#!/usr/bin/env python3
"""Check that a published bucket is internally consistent.

    check-bucket.py BUCKET_DIR [EXPECTED_FILE ...]

Fails (exit 1) unless:

- every package an APT or DNF index lists exists in the bucket with exactly
  the size and SHA-256 the index promises (the "Hash Sum mismatch" case);
- every index file listed in the APT Release file matches its recorded hash,
  is also served under that hash (by-hash), and every by-hash file holds what
  its name says;
- the Release file announces by-hash and carries no MD5 or SHA-1;
- every .deb sits in the pool where Debian and reprepro would put it;
- a repository with packages also has its keyring package and the binary
  certificate at its root;
- no package sits in the bucket without an index referencing it;
- the set of package file names equals EXPECTED_FILE... (when given; pass
  the single argument "-" to expect an empty repository, with no indexes);
- every path in .upload-manifest.tsv exists, and its fingerprint is the
  SHA-256 of the object actually stored.

Signatures are checked by the caller with gpg.
"""
import bz2
import gzip
import hashlib
import lzma
import os
import subprocess
import sys
import xml.etree.ElementTree as ET

bucket = sys.argv[1]
expected = sys.argv[2:]
errors = []


def sha256(path, algo="SHA256"):
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def files_under(sub, skip=()):
    root = os.path.join(bucket, sub)
    out = set()
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            rel = os.path.relpath(os.path.join(dirpath, fn), bucket)
            if not any(rel.startswith(s) for s in skip):
                out.add(rel)
    return out


def check_object(rel, size, digest, source, algo="SHA256"):
    path = os.path.join(bucket, rel)
    if not os.path.isfile(path):
        errors.append(f"{source} lists {rel}, missing from the bucket")
        return
    if size is not None and os.path.getsize(path) != size:
        errors.append(f"{rel}: size {os.path.getsize(path)} on the bucket, {size} in {source}")
    if sha256(path, algo) != digest:
        errors.append(f"{rel}: {algo} on the bucket differs from {source} (Hash Sum mismatch)")


KEYRING = "apprelease-archive-keyring"


def pool_path(fields):
    """Where Debian and reprepro keep a package of component main."""
    source = fields.get("Source", fields["Package"]).split(" ")[0]
    prefix = source[:4] if source.startswith("lib") and len(source) > 3 else source[0]
    version = fields["Version"].split(":", 1)[-1]
    return (f"pool/main/{prefix}/{source}/"
            f"{fields['Package']}_{version}_{fields['Architecture']}.deb")


# --- APT -------------------------------------------------------------------
referenced = set()
dists = os.path.join(bucket, "deb/dists/stable")
if os.path.isfile(os.path.join(dists, "Release")):
    with open(os.path.join(dists, "Release"), encoding="utf-8") as fh:
        release = fh.read()
    algo, seen = None, set()
    for line in release.splitlines():
        if not line.startswith(" "):
            algo = line[:-1] if line.endswith(":") else None
            seen.add(algo)
            continue
        digest, size, name = line.split()
        folder, _, _base = name.rpartition("/")
        check_object(f"deb/dists/stable/{name}", int(size), digest, "Release", algo)
        check_object(f"deb/dists/stable/{folder}/by-hash/{algo}/{digest}", int(size), digest,
                     "Release", algo)
    if seen - {None} != {"SHA256", "SHA512"}:
        errors.append(f"Release carries the hashes {sorted(seen - {None})}, expected SHA256 and SHA512")
    if "Acquire-By-Hash: yes" not in release.splitlines():
        errors.append("Release does not announce Acquire-By-Hash")
    for rel in sorted(files_under("deb/dists")):
        folder, digest = os.path.split(rel)
        if os.path.basename(os.path.dirname(folder)) == "by-hash":
            if sha256(os.path.join(bucket, rel), os.path.basename(folder)) != digest:
                errors.append(f"{rel} does not hold what its name says")
    if not os.path.isfile(os.path.join(bucket, f"deb/{KEYRING}.pgp")):
        errors.append(f"deb/{KEYRING}.pgp is missing")

    for rel in sorted(files_under("deb/dists")):
        if not rel.endswith("/Packages"):
            continue
        with open(os.path.join(bucket, rel), encoding="utf-8") as fh:
            for stanza in fh.read().split("\n\n"):
                fields = dict(
                    line.split(": ", 1) for line in stanza.splitlines()
                    if ": " in line and not line.startswith(" "))
                if "Filename" not in fields:
                    continue
                if fields["Filename"] != pool_path(fields):
                    errors.append(f"{fields['Filename']} should be {pool_path(fields)}")
                obj = f"deb/{fields['Filename']}"
                referenced.add(obj)
                check_object(obj, int(fields["Size"]), fields["SHA256"], rel)
elif files_under("deb/dists"):
    errors.append("deb/dists has files but no Release")

# --- DNF -------------------------------------------------------------------
repomd = os.path.join(bucket, "rpm/repodata/repomd.xml")
if os.path.isfile(repomd):
    ns = {"r": "http://linux.duke.edu/metadata/repo", "c": "http://linux.duke.edu/metadata/common"}
    root = ET.parse(repomd).getroot()
    for data in root.findall("r:data", ns):
        href = data.find("r:location", ns).get("href")
        digest = data.find("r:checksum", ns).text
        check_object(f"rpm/{href}", None, digest, "repomd.xml")
        if data.get("type") != "primary":
            continue
        with open(os.path.join(bucket, "rpm", href), "rb") as fh:
            raw = fh.read()
        if href.endswith(".gz"):
            raw = gzip.decompress(raw)
        elif href.endswith(".xz"):
            raw = lzma.decompress(raw)
        elif href.endswith(".bz2"):
            raw = bz2.decompress(raw)
        elif href.endswith(".zst"):
            # Recent createrepo_c defaults to zstd, which the stdlib lacks.
            raw = subprocess.run(["zstd", "-dc"], input=raw, capture_output=True, check=True).stdout
        for pkg in ET.fromstring(raw).findall("c:package", ns):
            obj = f"rpm/{pkg.find('c:location', ns).get('href')}"
            size = int(pkg.find("c:size", ns).get("package"))
            checksum = pkg.find("c:checksum", ns)
            referenced.add(obj)
            if checksum.get("type") != "sha256":
                errors.append(f"{obj}: unexpected checksum type {checksum.get('type')}")
                continue
            check_object(obj, size, checksum.text, "primary.xml")
elif files_under("rpm/repodata"):
    errors.append("rpm/repodata has files but no repomd.xml")

# --- Orphans and expected set ---------------------------------------------
stored = files_under("deb/pool") | files_under("rpm", skip=("rpm/repodata",)) | files_under("files")
for rel in sorted(stored - referenced):
    if not rel.startswith("files/"):
        errors.append(f"{rel} is in the bucket but no index references it")

if expected:
    want = set() if expected == ["-"] else set(expected)
    have = {os.path.basename(r) for r in stored}
    keyrings = {n for n in have if n.startswith(f"{KEYRING}_")}
    have -= keyrings
    if len(keyrings) != any(n.endswith(".deb") for n in want):
        errors.append(f"unexpected keyring packages on the bucket: {sorted(keyrings)}")
    if have != want:
        errors.append(f"package set on the bucket is {sorted(have)}, expected {sorted(want)}")
    if expected == ["-"] and (files_under("deb/dists") or files_under("rpm/repodata")):
        errors.append("repository should be empty but indexes are still on the bucket: "
                      f"{sorted(files_under('deb/dists') | files_under('rpm/repodata'))}")

# --- Upload manifest -------------------------------------------------------
manifest = os.path.join(bucket, ".upload-manifest.tsv")
if os.path.isfile(manifest):
    with open(manifest, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            rel, fpr = line.rstrip("\n").split("\t")
            path = os.path.join(bucket, rel)
            if not os.path.isfile(path):
                errors.append(f"manifest lists {rel}, missing from the bucket")
            elif sha256(path) != fpr:
                errors.append(f"manifest fingerprint of {rel} does not match the stored object")

if errors:
    print("\n".join(f"  FAIL {e}" for e in errors))
    sys.exit(1)
