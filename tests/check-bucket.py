#!/usr/bin/env python3
"""Check that a published bucket is internally consistent.

    check-bucket.py BUCKET_DIR [EXPECTED_FILE ...]

Fails (exit 1) unless:

- every package an APT or DNF index lists exists in the bucket with exactly
  the size and SHA-256 the index promises (the "Hash Sum mismatch" case);
- every index file listed in the APT Release file matches its recorded hash;
- no package sits in the bucket without an index referencing it;
- the set of package file names equals EXPECTED_FILE... (when given; pass
  the single argument "-" to expect an empty repository, with no indexes);
- every path in .upload-manifest.tsv exists, and for .deb files its
  fingerprint is the SHA-256 of the object actually stored.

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


def sha256(path):
    h = hashlib.sha256()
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


def check_object(rel, size, digest, source):
    path = os.path.join(bucket, rel)
    if not os.path.isfile(path):
        errors.append(f"{source} lists {rel}, missing from the bucket")
        return
    if size is not None and os.path.getsize(path) != size:
        errors.append(f"{rel}: size {os.path.getsize(path)} on the bucket, {size} in {source}")
    if sha256(path) != digest:
        errors.append(f"{rel}: SHA-256 on the bucket differs from {source} (Hash Sum mismatch)")


# --- APT -------------------------------------------------------------------
referenced = set()
dists = os.path.join(bucket, "deb/dists/stable")
if os.path.isfile(os.path.join(dists, "Release")):
    with open(os.path.join(dists, "Release"), encoding="utf-8") as fh:
        release = fh.read()
    in_sha = False
    for line in release.splitlines():
        if line.startswith("SHA256:"):
            in_sha = True
            continue
        if in_sha and line.startswith(" "):
            digest, size, name = line.split()
            check_object(f"deb/dists/stable/{name}", int(size), digest, "Release")
        else:
            in_sha = False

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
            elif rel.endswith(".deb") and sha256(path) != fpr:
                errors.append(f"manifest fingerprint of {rel} does not match the stored object")

if errors:
    print("\n".join(f"  FAIL {e}" for e in errors))
    sys.exit(1)
