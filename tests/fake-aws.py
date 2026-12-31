#!/usr/bin/env python3
"""Minimal stand-in for the AWS CLI, backed by a local directory.

Implements only what the publish step of publish-repo.yml uses:

    aws --version
    aws s3 cp   <src> <dst>  [--endpoint-url X] [--no-progress]
    aws s3 sync <src> <dst>  [--size-only] [--delete]
                             [--exclude PATTERN | --include PATTERN]...

s3://<bucket>/<key> maps to $FAKE_S3_ROOT/<key>. The semantics follow the real
CLI where the workflow depends on them:

- `cp` from a missing object fails;
- `sync` uploads a file when the remote copy is missing or has a different
  size, or, without --size-only, when the local copy is newer;
- `--delete` removes remote objects with no local counterpart, except those
  filtered out, which sync neither uploads nor deletes;
- --exclude and --include are applied in order and the last match wins;
- `sync` from s3 gives each local file the timestamp of the object;
- a local source directory that does not exist is an error.

Every PUT, DEL and GET is appended to $FAKE_AWS_LOG. An upload whose key
contains $FAKE_AWS_FAIL_ON fails, to simulate a run interrupted halfway.
"""
import fnmatch
import os
import shutil
import sys

ROOT = os.environ["FAKE_S3_ROOT"]
LOG = os.environ.get("FAKE_AWS_LOG", os.devnull)
FAIL_ON = os.environ.get("FAKE_AWS_FAIL_ON", "")


def log(op, key):
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(f"{op} {key}\n")


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def s3_key(url):
    # s3://bucket/some/key -> some/key
    rest = url[len("s3://"):]
    return rest.split("/", 1)[1] if "/" in rest else ""


def put(src, key):
    if FAIL_ON and FAIL_ON in key:
        die(f"upload failed: simulated error on {key}")
    dst = os.path.join(ROOT, key)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    # copyfile, not copy2: like S3, the object's timestamp is the upload time.
    shutil.copyfile(src, dst)
    log("PUT", key)


def parse(args):
    pos, opts, filters = [], set(), []
    it = iter(args)
    for a in it:
        if a == "--endpoint-url":
            next(it)
        elif a in ("--exclude", "--include"):
            filters.append((a == "--exclude", next(it)))
        elif a.startswith("--"):
            opts.add(a)
        else:
            pos.append(a)
    return pos, opts, filters


def cp(src, dst):
    if dst.startswith("s3://"):
        if not os.path.isfile(src):
            die(f"The user-provided path {src} does not exist.", 255)
        put(src, s3_key(dst))
    else:
        key = s3_key(src)
        obj = os.path.join(ROOT, key)
        if not os.path.isfile(obj):
            die("fatal error: An error occurred (404) when calling the HeadObject operation: Not Found")
        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        shutil.copyfile(obj, dst)
        log("GET", key)


def is_excluded(rel, filters):
    out = False
    for exclude, pattern in filters:
        if fnmatch.fnmatch(rel, pattern):
            out = exclude
    return out


def sync_down(src, dst, opts, filters):
    if opts - {"--no-progress"}:
        die(f"fake aws: unsupported options for s3 -> local sync: {sorted(opts)}", 2)
    prefix = s3_key(src).rstrip("/")
    remote_root = os.path.join(ROOT, prefix)
    for dirpath, _dirs, files in os.walk(remote_root):
        for fn in files:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, remote_root)
            if is_excluded(rel, filters):
                continue
            target = os.path.join(dst, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(full, target)
            log("GET", f"{prefix}/{rel}")


def sync(src, dst, opts, filters):
    if src.startswith("s3://") and not dst.startswith("s3://"):
        sync_down(src, dst, opts, filters)
        return
    if not dst.startswith("s3://"):
        die("fake aws: local -> local sync is not a thing", 2)
    if not os.path.isdir(src):
        die(f"The user-provided path {src} does not exist.", 255)
    prefix = s3_key(dst).rstrip("/")
    remote_root = os.path.join(ROOT, prefix)

    def excluded(rel):
        return is_excluded(rel, filters)

    local = set()
    for dirpath, _dirs, files in os.walk(src):
        for fn in files:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, src)
            if excluded(rel):
                continue
            local.add(rel)
            remote = os.path.join(remote_root, rel)
            if not os.path.isfile(remote):
                needed = True
            elif os.path.getsize(remote) != os.path.getsize(full):
                needed = True
            elif "--size-only" in opts:
                needed = False
            else:
                needed = os.path.getmtime(full) > os.path.getmtime(remote)
            if needed:
                put(full, f"{prefix}/{rel}" if prefix else rel)

    if "--delete" in opts and os.path.isdir(remote_root):
        for dirpath, _dirs, files in os.walk(remote_root):
            for fn in files:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, remote_root)
                if rel in local or excluded(rel):
                    continue
                os.remove(full)
                log("DEL", f"{prefix}/{rel}" if prefix else rel)


def main(argv):
    if argv[:1] == ["--version"]:
        print("aws-cli/fake")
        return
    if argv[:1] != ["s3"] or len(argv) < 2:
        die(f"fake aws: unsupported command: {' '.join(argv)}", 2)
    pos, opts, filters = parse(argv[2:])
    if argv[1] == "cp" and len(pos) == 2:
        cp(*pos)
    elif argv[1] == "sync" and len(pos) == 2:
        sync(pos[0], pos[1], opts, filters)
    else:
        die(f"fake aws: unsupported command: {' '.join(argv)}", 2)


if __name__ == "__main__":
    main(sys.argv[1:])
