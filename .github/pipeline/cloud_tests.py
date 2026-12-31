"""Run a repo's tests on another machine, such as a cloud session, and leave the result where merge.py can check it.

    python cloud_tests.py --pr 12 -- python -B tests/all.py        (inside a clone of the repo)

It tests what a merge would give: main with the pull request's head commit merged in, in a fresh clone. The exit code
and the full output come from the process itself, nobody types them. Both go as one commit without a parent to the
branch test-runs/pr-<n> of the same repo, a red run as well, and a new run replaces the old one. merge.py reads that branch
when GitHub starts no tests, see local_tests() there. Exit code: the one of the tests.
"""
import argparse
import json
import os
import platform
import tempfile
import time
from pathlib import Path

from common import Failed, main, run
from merge import KEEP_ENV, merged_clone, result_branch, run_tests

IDENTITY = ["-c", "user.name=cloud-tests", "-c", "user.email=cloud-tests@localhost"]


def cloud_tests(repo: Path, number: int, command: list, seconds: int = 1800) -> int:
    run(["git", "fetch", "--quiet", "origin", "refs/heads/main"], cwd=repo)
    base = run(["git", "rev-parse", "FETCH_HEAD"], cwd=repo).strip()
    run(["git", "fetch", "--quiet", "origin", f"refs/pull/{number}/head"], cwd=repo)
    head = run(["git", "rev-parse", "FETCH_HEAD"], cwd=repo).strip()
    url = run(["git", "remote", "get-url", "origin"], cwd=repo).strip()
    with tempfile.TemporaryDirectory(prefix="cloud-tests-", ignore_cleanup_errors=True) as tmp:
        work, log = Path(tmp) / "repo", Path(tmp) / "log.txt"
        run(["git", "clone", "--quiet", url, str(work)])
        tree = merged_clone(work, number, base, head)
        print(f"testing {head[:7]} with main {base[:7]}: {' '.join(command)}", flush=True)
        start = time.time()
        try:
            code = run_tests(command, work, {k: v for k, v in os.environ.items() if k.upper() in KEEP_ENV}, log, seconds)
        except (Failed, OSError) as e:      # hung or not started: that is a red run too, it must not leave an older green one
            code = 124
            with open(log, "a", encoding="utf-8") as out:
                out.write(f"\n{e}\n")
        result = Path(tmp) / "result.json"
        result.write_text(json.dumps({"head": head, "base": base, "tree": tree, "command": command, "exit": code,
                                      "seconds": round(time.time() - start), "system": platform.platform()}, indent=1), "utf-8")
        entries = "".join(f"100644 blob {run(['git', 'hash-object', '-w', '--no-filters', str(p)], cwd=repo).strip()}\t{p.name}\0"
                          for p in (log, result))
        files = run(["git", "mktree", "-z"], cwd=repo, stdin=entries).strip()
        text = log.read_text("utf-8", errors="replace")
    commit = run(["git", *IDENTITY, "commit-tree", files, "-m", f"Test run for {head}: exit code {code}"], cwd=repo).strip()
    run(["git", "push", "--quiet", "--force", "origin", f"{commit}:refs/heads/{result_branch(number)}"], cwd=repo)
    print(text.strip()[-3000:])
    print(f"exit code {code}, result pushed to {result_branch(number)}")
    return code


def cli() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--cwd", default=".", help="a clone of the repo")
    ap.add_argument("command", nargs="+", help="after --, exactly as in the pipeline config under cloud_tests")
    a = ap.parse_args()
    return cloud_tests(Path(a.cwd), a.pr, a.command)


if __name__ == "__main__":
    main(cli)
