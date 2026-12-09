"""Restore and save the SQLite archive in a dedicated Git worktree."""

import argparse
import gzip
import os
from pathlib import Path
import shutil
import subprocess


BRANCH = "watch-state"
REF = f"refs/heads/{BRANCH}"
ARCHIVE = "literature.sqlite3.gz"


def git(directory, *args, check=True, **kwargs):
    return subprocess.run(["git", "-C", str(directory), *args], check=check, **kwargs)


def restore(repo, state, data):
    probe = git(repo, "ls-remote", "--exit-code", "origin", REF,
                check=False, stdout=subprocess.DEVNULL)
    if probe.returncode == 0:
        git(repo, "fetch", "--no-tags", "origin", f"{REF}:{REF}")
        git(repo, "worktree", "add", str(state), BRANCH)
    elif probe.returncode == 2:
        git(repo, "worktree", "add", "--detach", str(state), "HEAD")
        git(state, "switch", "--orphan", BRANCH)
    else:
        probe.check_returncode()

    (data / "reports").mkdir(parents=True, exist_ok=True)
    if (state / ARCHIVE).is_file():
        with gzip.open(state / ARCHIVE, "rb") as compressed, (data / "literature.sqlite3").open("wb") as db:
            shutil.copyfileobj(compressed, db)
    if (state / "reports").is_dir():
        shutil.copytree(state / "reports", data / "reports", dirs_exist_ok=True)


def save(state, data):
    with (data / "literature.sqlite3").open("rb") as db, (state / ARCHIVE).open("wb") as archive:
        with gzip.GzipFile(filename="", fileobj=archive, mode="wb", mtime=0) as compressed:
            shutil.copyfileobj(db, compressed)
    shutil.copytree(data / "reports", state / "reports", dirs_exist_ok=True)
    git(state, "add", "-A")
    diff = git(state, "diff", "--cached", "--quiet", check=False)
    if diff.returncode == 1:
        git(state, "-c", "user.name=github-actions[bot]",
            "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-m", "Update literature watch archive")
    else:
        diff.check_returncode()
    git(state, "push", "origin", f"HEAD:{REF}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("open", "save"))
    args = parser.parse_args()
    repo = Path.cwd()
    state = Path(os.environ["STATE_DIR"]).resolve()
    data = repo / "data"
    if args.operation == "open":
        restore(repo, state, data)
    else:
        save(state, data)


if __name__ == "__main__":
    main()

