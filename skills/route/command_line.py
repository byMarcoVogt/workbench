"""The providers' command lines: where route keeps its files, how one is started, and how it is kept current.

route.py imports this; it is not called on its own.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

TIMEOUT = 3 * 3600               # a run that takes longer than this is stopped and ends as error
DROP_ENV = ("CLAUDE", "ANTHROPIC", "OPENAI_API_KEY")   # the child starts like one opened by hand, on its own login
KEEP_ENV = ("CLAUDE_CODE_ENABLE_TELEMETRY",)   # the Run Log's export reaches a Claude child too (issue 115)
QUIET = 30 * 60                  # Claude is updated only when the last Claude run ended this long ago
UPDATE_WAIT = 15 * 60            # longer than an update can take: how long a call waits for another one's update


def data_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "route"     # where records always were


def runs_dir() -> Path:
    if os.environ.get("ROUTE_RUNS"):
        return Path(os.environ["ROUTE_RUNS"])
    return data_dir() / "runs"


def child_env() -> dict:
    return {k: v for k, v in os.environ.items() if k.upper() in KEEP_ENV or not k.upper().startswith(DROP_ENV)}


def spawn(argv: list[str], text: str, cwd: Path, timeout: float = TIMEOUT, env: dict | None = None) -> dict:
    """Runs one provider command line. No shell, no lock, no wait of Route's own."""
    try:
        p = subprocess.run(argv, input=text, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=str(cwd), env=env or child_env(), timeout=timeout)
        return {"code": p.returncode, "out": p.stdout or "", "err": p.stderr or ""}
    except subprocess.TimeoutExpired:
        return {"code": -1, "out": "", "err": f"stopped after {timeout:.0f} seconds without an answer"}
    except OSError as e:
        return {"code": -1, "out": "", "err": f"cannot start {argv[0]}: {e}"}


def tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[\s_\-/]+", name.strip().lower()) if t]


def version(model_id: str) -> tuple:
    for t in tokens(model_id):
        if re.fullmatch(r"\d+(?:\.\d+)*", t):
            return tuple(int(x) for x in t.split("."))
    return ()


class CommandLine:
    """One command line that route starts, and updates at most once a day."""
    name = ""
    cli = ""                          # the command line's name on PATH
    release = ""                      # where the CLI's newest release is named
    cli_update: dict | None = None    # what keeping the command line current did in this call, when it did anything

    def exe(self) -> list[str] | None:
        """The command line that starts the provider, or None when it is not installed."""
        if not self.cli:                # a provider that needs no command line
            return []
        found = shutil.which(self.cli)
        return [found] if found else None

    def latest(self) -> str:
        with urllib.request.urlopen(self.release, timeout=15) as r:
            return json.load(r)["version"]

    def stamp(self) -> Path:
        return runs_dir().parent / f"{self.cli}-update.json"

    def checked_today(self) -> bool:
        try:
            return json.loads(self.stamp().read_text(encoding="utf-8")).get("checked") == datetime.date.today().isoformat()
        except (OSError, ValueError, AttributeError):
            return False

    def try_current(self) -> None:
        """Keeping the CLI current never stops a call, not even a stamp it cannot write."""
        try:
            self.keep_current()
        except Exception as e:
            self.cli_update = {"state": "failed", "error": f"{type(e).__name__}: {e}"}

    def keep_current(self) -> None:
        """At most once a day: updates the CLI when it is behind."""
        if self.checked_today():
            return
        self.stamp().parent.mkdir(parents=True, exist_ok=True)
        # the stamp comes first, so a failure is not retried all day
        self.stamp().write_text(json.dumps({"checked": datetime.date.today().isoformat()}), encoding="utf-8")
        ask = lambda *args, t=60: spawn(self.exe() + list(args), "", Path.cwd(), timeout=t)
        installed = ask("--version")["out"].strip()
        try:
            newest = self.latest()
        except Exception as e:      # offline, or a reply broken off halfway
            self.cli_update = {"state": "failed", "installed": installed, "error": f"cannot read the latest release: {e!r}"}
            return
        if installed and version(installed) >= version(newest):
            return
        env = child_env()
        if os.environ.get("SystemRoot"):   # Windows' own tar first: Git Bash's GNU tar reads C:\ as a host name
            env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32") + os.pathsep + env.get("PATH", "")
        raw = spawn(self.exe() + ["update"], "", Path.cwd(), timeout=600, env=env)
        now = ask("--version")["out"].strip()
        done = raw["code"] == 0 and version(now) >= version(newest)
        self.cli_update = {"state": "updated" if done else "failed", "installed": now or installed, "latest": newest}
        if not installed:
            self.cli_update["why"] = "the version installed before could not be read"
        if not done:
            self.cli_update["error"] = (raw["err"] or raw["out"]).strip()[-500:] or f"exit code {raw['code']}"


class UpdatedWhenQuiet(CommandLine):
    """A command line that picks the model behind a bare name itself, so an update can change the model."""

    def keep_current(self) -> None:
        """A new CLI can mean a newer model behind a bare name, so a series of runs must not see the change: no update
        while a Claude run is active or ended less than QUIET ago. The next call then looks again. Calls that start
        together wait for the one that updates, so all of them run on the same version."""
        if Path(self.exe()[-1]).suffix.lower() in (".cmd", ".bat", ".ps1"):
            self.cli_update = {"state": "skipped", "why": f"{self.cli} starts through a script, so route cannot see "
                                                          "whether it is in use; update it by hand"}
            return
        lock, waited, denied = self.stamp().with_suffix(".lock"), time.monotonic(), 0
        # the stamp is written before the update, so a stamp beside a lock means the update is still going on
        if self.checked_today() and not lock.exists():
            return
        lock.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
                break
            except PermissionError:         # Windows, for a moment, while the other call deletes it
                denied += 1
                if denied > 25:
                    raise
                time.sleep(0.2)
            except FileExistsError:
                if time.monotonic() - waited > UPDATE_WAIT:
                    lock.unlink(missing_ok=True)            # left behind by a call that was killed
                    raise TimeoutError(f"another call held {lock.name} for too long; removed it")
                time.sleep(0.2)
        try:
            if self.checked_today():
                return
            if why := self.busy():
                self.cli_update = {"state": "waiting", "why": why}
            else:
                super().keep_current()
        finally:
            lock.unlink(missing_ok=True)

    def busy(self) -> str:
        """Why the CLI must not change now; empty when nothing runs."""
        for run in runs_dir().glob(f"*-{self.name}-*"):
            ended = run / "meta.json"       # written when a run is over; without it the run is active, or was killed
            try:
                if ended.is_file():
                    if time.time() - ended.stat().st_mtime < QUIET:
                        return f"a Claude run ended less than {QUIET // 60} minutes ago"
                elif time.time() - run.stat().st_mtime < TIMEOUT:
                    return "another Claude run is active"
            except OSError:
                continue
        return "the Claude command line is in use" if self.in_use() else ""

    def in_use(self) -> bool:
        """Also sees runs route did not start: the system refuses to open a running program for writing."""
        try:
            with open(self.exe()[-1], "r+b"):
                return False
        except FileNotFoundError:
            return False
        except OSError:
            return True
