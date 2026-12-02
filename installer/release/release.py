#!/usr/bin/env python3
"""Release steps of this repository, for the workflows and for checking them locally.

  release.py version                  Print the installer version.
  release.py notes <file>             Write the version's CHANGELOG.md section to a file.
  release.py check-bump               Fail when shipped files differ from the released version.
  release.py build <commit> <outdir>  Write factory-X.Y.Z.tar.gz and its .sha256.

Exits 0 on success, else non-zero with a message on stderr. A failing git command is a failure.
"""

import argparse
import gzip
import io
import re
import subprocess
import sys
import tarfile
from pathlib import Path

sys.dont_write_bytecode = True
import shipped_hashes
from shipped_hashes import LIST, PATHS, ROOT, SKILLS, git, nul_list

CHANGELOG = ROOT / "installer/install-factory/CHANGELOG.md"
LICENSES = ["LICENSE", "NOTICE"]
FILE_MODES = {"100644", "100755"}


class ReleaseError(Exception):
    pass


def changelog_section(data, version):
    """The body of the version's section of a changelog: verbatim, without blank lines around it."""
    lines = data.split(b"\n")
    starts = [i for i, line in enumerate(lines) if line == b"## " + version.encode()]
    if len(starts) != 1:
        raise ReleaseError(f"CHANGELOG.md has {len(starts)} sections headed exactly '## {version}', expected 1")
    body = lines[starts[0] + 1:]
    body = body[:next((i for i, line in enumerate(body) if line.startswith(b"## ")), len(body))]
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    if not body:
        raise ReleaseError(f"the {version} section of CHANGELOG.md is empty")
    return b"\n".join(body) + b"\n"


def tag_exists(ref):
    # for-each-ref exits 0 for a missing ref, but only warns about a broken one.
    cmd = ["git", "for-each-ref", "--format=%(refname)", ref]
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, check=True)
    if res.stderr:
        raise ReleaseError(f"cannot look up {ref}: {res.stderr.decode(errors='replace').strip()}")
    return ref in res.stdout.decode().split("\n")


def without_tests(known):
    """A hash list without its skill_files entries for the skills' own tests, which aren't shipped files."""
    tests = tuple(f"{skill}/tests/" for skill in SKILLS)
    return {**known, "skill_files": {k: v for k, v in known["skill_files"].items() if not k.startswith(tests)}}


def changed_shipped_files(installer, ref):
    """Shipped files that differ between the tag and the tracked files of the working tree."""
    commit = git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    tokens = iter(nul_list(git("diff", "--raw", "-z", "--no-renames", "--no-ext-diff", "--ignore-submodules=none",
                               commit, "--", *PATHS)))
    changed = set()
    for meta, path in zip(tokens, tokens):
        old_mode, new_mode, _, _, status = meta.lstrip(":").split()
        if path.startswith(tuple(f"{p}/tests/" for p in PATHS)):
            continue
        if ROOT / path == LIST and status == "M" and old_mode == new_mode:
            old = installer.parse_shipped_hashes(git("cat-file", "blob", f"{commit}:{path}"))
            if without_tests(old) == without_tests(installer.parse_shipped_hashes(LIST.read_bytes())):
                continue
        changed.add(path)
    return sorted(changed)


def check_bump(installer, version):
    stale = shipped_hashes.main(["--check"]) != 0
    ref = f"refs/tags/v{version}"
    changed = changed_shipped_files(installer, ref) if tag_exists(ref) else []
    if changed:
        raise ReleaseError("\n  ".join([
            f"v{version} is released and these shipped files differ from it; "
            f"bump installer/install-factory/VERSION and add a CHANGELOG.md section:", *changed]))
    if stale:
        raise ReleaseError("shipped_hashes.py --check failed")


def check_tree(commit, paths):
    """Fails unless the commit has only regular files in paths, and the files a release needs."""
    names = set()
    for entry in nul_list(git("ls-tree", "-r", "-z", "--full-tree", commit, "--", *paths)):
        meta, name = entry.split("\t", 1)
        mode = meta.split()[0]
        if mode not in FILE_MODES:
            raise ReleaseError(f"{name} is not a regular file in {commit} (mode {mode})")
        names.add(name)
    for name in LICENSES:
        if name not in names:
            raise ReleaseError(f"{name} is not in {commit}")
    if not any(name.startswith(f"{PATHS[0]}/") for name in names):
        raise ReleaseError(f"{PATHS[0]} is not in {commit}")


def check_archive(installer, data, top, commit, version):
    """Reads the archive, without extracting it, and fails unless it is what a release must be."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = {}
        for member in tar.getmembers():
            parts = member.name.split("/")
            if parts[0] != top or ".." in parts:
                raise ReleaseError(f"archive member {member.name} is not under {top}/")
            if not (member.isreg() or member.isdir()):
                raise ReleaseError(f"archive member {member.name} is not a regular file or directory")
            members[member.name] = member

        def content(path):
            member = members.get(f"{top}/{path}")
            if member is None or not member.isreg():
                raise ReleaseError(f"the archive has no file {path}")
            return tar.extractfile(member).read()

        for name in LICENSES:
            content(name)
        for name, pattern, want in (("COMMIT", installer.COMMIT, commit), ("VERSION", installer.VERSION, version)):
            match = pattern.fullmatch(content(f"{PATHS[0]}/{name}"))
            if not match or match.group(1).decode() != want:
                raise ReleaseError(f"the archive's {name} is not {want}")


def build(installer, version, commit, outdir):
    top = f"factory-{version}"
    archive = outdir / f"{top}.tar.gz"
    checksum = outdir / f"{archive.name}.sha256"
    try:
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ReleaseError(f"not a full commit SHA: {commit}")
        if git("cat-file", "-t", commit).strip() != b"commit":
            raise ReleaseError(f"not a commit: {commit}")
        optional = [path for path in PATHS[1:] if git("ls-tree", "--full-tree", commit, "--", path)]
        paths = [PATHS[0], *optional, *LICENSES]
        check_tree(commit, paths)
        # git's own tar.gz format may run whatever gzip the machine's git config names.
        data = gzip.compress(git("archive", "--format=tar", f"--prefix={top}/", commit, "--", *paths), mtime=0)
        check_archive(installer, data, top, commit, version)
        outdir.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(data)
        checksum.write_bytes(f"{installer.sha256(data)}  {archive.name}\n".encode())
    except BaseException:
        archive.unlink(missing_ok=True)
        checksum.unlink(missing_ok=True)
        raise


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version")
    commands.add_parser("notes").add_argument("file", type=Path)
    commands.add_parser("check-bump")
    build_parser = commands.add_parser("build")
    build_parser.add_argument("commit")
    build_parser.add_argument("outdir", type=Path)
    args = parser.parse_args(argv)
    installer = shipped_hashes.load_installer()
    version = installer.installer_version()
    try:
        if args.command == "version":
            print(version)
        elif args.command == "notes":
            args.file.write_bytes(changelog_section(CHANGELOG.read_bytes(), version))
        elif args.command == "check-bump":
            check_bump(installer, version)
        else:
            build(installer, version, args.commit, args.outdir)
    except (OSError, ValueError, ReleaseError, tarfile.TarError, subprocess.CalledProcessError) as e:
        detail = e.stderr.decode(errors="replace").strip() if isinstance(e, subprocess.CalledProcessError) else ""
        print(f"release: {e} {detail}".rstrip(), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
