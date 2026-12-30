"""Runs a test command against an empty Postgres of its own and removes it afterwards.

    python with_postgres.py --database app_test --user app --env APP_DB --env APP_TEST_DB [--cwd sub] -- python -m unittest

For `local_tests` in the pipeline config, when a repo's tests need a database. GitHub gives such a job a fresh Postgres as
a service; this is the same on this machine. The database server that already runs here is never touched:

- The new server lives in a temporary folder, listens on 127.0.0.1 only, on a free port, and has no password.
- Every --env variable is set to that database. Its name must end in _test, so tests that check the name accept it.
- The command gets a new, empty home folder and none of the caller's PG* variables: it finds no password file, no
  settings and no state of the programs that run here.
- When the server does not start, the command does not run and the exit code is 1. Otherwise it is the command's own.
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def tool(name: str) -> str:
    """Path of a Postgres program: from PATH, else the newest version in the usual Windows folder."""
    found = shutil.which(name)
    if found:
        return found
    base = Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "PostgreSQL"
    versions = [p for p in base.glob("*") if p.name.isdigit() and (p / "bin" / f"{name}.exe").exists()]
    if not versions:
        raise SystemExit(f"with_postgres: {name} was not found, the tests did not run")
    return str(max(versions, key=lambda p: int(p.name)) / "bin" / f"{name}.exe")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_env(home: Path) -> dict:
    """The caller's environment without PG* variables and with an empty home folder."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
    folders = {"HOME": home, "USERPROFILE": home, "APPDATA": home / "AppData" / "Roaming",
               "LOCALAPPDATA": home / "AppData" / "Local"}
    for name, folder in folders.items():
        folder.mkdir(parents=True, exist_ok=True)
        env[name] = str(folder)
    return env


def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(description="Run a command against an empty Postgres of its own.")
    p.add_argument("--database", required=True, help="name of the database, must end in _test")
    p.add_argument("--user", default="postgres")
    p.add_argument("--env", action="append", required=True, help="variable that gets the connection string; may repeat")
    p.add_argument("--cwd", default=".", help="folder the command runs in")
    p.add_argument("command", nargs="+")
    a = p.parse_args(argv)
    if not a.database.endswith("_test"):
        p.error("--database must end in _test")
    with tempfile.TemporaryDirectory(prefix="with-postgres-", ignore_cleanup_errors=True) as tmp:
        data, log, port = Path(tmp) / "data", Path(tmp) / "server.log", free_port()
        env = test_env(Path(tmp) / "home")
        quiet = {"env": env, "creationflags": NO_WINDOW, "stdin": subprocess.DEVNULL}
        login = ["-h", "127.0.0.1", "-p", str(port), "-U", a.user, "--no-password"]
        done = subprocess.run([tool("initdb"), "-D", str(data), "-U", a.user, "-A", "trust", "-E", "UTF8", "--no-locale",
                               "--no-sync"], capture_output=True, text=True, errors="replace", **quiet)
        if done.returncode:
            print(f"with_postgres: initdb failed, the tests did not run\n{done.stdout}{done.stderr}", file=sys.stderr)
            return 1
        with open(log, "wb") as out:
            # A direct child, not pg_ctl: whoever kills this process tree also kills the server.
            server = subprocess.Popen([tool("postgres"), "-D", str(data), "-p", str(port), "-c", "listen_addresses=127.0.0.1",
                                       "-c", "fsync=off"], stdout=out, stderr=subprocess.STDOUT, **quiet)
        try:
            end = time.monotonic() + 60
            patient = {**quiet, "env": {**env, "PGCONNECT_TIMEOUT": "5"}}  # something else may sit on the port and never answer
            while subprocess.run([tool("createdb"), *login, a.database], capture_output=True, **patient).returncode:
                if server.poll() is not None or time.monotonic() > end:
                    print("with_postgres: the server did not start, the tests did not run\n"
                          + log.read_text("utf-8", errors="replace")[-3000:], file=sys.stderr)
                    return 1
                time.sleep(0.5)
            for name in a.env:
                env[name] = f"host=127.0.0.1 port={port} dbname={a.database} user={a.user}"
            return subprocess.run(a.command, cwd=a.cwd, env=env).returncode
        finally:
            subprocess.run([tool("pg_ctl"), "stop", "-D", str(data), "-m", "immediate", "-w"], capture_output=True, **quiet)
            if server.poll() is None:
                server.kill()
            server.wait()


if __name__ == "__main__":
    sys.exit(main())
