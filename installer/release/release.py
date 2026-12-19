#!/usr/bin/env python3
"""Release steps of this repository, for the workflows and for checking them locally.

  release.py version                  Print the installer version.
  release.py notes <file>             Write the version's CHANGELOG.md section to a file.
  release.py check-bump               Fail when shipped files differ from the released version.
  release.py build <commit> <outdir>  Write factory-X.Y.Z.tar.gz and its .sha256.
  release.py zip <commit> <outdir>    Write factory-X.Y.Z.zip, to unzip at a project's root, and its .sha256.

Exits 0 on success, else non-zero with a message on stderr. A failing git command is a failure.
"""

import argparse
import gzip
import hashlib
import io
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True
import shipped_hashes
from shipped_hashes import LIST, PATHS, ROOT, SKILLS, git, nul_list

CHANGELOG = ROOT / "installer/install-factory/CHANGELOG.md"
LICENSES = ["LICENSE", "NOTICE"]
FILE_MODES = {"100644", "100755"}
ZIP_TOP = ".claude/skills"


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
    """Fails unless the commit has only regular files in paths, and the files a release needs.
    Returns {path: (mode, blob)}."""
    entries = {}
    for entry in nul_list(git("ls-tree", "-r", "-z", "--full-tree", commit, "--", *paths)):
        meta, name = entry.split("\t", 1)
        mode, _, blob = meta.split()
        if mode not in FILE_MODES:
            raise ReleaseError(f"{name} is not a regular file in {commit} (mode {mode})")
        entries[name] = mode, blob
    for name in LICENSES:
        if name not in entries:
            raise ReleaseError(f"{name} is not in {commit}")
    if not any(name.startswith(f"{PATHS[0]}/") for name in entries):
        raise ReleaseError(f"{PATHS[0]} is not in {commit}")
    return entries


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


def make_archive(installer, version, commit):
    """The checked tar.gz of the commit, and check_tree's entries for the files in it."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ReleaseError(f"not a full commit SHA: {commit}")
    if git("cat-file", "-t", commit).strip() != b"commit":
        raise ReleaseError(f"not a commit: {commit}")
    optional = [path for path in PATHS[1:] if git("ls-tree", "--full-tree", commit, "--", path)]
    paths = [PATHS[0], *optional, *LICENSES]
    entries = check_tree(commit, paths)
    top = f"factory-{version}"
    # git's own tar.gz format may run whatever gzip the machine's git config names.
    data = gzip.compress(git("archive", "--format=tar", f"--prefix={top}/", commit, "--", *paths), mtime=0)
    check_archive(installer, data, top, commit, version)
    return data, entries


def make_zip(data, entries):
    """The zip of the skills in make_archive's result, laid out to be unzipped at a project's root."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        contents = {m.name.split("/", 1)[1]: tar.extractfile(m).read() for m in tar.getmembers() if m.isreg()}
    members = {}
    for path, (mode, blob) in entries.items():
        # git archive can leave files out or convert them (attributes, autocrlf).
        content = contents.get(path)
        if content is None:
            raise ReleaseError(f"the archive has no file {path}")
        if path != f"{PATHS[0]}/COMMIT" and hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest() != blob:
            raise ReleaseError(f"the archive's {path} differs from the commit's")
        if path in LICENSES:
            continue
        parts = path.split("/", 3)
        if len(parts) < 3:
            raise ReleaseError(f"{path} is not a directory")
        if parts[2] in LICENSES:
            raise ReleaseError(f"{path} collides with the {parts[2]} the zip adds")
        members["/".join([ZIP_TOP, *parts[1:]])] = content, mode
        for name in LICENSES:
            members[f"{ZIP_TOP}/{parts[1]}/{name}"] = contents[name], entries[name][0]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, (content, mode) in sorted(members.items()):
            info = zipfile.ZipInfo(name)  # dated 1980-01-01
            info.create_system = 3  # Unix, so that unzip restores the mode
            info.external_attr = int(mode, 8) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return out.getvalue()


def write_asset(installer, asset, make):
    """Writes make()'s bytes to asset, and its .sha256. On any failure neither file is left, old or new."""
    checksum = asset.with_name(f"{asset.name}.sha256")
    try:
        data = make()
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_bytes(data)
        checksum.write_bytes(f"{installer.sha256(data)}  {asset.name}\n".encode())
    except BaseException:
        asset.unlink(missing_ok=True)
        checksum.unlink(missing_ok=True)
        raise


def build(installer, version, commit, outdir):
    write_asset(installer, outdir / f"factory-{version}.tar.gz", lambda: make_archive(installer, version, commit)[0])


def build_zip(installer, version, commit, outdir):
    write_asset(installer, outdir / f"factory-{version}.zip",
                lambda: make_zip(*make_archive(installer, version, commit)))


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version")
    commands.add_parser("notes").add_argument("file", type=Path)
    commands.add_parser("check-bump")
    for name in ("build", "zip"):
        build_parser = commands.add_parser(name)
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
        elif args.command == "build":
            build(installer, version, args.commit, args.outdir)
        else:
            build_zip(installer, version, args.commit, args.outdir)
    except (OSError, ValueError, ReleaseError, tarfile.TarError, subprocess.CalledProcessError) as e:
        detail = e.stderr.decode(errors="replace").strip() if isinstance(e, subprocess.CalledProcessError) else ""
        print(f"release: {e} {detail}".rstrip(), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
