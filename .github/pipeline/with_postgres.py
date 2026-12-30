"""Runs a test command against an empty Postgres of its own and removes it afterwards.

    python with_postgres.py --database app_test --user app --env APP_DB --env APP_TEST_DB [--cwd sub] -- python -m unittest

For `local_tests` in the pipeline config, when a repo's tests need a database. GitHub gives such a job a fresh Postgres as
a service; this is the same on this machine. The database server that already runs here is never touched:

- The new server lives in a temporary folder, listens on 127.0.0.1 only, on a free port, and has no password.
- Every --env variable is set to that database. Its name must end in _test, so tests that check the name accept it.
- The command gets a new, empty home folder and none of the caller's PG* variables. PGPASSFILE names a file that does
  not exist: on Windows libpq would otherwise find the account's password file, whatever APPDATA says.
- With --each GLOB the command runs once per matching file, --jobs at a time, each with a database of its own; {} stands
  for the file name. Red when one run is red or no file matches.
- When the server does not start, the command does not run and the exit code is 1. Otherwise it is the command's own.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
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
    env["PGPASSFILE"] = str(home / "no-pgpass")
    return env


def ready(data: Path, server: subprocess.Popen) -> bool:
    """Whether this very server accepts connections. Its own status file says so; an answer on the port does not prove it."""
    try:
        lines = (data / "postmaster.pid").read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return False
    return server.poll() is None and len(lines) > 7 and lines[7].strip() == "ready"


def stop(server: subprocess.Popen) -> None:
    """Ends the server by its process, never by pg_ctl: that reads the number from a file the tests can write to."""
    if os.name == "nt" and server.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(server.pid)], capture_output=True, creationflags=NO_WINDOW)
    if server.poll() is None:
        server.terminate() if os.name != "nt" else server.kill()
    server.wait()


def one_file(command: list, cwd: str, env: dict, file: Path) -> int:
    """Runs the command for one test file. Its output is shown when it is red, else only one line."""
    start = time.monotonic()
    done = subprocess.run([x.replace("{}", file.name) for x in command], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    text = done.stdout.decode("utf-8", errors="replace").strip()
    print((text[-2500:] if done.returncode else text.rpartition("\n")[2][:200])
          + f"\n{file.name}: exit code {done.returncode}, {time.monotonic() - start:.0f} s", flush=True)
    return done.returncode


def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(description="Run a command against an empty Postgres of its own.")
    p.add_argument("--database", required=True, help="name of the database, must end in _test")
    p.add_argument("--user", default="postgres")
    p.add_argument("--env", action="append", required=True, help="variable that gets the connection string; may repeat")
    p.add_argument("--cwd", default=".", help="folder the command runs in")
    p.add_argument("--each", metavar="GLOB", help="run the command once per file that matches, seen from --cwd")
    p.add_argument("--jobs", type=int, default=1, help="how many files run at the same time")
    p.add_argument("command", nargs="+")
    a = p.parse_args(argv)
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}_test", a.database) or not re.fullmatch(r"[a-z][a-z0-9_]*", a.user):
        p.error("--database must be a plain short name that ends in _test, --user a plain name")
    files = [None]
    if a.each is not None:
        files = sorted((f for f in Path(a.cwd).glob(a.each or "?") if f.is_file()), key=lambda f: -f.stat().st_size)  # longest first
        if not files or len({f.name for f in files}) < len(files):
            print(f"with_postgres: {a.each!r} matches {'two files of one name' if files else 'no file'}, the tests did not run",
                  file=sys.stderr)
            return 1
    bases = [a.database] if a.each is None else [f"{a.database[:-5]}_{i}_test" for i in range(len(files))]
    with tempfile.TemporaryDirectory(prefix="with-postgres-", ignore_cleanup_errors=True) as tmp:
        data, log, port = Path(tmp) / "data", Path(tmp) / "server.log", free_port()
        env = test_env(Path(tmp) / "home")
        quiet = {"env": env, "stdin": subprocess.DEVNULL}
        login = ["-h", "127.0.0.1", "-p", str(port), "-U", a.user, "--no-password"]
        done = subprocess.run([tool("initdb"), "-D", str(data), "-U", a.user, "-A", "trust", "-E", "UTF8", "--no-locale",
                               "--no-sync"], capture_output=True, text=True, errors="replace", creationflags=NO_WINDOW, **quiet)
        if done.returncode:
            print(f"with_postgres: initdb failed, the tests did not run\n{done.stdout}{done.stderr}", file=sys.stderr)
            return 1
        with open(log, "wb") as out:
            # A direct child, not pg_ctl: whoever kills this process tree also kills the server.
            server = subprocess.Popen([tool("postgres"), "-D", str(data), "-p", str(port), "-c", "listen_addresses=127.0.0.1",
                                       "-c", "fsync=off"], stdout=out, stderr=subprocess.STDOUT,
                                      creationflags=NO_WINDOW, **quiet)
        try:
            end = time.monotonic() + 60
            while not ready(data, server) and server.poll() is None and time.monotonic() < end:
                time.sleep(0.2)
            if not ready(data, server) or any(subprocess.run([tool("createdb"), *login, base], capture_output=True,
                                                             creationflags=NO_WINDOW, **quiet).returncode for base in bases):
                print("with_postgres: the server did not start, the tests did not run\n"
                      + log.read_text("utf-8", errors="replace")[-3000:], file=sys.stderr)
                return 1
            envs = [{**env, **{n: f"host=127.0.0.1 port={port} dbname={base} user={a.user}" for n in a.env}} for base in bases]
            if a.each is None:
                # No flag on purpose: the command shares this console, with a hidden one of its own its output would be lost.
                return subprocess.run(a.command, cwd=a.cwd, env=envs[0], creationflags=0).returncode
            with ThreadPoolExecutor(max(1, a.jobs)) as pool:
                codes = list(pool.map(lambda e, f: one_file(a.command, a.cwd, e, f), envs, files))
            red = [f.name for f, code in zip(files, codes) if code]
            print(f"with_postgres: {len(files)} files, red: {', '.join(red) or 'none'}", flush=True)
            return 1 if red else 0
        finally:
            stop(server)


if __name__ == "__main__":
    sys.exit(main())
