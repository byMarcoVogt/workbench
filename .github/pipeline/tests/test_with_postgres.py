"""Tests of with_postgres.py. The ones that need Postgres itself skip where it is not installed."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import with_postgres as wp  # noqa: E402

try:
    wp.tool("initdb")
    MISSING = ""
except SystemExit as e:
    MISSING = str(e)

# What a test command sees: its variables, and whether the server answers under the name the tests check.
LOOK = """import json, os, subprocess, sys
db = dict(x.split('=') for x in os.environ['A_DB'].split())
ask = [sys.argv[2], '-h', db['host'], '-p', db['port'], '-U', db['user'], '-d', db['dbname'], '-w', '-Atc', 'select current_database()']
print(json.dumps([dict(os.environ), subprocess.run(ask, capture_output=True, text=True).stdout.strip()]), file=open(sys.argv[1], 'w'))
sys.exit(7)"""


def call(*argv):
    with contextlib.redirect_stderr(io.StringIO()) as err:
        return wp.main(list(argv)), err.getvalue()


class WithPostgres(unittest.TestCase):
    def test_refuses_a_name_without_test_ending(self):
        for name in ("app", "port=5432 dbname=app_test", "-eapp_test", "a" * 60 + "_test"):
            with self.subTest(name), mock.patch.object(wp.subprocess, "run") as run, self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                wp.main([f"--database={name}", "--env", "A_DB", "--", "python"])
            run.assert_not_called()

    @unittest.skipIf(MISSING, MISSING)
    def test_own_server_own_home_and_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "seen.json"
            caller = {"PGPASSFILE": "secret.conf", "PGHOST": "real", "A_DB": "dbname=real", "KEEP": "yes"}
            with mock.patch.dict(os.environ, caller):
                code, _ = call("--database", "app_test", "--user", "app", "--env", "A_DB", "--env", "B_DB", "--cwd", d, "--",
                               sys.executable, "-c", LOOK, str(out), wp.tool("psql"))
            env, name = json.loads(out.read_text())
        self.assertEqual((code, name, env["KEEP"]), (7, "app_test", "yes"))
        self.assertEqual(env["A_DB"], env["B_DB"])
        self.assertRegex(env["A_DB"], r"^host=127\.0\.0\.1 port=\d+ dbname=app_test user=app$")
        self.assertNotIn("port=5432 ", env["A_DB"])
        self.assertEqual([k for k in env if k.upper().startswith("PG")], ["PGPASSFILE"])
        self.assertTrue(env["PGPASSFILE"].startswith(env["HOME"]))
        self.assertIn("with-postgres-", env["HOME"])
        self.assertFalse(Path(env["HOME"]).parent.exists(), "the server is stopped and its folder removed")

    @unittest.skipIf(MISSING, MISSING)
    def test_each_file_has_its_own_database_and_one_red_is_red(self):
        see = "import os, pathlib, sys; pathlib.Path(sys.argv[1] + '.seen').write_text(os.environ['A_DB']); sys.exit('b' in sys.argv[1])"
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
            for name in ("a.py", "b.py", "c.py"):
                (Path(d) / name).write_text("")
            args = ["--database", "app_test", "--env", "A_DB", "--cwd", d, "--jobs", "2"]
            code, _ = call(*args, "--each", "*.py", "--", sys.executable, "-c", see, "{}")
            seen = {f.read_text().split("dbname=")[1].split()[0] for f in Path(d).glob("*.seen")}
            green, _ = call(*args, "--each", "[ac].py", "--", sys.executable, "-c", see, "{}")
        self.assertEqual((code, green, seen), (1, 0, {"app_0_test", "app_1_test", "app_2_test"}))
        self.assertIn("3 files, red: b.py", out.getvalue())

    def test_no_file_or_two_of_one_name_is_red(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "sub" / "folder.py").mkdir(parents=True)
            for name in ("a.py", "sub/a.py"):
                (Path(d) / name).write_text("")
            for glob in ("*.txt", "sub/f*.py", "", "**/a.py"):
                with self.subTest(glob):
                    code, err = call("--database", "app_test", "--env", "A_DB", "--cwd", d, "--each", glob, "--", sys.executable)
                    self.assertEqual(code, 1)
                    self.assertIn("the tests did not run", err)

    @unittest.skipIf(MISSING, MISSING)
    def test_a_changed_pid_file_stops_nobody_else(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (other.kill(), other.wait()))
        change = ("import os, pathlib, sys; f = pathlib.Path(os.environ['HOME']).parent / 'data' / 'postmaster.pid'; "
                  "x = f.read_text().splitlines(); x[0] = sys.argv[1]; f.write_text('\\n'.join(x))")
        code, _ = call("--database", "app_test", "--env", "A_DB", "--", sys.executable, "-c", change, str(other.pid))
        self.assertEqual((code, other.poll()), (0, None))

    @unittest.skipIf(MISSING, MISSING)
    def test_no_server_means_no_tests(self):
        with tempfile.TemporaryDirectory() as d:
            ran = Path(d) / "ran"
            # A port that is taken: the server gives up at once.
            with wp.socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                s.listen()
                with mock.patch.object(wp, "free_port", return_value=s.getsockname()[1]):
                    code, err = call("--database", "app_test", "--env", "A_DB", "--", sys.executable, "-c",
                                     "import sys; open(sys.argv[1], 'w')", str(ran))
            self.assertEqual((code, ran.exists()), (1, False))
            self.assertIn("the tests did not run", err)


if __name__ == "__main__":
    unittest.main()
