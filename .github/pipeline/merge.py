"""Merge a pull request once the gate is green, wait for its tag, and bring this machine up to date.

    python merge.py --repo owner/name --pr 12

This is the only way a merge happens. It merges the exact commit the gate judged, as one squash commit whose
subject is the PR title. On a repo without branch protection it is also what holds the line: it refuses a PR
whose four statuses are not all green.

A repo without a gate (no .github/pipeline on its main and not in the pipeline config, e.g. a project with only
a test workflow) is merged here too, so there stays one way to merge: it waits until every check and status on
the PR's head commit is green, merges exactly that commit, and then only fetches the live copy on this machine.
The owner keeps edits in such live copies, so they are never pulled or reset.

When GitHub starts no tests because the account's minutes are used up or a payment failed, a repo named under
"local_tests" in the pipeline config is tested here instead, see local_tests(). A test that ran and is red always
stops the merge, and once GitHub starts tests again the local run is no longer accepted. If the repo is also named under
"cloud_tests", a run that cloud_tests.py left on GitHub counts for exactly the same content, and only the rest runs here.
"""
import argparse
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import rules
from common import CONTEXTS, NO_WINDOW, Failed, api, config, main, paged, repo_entry, run
from sync import sync

WAIT_GATE, WAIT_CHECKS = 180, 900     # seconds: the gate answers in seconds, a project's own tests may take ten minutes
TESTS = "tests.yml"                 # the workflow a repo without a gate runs its tests in
START_AFTER = 60                    # seconds GitHub gets to start the tests itself
OK = {"success", "neutral", "skipped"}      # a check run that ended like this does not stand in the way
KEEP_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
            "HOMEDRIVE", "HOMEPATH", "USERNAME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMW6432", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "LANG"}
# GitHub's own note on a job it did not start for lack of paid minutes. Any other failure is a real one.
NOT_STARTED = "The job was not started because recent account payments have failed or your spending limit needs to be increased."


def statuses(repo: str, sha: str) -> dict:
    combined = api(f"repos/{repo}/commits/{sha}/status") or {"statuses": []}
    return {s["context"]: (s["state"], s["description"] or "") for s in combined["statuses"] if s["context"] in CONTEXTS}


def wait_green(repo: str, sha: str, seconds: int) -> None:
    """Wait until all four statuses are green. A red one may be stale (the gate needs some seconds to judge
    fresh evidence or a new title), so red gets a short grace period before it counts."""
    start = time.time()
    end, grace = start + seconds, start + min(seconds, 60)
    while True:
        got = statuses(repo, sha)
        bad = {c: got.get(c, ("missing", "the gate has not reported yet")) for c in CONTEXTS
               if got.get(c, ("missing",))[0] != "success"}
        if not bad:
            return
        waiting = all(state in ("missing", "pending") for state, _ in bad.values())
        if time.time() > (end if waiting else grace):
            raise Failed("The gate is not green for this commit:\n" +
                         "\n".join(f"  {c}: {state}: {text}" for c, (state, text) in bad.items()))
        time.sleep(5)


def delete_head(repo: str, pr: dict) -> None:
    """Delete the merged PR's branch on GitHub, but only in the repo the PR was merged into: a PR from a fork
    names a branch of the fork, and a branch of the same name here is someone else's work."""
    head = (pr["head"].get("repo") or {}).get("full_name", "")
    if head.lower() != repo.lower():
        print(f"left the branch {pr['head']['ref']}: it lives in {head or 'a deleted fork'}, not in {repo}")
        return
    try:
        api(f"repos/{repo}/git/refs/heads/{pr['head']['ref']}", "DELETE")
    except Failed:
        pass        # GitHub already removed the branch


def has_gate(repo: str) -> bool:
    """A pipeline repo from the config, or any repo with .github/pipeline on its main, has a gate."""
    try:
        repo_entry(repo)
        return True
    except Failed:
        pass
    return api(f"repos/{repo}/contents/.github/pipeline") is not None


def paged_runs(repo: str, sha: str, every: str = "latest") -> list:
    """every="all" also returns the runs an older attempt left, which GitHub hides by default."""
    out, page = [], 1
    while True:
        batch = (api(f"repos/{repo}/commits/{sha}/check-runs?filter={every}&per_page=100&page={page}") or {}).get("check_runs", [])
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def checks(repo: str, sha: str) -> dict:
    """Every check run and every status on this commit: {name: (state, text)}. state is success, pending or the
    red result GitHub gave. Two checks of the same name both count: one does not hide the other. A job skipped in a
    run started by hand is not green: it may be the test job, left out because it only runs for pull requests."""
    got = {}

    def add(name: str, value: tuple) -> None:
        key, n = name, 2
        while key in got:
            key, n = f"{name} ({n})", n + 1
        got[key] = value

    runs, by_hand = paged_runs(repo, sha), set()
    if any(c["conclusion"] == "skipped" for c in runs):
        found = api(f"repos/{repo}/actions/runs?head_sha={sha}&event=workflow_dispatch&per_page=100")
        if found is None:
            raise Failed("GitHub does not say which run a skipped check belongs to, nothing was merged.")
        by_hand = {r["check_suite_id"] for r in found.get("workflow_runs", [])}
    for c in runs:
        if c["status"] != "completed":
            add(c["name"], ("pending", c["status"]))
        elif c["conclusion"] == "skipped" and (c.get("check_suite") or {}).get("id") in by_hand:
            add(c["name"], ("skipped", "in a run started by hand, so it tested nothing"))
        else:
            add(c["name"], ("success" if c["conclusion"] in OK else c["conclusion"] or "failure", ""))
    combined = api(f"repos/{repo}/commits/{sha}/status") or {"statuses": []}
    for st in combined["statuses"]:
        add(st["context"], (st["state"], st["description"] or ""))
    return got


def not_started(repo: str, sha: str) -> bool:
    """True when nothing on this commit is red or pending except jobs GitHub did not start for billing reasons,
    and there is at least one of those. Older attempts count: a red test that was started again stays red."""
    runs = paged_runs(repo, sha, "all")
    red = [c for c in runs if c["status"] != "completed" or c["conclusion"] not in OK]
    combined = api(f"repos/{repo}/commits/{sha}/status") or {"statuses": []}
    if not red or any(st["state"] != "success" for st in combined["statuses"]):
        return False
    for c in red:
        if c["status"] != "completed" or c["conclusion"] != "failure" or (c.get("app") or {}).get("slug") != "github-actions":
            return False
        notes = api(f"repos/{repo}/check-runs/{c['id']}/annotations") or []
        if len(notes) != 1 or not (notes[0].get("message") or "").startswith(NOT_STARTED):
            return False
    return True


def local_command(repo: str) -> list | None:
    """The test command for this repo from the pipeline config: {"local_tests": {"owner/name": ["python", ...]}}."""
    try:
        found = {k.lower(): v for k, v in config().get("local_tests", {}).items()}.get(repo.lower())
    except Failed:
        return None
    return found or None


def cloud_entry(repo: str) -> dict | None:
    """What this repo takes from a cloud run: {"cloud_tests": {"owner/name": {"command": [...], "rest": [[...], ...]}}}.
    command is the one the cloud has to have run, rest the commands that still run here because they need this machine."""
    return {k.lower(): v for k, v in config().get("cloud_tests", {}).items()}.get(repo.lower())


def result_branch(number: int) -> str:
    return f"test-runs/pr-{number}"


def merged_clone(work: Path, number: int, base: str, head: str) -> str:
    """Put a fresh clone on main with exactly this head commit merged in. Returns the id of the content (the tree)."""
    run(["git", "fetch", "--quiet", "origin", f"refs/pull/{number}/head"], cwd=work)
    run(["git", "checkout", "--quiet", "--detach", base], cwd=work)
    run(["git", "-c", "user.name=merge", "-c", "user.email=merge@localhost", "merge", "--quiet", "--no-edit", head], cwd=work)
    return run(["git", "rev-parse", "HEAD^{tree}"], cwd=work).strip()


def cloud_green(repo: str, number: int, head: str, tree: str, command: list) -> bool:
    """Whether cloud_tests.py left a green run of this command for this head commit and exactly the content that is about to
    be merged. The content is compared with the one built here, so a run on an older main does not count. A red run for it
    refuses the merge. Anyone who can push to the repo could forge a run, but they can also change the code."""
    ref = result_branch(number)
    text = api(f"repos/{repo}/contents/result.json?ref={ref}", raw=True)
    if not text:
        print("no cloud run for this pull request, so all tests run here", flush=True)
        return False
    try:
        got = json.loads(text)
        same = (got["head"], got["tree"], got["command"]) == (head, tree, command)
        code = got["exit"]
    except (ValueError, KeyError, TypeError):
        same = False
    if not same:
        print("the cloud run is for another state or command, so all tests run here", flush=True)
        return False
    log = (api(f"repos/{repo}/contents/log.txt?ref={ref}", raw=True) or "").strip()
    if code != 0:
        raise Failed(f"The cloud tests are red on {head[:7]} (exit code {code}), nothing was merged:\n{log[-3000:]}")
    print(f"cloud tests green on {head[:7]}, {got.get('system')}, {got.get('seconds')} s. The end of their log:\n{log[-1500:]}", flush=True)
    return True


def main_sha(repo: str) -> str:
    return api(f"repos/{repo}/git/ref/heads/main")["object"]["sha"]


def run_tests(command: list, work: Path, env: dict, log: Path, seconds: int) -> int:
    """Exit code of the command. The output goes to a file: a pipe would stay open as long as any grandchild lives."""
    with open(log, "wb") as out:
        p = subprocess.Popen(command, cwd=work, env=env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             creationflags=NO_WINDOW)
        try:
            return p.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                run(["taskkill", "/F", "/T", "/PID", str(p.pid)], check=False)
            p.kill()
            p.wait()
            raise Failed(f"The local tests did not finish within {seconds // 60} minutes, nothing was merged.")


def local_tests(repo: str, number: int, sha: str, command: list) -> None:
    """Run the repo's tests on this machine, in a fresh clone, on main with exactly this commit merged in (what
    GitHub tests too), or only the rest when a cloud run covers the others. Anything but exit code 0 refuses. Afterwards
    everything the result rests on is looked up again: the PR's commit and base, main, and that GitHub still has not
    started a test."""
    def target() -> tuple:
        pr = api(f"repos/{repo}/pulls/{number}")
        source = ((pr["head"].get("repo") or {}).get("full_name") or "").lower()
        if pr["base"]["ref"] != "main" or source != repo.lower():
            raise Failed("The local tests stand in only for a pull request from this repo into main, nothing was merged.")
        return pr["head"]["sha"], main_sha(repo)

    head, base = before = target()
    if head != sha:
        raise Failed("The pull request moved on, nothing was merged. Run merge.py again for the new commit.")
    with tempfile.TemporaryDirectory(prefix="merge-tests-", ignore_cleanup_errors=True) as tmp:
        work, log = Path(tmp) / "repo", Path(tmp) / "log.txt"
        run(["gh", "repo", "clone", repo, str(work), "--", "--quiet"])
        tree = merged_clone(work, number, base, sha)
        print(f"GitHub did not start the tests (billing). Testing {sha[:7]} with main {base[:7]}.", flush=True)
        cloud = cloud_entry(repo)
        commands = cloud["rest"] if cloud and cloud_green(repo, number, sha, tree, cloud["command"]) else [command]
        # only what a program needs to run: no setting of the calling session may point the tests at other files
        env = {k: v for k, v in os.environ.items() if k.upper() in KEEP_ENV}
        for command in commands:
            print(f"running here: {' '.join(command)}", flush=True)
            try:
                code = run_tests(command, work, env, log, 1800)
            except OSError as e:
                raise Failed(f"The local tests did not start, nothing was merged: {e}")
            if code:
                text = log.read_text("utf-8", errors="replace") if log.exists() else ""
                raise Failed(f"The local tests are red on {sha[:7]}, nothing was merged:\n{text.strip()[-3000:]}")
    if target() != before or not not_started(repo, sha):
        raise Failed("The pull request, main or its checks moved on while the local tests ran, nothing was merged. Run merge.py again.")
    print("local tests green")


def refuse_conflict(pr: dict) -> None:
    """A pull request that conflicts with its base cannot be merged, and GitHub starts no pull request checks for it, so
    waiting is no use. mergeable is None while GitHub still works it out; only a plain False counts."""
    if pr.get("mergeable") is False:
        raise Failed(f"The pull request conflicts with {pr['base']['ref']}, nothing was merged. Merge the base "
                     "into the branch, solve the conflict and push.")


def start_tests(repo: str, pr: dict) -> bool:
    """Start the repo's test workflow on the PR's branch. A repo may run its tests only when a draft becomes ready, so a
    later commit has no check. False when the repo has no such workflow, it cannot be started by hand, or the branch
    lives in a fork. This only asks for the tests: their result on the head commit still decides."""
    if ((pr["head"].get("repo") or {}).get("full_name") or "").lower() != repo.lower():
        return False
    workflow = f"repos/{repo}/actions/workflows/{TESTS}"
    try:
        if api(workflow) is None:
            return False
        api(f"{workflow}/dispatches", "POST", {"ref": pr["head"]["ref"]})
    except Failed as e:
        print(f"could not start {TESTS}: {e}", flush=True)
        return False
    print(f"no check on this commit yet, started {TESTS} on {pr['head']['ref']}", flush=True)
    return True


def wait_checks(repo: str, number: int, sha: str, seconds: int) -> None:
    """For a repo without a gate: wait until there is at least one check and every check is green. A red one
    refuses at once, a pending or missing one after the wait. Without any check it refuses a conflict at once and
    otherwise asks once for the tests, if the wait leaves them time; when they cannot be started, it waits only
    WAIT_GATE for a first check. The one exception is in local_tests()."""
    start, asked = time.time(), False
    end = first = start + seconds       # first: until when a check has to be there at all
    while True:
        got = checks(repo, sha)
        if not got:
            pr = api(f"repos/{repo}/pulls/{number}")
            refuse_conflict(pr)
            if not asked and START_AFTER <= time.time() - start < seconds:
                asked = True
                if pr["head"]["sha"] != sha or not start_tests(repo, pr):
                    first = min(end, start + WAIT_GATE)
        red = {n: v for n, v in got.items() if v[0] not in ("success", "pending")}
        if red:
            command = local_command(repo)
            if command and not_started(repo, sha):
                return local_tests(repo, number, sha, command)
            raise Failed("A check is red on this commit, nothing was merged:\n" +
                         "\n".join(f"  {n}: {state} {text}".rstrip() for n, (state, text) in red.items()))
        if got and all(state == "success" for state, _ in got.values()):
            return
        if time.time() > (end if got else first):
            if not got:
                raise Failed("No check has reported on this commit, nothing was merged. A repo without a gate is "
                             "merged only on green checks.")
            raise Failed("Checks are still running on this commit, nothing was merged:\n" +
                         "\n".join(f"  {n}: {text}" for n, (state, text) in got.items() if state == "pending"))
        time.sleep(10)


def live_copy(repo: str, given: str | None) -> Path | None:
    """The clone of this repo on this machine: --live if given, else a folder of the repo's name next to the
    pipeline repos whose origin is this repo."""
    if given:
        return Path(given)
    try:
        parents = {Path(r["path"]).parent for r in config()["repos"]}
    except Failed:
        return None
    for parent in parents:
        path = parent / repo.split("/")[1]
        if (path / ".git").exists():
            url = run(["git", "remote", "get-url", "origin"], cwd=path, check=False).strip().lower()
            if url.removesuffix(".git").endswith(repo.lower()):
                return path
    return None


def merge_nogate(repo: str, number: int, pr: dict, wait: int, live: str | None = None) -> None:
    if not pr["merged"]:
        if pr["state"] != "open":
            raise Failed(f"Pull request {number} is closed, not merged.")
        refuse_conflict(pr)
        sha = pr["head"]["sha"]
        wait_checks(repo, number, sha, wait)
        now = api(f"repos/{repo}/pulls/{number}")
        if now["head"]["sha"] != sha:
            raise Failed(f"The pull request moved on from {sha[:7]} to {now['head']['sha'][:7]} while its checks "
                         "ran, nothing was merged. Run merge.py again for the new commit.")
        api(f"repos/{repo}/pulls/{number}/merge", "PUT",
            {"merge_method": "squash", "sha": sha, "commit_title": f"{pr['title']} (#{number})", "commit_message": ""})
        delete_head(repo, pr)
        try:
            if cloud_entry(repo):
                api(f"repos/{repo}/git/refs/heads/{result_branch(number)}", "DELETE")
        except Failed:
            pass        # there was no cloud run
        print(f"merged #{number}: {pr['title']}")
    path = live_copy(repo, live)
    if path is None:
        print(f"no live copy of {repo} found on this machine, nothing fetched (give it with --live <folder>)")
        return
    # fetch only: the owner keeps edits in such a live copy, a pull or reset could touch them
    try:
        run(["git", "fetch", "origin", "--prune", "--quiet"], cwd=path)
    except Failed as e:
        print(f"needs attention: merged, but {path} could not fetch: {e}")
        return
    print(f"fetched {path}, not pulled: it may hold edits that are not on main")


def merge(repo: str, number: int, wait: int | None = None, live: str | None = None) -> None:
    pr = api(f"repos/{repo}/pulls/{number}")
    if pr is None:
        raise Failed(f"{repo} has no pull request {number}")
    if not has_gate(repo):
        return merge_nogate(repo, number, pr, WAIT_CHECKS if wait is None else wait, live)
    wait = WAIT_GATE if wait is None else wait
    if not pr["merged"]:
        refuse_conflict(pr)
        sha = pr["head"]["sha"]
        wait_green(repo, sha, wait)
        api(f"repos/{repo}/pulls/{number}/merge", "PUT",
            {"merge_method": "squash", "sha": sha, "commit_title": f"{pr['title']} (#{number})", "commit_message": ""})
        delete_head(repo, pr)
        print(f"merged #{number}: {pr['title']}")

    # the release workflow tags the new version; wait for it, then make it live here
    files = paged(f"repos/{repo}/pulls/{number}/files")
    folders = sorted({d for d in (rules.skill_dir(f["filename"]) for f in files) if d})
    want = []
    for folder in folders:
        text = api(f"repos/{repo}/contents/{folder}/SKILL.md?ref=main", raw=True)
        version = rules.skill_version(text)
        if version:
            want.append((rules.skill_name(folder), version))
    end = time.time() + wait
    while want:
        have = {(t["name"].rpartition("--v")[0], rules.parse_version(t["name"].rpartition("--v")[2]))
                for t in paged(f"repos/{repo}/tags")}
        want = [w for w in want if w not in have]
        if not want:
            break
        if time.time() > end:
            raise Failed(f"Merged, but no tag yet for {want[0][0]} {rules.fmt(want[0][1])}. Check the Release workflow.")
        time.sleep(5)
    repo_entry(repo)
    for problem in sync():
        print(f"needs attention: {problem}")


def cli() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--wait", type=int, help=f"seconds to wait: for the gate and the tag {WAIT_GATE}, "
                    f"for the checks of a repo without a gate {WAIT_CHECKS}")
    ap.add_argument("--live", help="repo without a gate: its clone on this machine, if not found by name")
    a = ap.parse_args()
    merge(a.repo, a.pr, a.wait, a.live)
    return 0


if __name__ == "__main__":
    main(cli)
