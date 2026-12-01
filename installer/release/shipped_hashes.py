#!/usr/bin/env python3
"""Regenerate installer/install-factory/shipped-hashes.json, the list of every hash ever shipped.

  shipped_hashes.py            Add what is missing from the list.
  shipped_hashes.py --check    Write nothing; exit 1 if a run would change the list.

The list is the union of its current entries, every version in HEAD's history and the tracked
files of the working tree (so `git add` new files first). Entries are never removed, so squash
merges and shallow clones lose nothing. Errors exit 2 and leave the list unchanged.
"""

import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ["install-factory", "update-factory"]
PATHS = [f"installer/{skill}" for skill in SKILLS]
TEMPLATE = "installer/install-factory/template/"
LIST = ROOT / "installer/install-factory/shipped-hashes.json"
# Data files at a skill's root: they change with every release or are the list itself.
DATA_FILES = {"VERSION", "COMMIT", "CHANGELOG.md", "shipped-hashes.json"}


def load_installer():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(
        "install_factory", ROOT / "installer/install-factory/scripts/install_factory.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(*args, stdin=None):
    return subprocess.run(["git", *args], cwd=ROOT, input=stdin, capture_output=True, check=True).stdout


def nul_list(data):
    return [entry.decode("utf-8") for entry in data.split(b"\0") if entry]


def is_data_file(path):
    _, _, rel = path.split("/", 2)
    return rel in DATA_FILES


def history_versions():
    """Yields (path, content) for every version of the shipped paths in HEAD's history."""
    versions = set()
    for commit in git("rev-list", "--full-history", "HEAD", "--", *PATHS).decode().split():
        for entry in nul_list(git("ls-tree", "-r", "-z", commit, "--", *PATHS)):
            meta, path = entry.split("\t", 1)
            if not is_data_file(path):
                versions.add((path, meta.split()[2]))
    versions = sorted(versions)
    out = git("cat-file", "--batch", stdin="".join(f"{blob}\n" for _, blob in versions).encode())
    pos = 0
    for path, blob in versions:
        end = out.index(b"\n", pos)
        header = out[pos:end].decode().split()
        if header[:2] != [blob, "blob"]:
            raise ValueError(f"cannot read {path} from git: {' '.join(header)}")
        start, size = end + 1, int(header[2])
        yield path, out[start:start + size]
        pos = start + size + 1


def worktree_versions():
    """Yields (path, content) for the tracked files in the working tree."""
    for path in nul_list(git("ls-files", "-z", "--", *PATHS)):
        if not is_data_file(path) and (ROOT / path).exists():
            yield path, (ROOT / path).read_bytes()


def add_version(installer, known, path, data):
    def add(section, key, content):
        hashes = known[section].setdefault(key, [])
        digest = installer.sha256(content)
        if digest not in hashes:
            hashes.append(digest)

    add("skill_files", path.split("/", 1)[1], data)
    if path.startswith(TEMPLATE):
        installed = installer.installed_path(path[len(TEMPLATE):])
        if installed is None:
            raise ValueError(f"{path} has no installed path")
        if installed == installer.AGENTS_SECTION:
            data = installer.factory_section(data)
            if data is None:
                raise ValueError(f"{path} has no {installer.AGENTS_HEADING!r} section")
        add("repo_files", installed, data)


def generate(installer, current):
    known = {"format": installer.RECORD_FORMAT, "repo_files": {}, "skill_files": {}}
    if current is not None:
        known = installer.parse_shipped_hashes(current)
    for versions in (history_versions(), worktree_versions()):
        for path, data in versions:
            add_version(installer, known, path, data)
    return {"format": installer.RECORD_FORMAT,
            **{section: {path: sorted(set(hashes)) for path, hashes in sorted(known[section].items())}
               for section in ("repo_files", "skill_files")}}


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    installer = load_installer()
    try:
        current = LIST.read_bytes() if LIST.exists() else None
        known = generate(installer, current)
        changed = installer.json_text(known).encode() != current
        if changed and not args.check:
            installer.write_json(LIST, known)
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        detail = e.stderr.decode(errors="replace").strip() if isinstance(e, subprocess.CalledProcessError) else ""
        print(f"shipped_hashes: {e} {detail}".rstrip(), file=sys.stderr)
        return 2
    if changed and args.check:
        print("shipped_hashes: shipped-hashes.json is out of date; run installer/release/shipped_hashes.py",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
