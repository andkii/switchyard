"""The login code (switchyard/web/login.py and web/routes/login.py, S§9.2): setting it, exchanging it for the token, the lock after
wrong tries, and that the code is written nowhere.
Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from switchyard import web  # noqa: E402
from switchyard.core import logs  # noqa: E402
from switchyard.runs import records  # noqa: E402
from switchyard.web import login  # noqa: E402
from test_switchyard_settings import TOKEN, Fixture  # noqa: E402

CODE, WRONG = "Zq7!pk", "Xv3?mm"
STATIC_JS = os.path.join(os.path.dirname(__file__), "..", "switchyard", "static", "js")


class Login(Fixture):
    def setUp(self):
        super().setUp()
        self.clock = [1_000_000.0]
        for patched in (mock.patch.object(login, "ITERATIONS", 1000),        # the count is the cost of one guess, not what is tested
                        mock.patch.object(login, "time", SimpleNamespace(time=lambda: self.clock[0]))):
            patched.start()
            self.addCleanup(patched.stop)

    def set_code(self, code=CODE):
        return self.call("POST", "/api/login_code", {"code": code, "confirm": True})

    def exchange(self, code, **kw):
        return self.call("POST", "/api/login", {"code": code}, token=None, **kw)

    def test_the_right_code_gives_the_token_and_a_wrong_one_is_refused(self):
        self.serve()
        self.assertEqual(self.set_code(), (200, {"set": True}))
        status, out = self.exchange(WRONG)
        self.assertEqual((status, out), (403, {"error": "wrong code"}))
        self.assertEqual(self.exchange(CODE.lower())[0], 403)                # exact: letter case counts
        status, out = self.exchange(CODE)
        self.assertEqual((status, out), (200, {"token": TOKEN}))
        self.assertEqual(self.call("GET", "/api/state", token=out["token"])[0], 200)
        with open(login.path(self.state_dir)) as f:
            self.assertNotIn(CODE, f.read())
        self.assertEqual(os.stat(login.path(self.state_dir)).st_mode & 0o777, 0o600)

    def test_a_foreign_host_or_origin_and_an_odd_body_are_refused(self):
        self.serve()
        self.set_code()
        self.assertEqual(self.exchange(CODE, host="example.test")[0], 403)
        self.assertEqual(self.exchange(CODE, headers={"Origin": "http://example.test"})[0], 403)
        for body in ({}, {"code": 123456}, []):
            self.assertEqual(self.call("POST", "/api/login", body, token=None)[0], 400)
        self.assertEqual(self.exchange(CODE)[0], 200)

    def test_an_entry_that_could_be_no_code_costs_no_try(self):
        self.serve()
        self.set_code()
        for _ in range(8):
            self.assertEqual(self.exchange(CODE[:5])[0], 400)
        self.assertEqual(self.exchange(CODE)[0], 200)

    def test_five_wrong_codes_lock_every_client_for_a_growing_time_also_after_a_restart(self):
        self.serve()
        self.set_code()
        for _ in range(4):
            self.assertEqual(self.exchange(WRONG), (403, {"error": "wrong code"}))
        self.assertEqual(self.exchange(WRONG), (403, {"error": "wrong code: try again in 60 seconds"}))
        self.assertEqual(self.exchange(CODE)[0], 429)                       # the right one too, and from any client
        self.server.shutdown()
        self.server.server_close()
        self.serve()                                                         # a new server on the same state directory
        self.assertEqual(self.exchange(CODE)[0], 429)
        self.clock[0] += 61
        self.assertEqual(self.exchange(WRONG), (403, {"error": "wrong code: try again in 120 seconds"}))
        self.clock[0] += 119
        self.assertEqual(self.exchange(CODE)[0], 429)
        self.clock[0] += 2
        self.assertEqual(self.exchange(CODE)[0], 200)
        self.assertEqual(self.exchange(WRONG), (403, {"error": "wrong code"}))         # the right code started the count again

    def test_the_wait_has_a_ceiling_and_a_new_code_starts_the_count_again(self):
        state_dir = self.state_dir
        login.set_code(state_dir, CODE)
        for _ in range(40):
            outcome, wait = login.attempt(state_dir, WRONG)
            self.assertEqual(outcome, "wrong")
            self.clock[0] += wait + 1
        self.assertEqual(wait, login.MAX_WAIT_S)
        login.attempt(state_dir, WRONG)
        self.assertEqual(login.attempt(state_dir, CODE)[0], "locked")
        login.set_code(state_dir, CODE)
        self.assertEqual(login.attempt(state_dir, CODE), ("ok", 0))

    def test_with_no_code_the_exchange_is_closed(self):
        self.serve()
        for code in (WRONG, CODE):
            status, out = self.exchange(code)
            self.assertEqual(status, 403)
            self.assertIn("no login code is set", out["error"])
        self.set_code()
        self.assertEqual(self.set_code(None), (200, {"set": False}))         # cleared: closed again
        self.assertIn("no login code is set", self.exchange(CODE)[1]["error"])
        self.assertEqual(self.call("GET", "/api/login_code"), (200, {"set": False}))

    def test_an_unreadable_record_closes_the_exchange_and_a_new_code_repairs_it(self):
        self.serve()
        for text in ("not json", "null", "[]", '{"salt": "zz"}'):
            with self.subTest(text=text), contextlib.redirect_stderr(io.StringIO()):
                with open(login.path(self.state_dir), "w") as f:
                    f.write(text)
                status, out = self.exchange(CODE)
                self.assertEqual(status, 500)
                self.assertNotIn("token", out)
        self.set_code()
        self.assertEqual(self.exchange(CODE)[0], 200)

    def test_an_unreadable_or_unusable_record_is_said_to_be_so_by_both_routes(self):
        self.serve()
        self.set_code()
        with open(login.path(self.state_dir)) as f:
            good = json.load(f)
        unusable = [{"iterations": 0}, {"iterations": login.MAX_ITERATIONS + 1}, {"iterations": float("inf")}, {"failures": -1},
                    {"failures": float("inf")}, {"locked_until": float("inf")}, {"locked_until": float("nan")}, {"hash": ""}]
        for text in ["not json"] + [json.dumps(dict(good, **values)) for values in unusable]:
            with self.subTest(text=text), contextlib.redirect_stderr(io.StringIO()):
                with open(login.path(self.state_dir), "w") as f:
                    f.write(text)
                status, out = self.call("GET", "/api/login_code")
                self.assertEqual(status, 500)                                # not {"set": false}: the page keeps Clear enabled
                self.assertIn("cannot read", out["error"])
                self.assertEqual(self.exchange(CODE), (500, {"error": "the login code cannot be checked: see the log"}))

    def test_a_code_replaced_or_cleared_while_a_try_is_hashing_stays_so(self):
        real, new = login.digest, "Ne9#cd"
        for name, change in (("set", lambda: login.set_code(self.state_dir, new)), ("clear", lambda: login.clear(self.state_dir))):
            with self.subTest(change=name):
                login.set_code(self.state_dir, CODE)
                hashing, release = threading.Event(), threading.Event()

                def held(code, *args):
                    if code == WRONG:                                        # the try only, not the hashing of a new code
                        hashing.set()
                        release.wait(30)
                    return real(code, *args)

                with mock.patch.object(login, "digest", held):
                    trying = threading.Thread(target=login.attempt, args=(self.state_dir, WRONG))
                    changing = threading.Thread(target=change)
                    trying.start()
                    self.assertTrue(hashing.wait(30))                        # the try has read the old record
                    changing.start()
                    changing.join(timeout=0.5)                               # time to finish now, were it not made to wait
                    release.set()
                    trying.join(timeout=30)
                    changing.join(timeout=30)
                if name == "set":
                    self.assertEqual(login.attempt(self.state_dir, new), ("ok", 0))
                else:
                    self.assertIsNone(login.read(self.state_dir))

    def test_wrong_codes_sent_in_parallel_do_not_outrun_the_count(self):
        login.set_code(self.state_dir, CODE)
        real, start, outcomes = login.digest, threading.Barrier(12), []

        def slow(*args):
            time.sleep(0.05)                                                 # every try is still hashing when the others read the count
            return real(*args)

        def one():
            start.wait()
            outcomes.append(login.attempt(self.state_dir, WRONG)[0])

        with mock.patch.object(login, "digest", slow):
            threads = [threading.Thread(target=one) for _ in range(12)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        self.assertEqual(sorted(outcomes), ["locked"] * 7 + ["wrong"] * 5)

    def test_a_try_whose_count_cannot_be_stored_is_not_answered(self):
        self.serve()
        self.set_code()
        full = mock.patch.object(login, "write", side_effect=OSError(28, "No space left on device"))
        with contextlib.redirect_stderr(io.StringIO()):
            with full:
                with self.assertRaises(OSError):
                    login.attempt(self.state_dir, WRONG)
                status, out = self.exchange(WRONG)
                self.assertEqual((status, out), (500, {"error": "the login code cannot be checked: see the log"}))
            self.assertEqual(self.exchange(WRONG)[0], 403)                   # one wrong try is counted now
            with full:
                status, out = self.exchange(CODE)                            # the right code, with a count to reset
                self.assertEqual(status, 500)
                self.assertNotIn("token", out)

    def test_a_code_that_cannot_be_written_or_removed_is_a_500_and_the_old_one_stays(self):
        self.serve()
        self.set_code()

        def denied(*_args):
            raise PermissionError(13, "Permission denied")

        for new, patched in (("Ne9#cd", mock.patch.object(login, "write", denied)),
                             (None, mock.patch.object(login, "os", SimpleNamespace(unlink=denied, path=os.path)))):
            with self.subTest(code=new), contextlib.redirect_stderr(io.StringIO()):
                with patched:
                    status, out = self.set_code(new)
                self.assertEqual(status, 500)
                self.assertIn("Permission denied", out["error"])
                self.assertEqual(self.exchange(CODE), (200, {"token": TOKEN}))

    def post_raw(self, path, data, length=None, token=None):
        """A POST whose body is `data` as it is; `length` alone announces a body and sends none."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(conn.close)
        conn.putrequest("POST", path)
        conn.putheader("Content-Length", str(len(data) if length is None else length))
        if token:
            conn.putheader(web.TOKEN_HEADER, token)
        conn.endheaders(data or None)
        res = conn.getresponse()
        return res.status, json.loads(res.read())

    def test_a_large_or_deeply_nested_body_is_answered_and_is_no_error_event(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.serve()
            self.assertEqual(self.post_raw("/api/login", b"", length=1025)[0], 413)
            self.assertEqual(self.post_raw("/api/login", b"[" * 1024), (400, {"error": "body is not JSON"}))
            # deeper than any parser goes: the other routes read their bodies the same way, with the larger limit
            self.assertEqual(self.post_raw("/api/layout", b"[" * 200_000, token=TOKEN), (400, {"error": "body is not JSON"}))
        self.assertNotIn("background_error", [e["kind"] for e in records.query(self.runner.store, limit=500)])

    def test_setting_the_code_is_the_pages_own_guarded_action(self):
        self.serve()
        body = {"code": CODE, "confirm": True}
        self.assertEqual(self.call("POST", "/api/login_code", body, token=None)[0], 401)
        self.assertEqual(self.call("POST", "/api/login_code", body, headers={"X-Switchyard-Origin": "mcp"})[0], 403)
        self.assertEqual(self.call("POST", "/api/login_code", body, headers={"Origin": "http://example.test"})[0], 403)
        self.assertEqual(self.call("POST", "/api/login_code", {"code": CODE})[0], 409)
        self.assertEqual(self.call("POST", "/api/login_code", {"code": None})[0], 409)
        for code in ("12345", "1234567", "12 456", "abcdé1", "", 123456):
            with self.subTest(code=code):
                self.assertEqual(self.set_code(code)[0], 400)
        self.assertFalse(os.path.exists(login.path(self.state_dir)))

    def test_the_code_is_in_no_log_line_event_or_answer(self):
        log = io.StringIO()
        answers = []
        with contextlib.redirect_stderr(log):
            self.serve()
            answers.append(self.call("POST", "/api/login_code", {"code": CODE}))      # refused: not confirmed
            answers.append(self.set_code(CODE + "x"))                                   # refused: too long
            answers.append(self.set_code())
            answers.append(self.call("GET", "/api/login_code"))
            answers += [self.exchange(CODE)] + [self.exchange(CODE + "x") for _ in range(6)] + [self.exchange(CODE)]
            answers += [self.call("GET", "/api/settings"), self.call("GET", "/api/state")]
            logs.drain()
        events = records.query(self.runner.store, limit=500)
        self.assertIn("settings_changed", [e["kind"] for e in events])
        self.assertIn("login code set", log.getvalue())
        for name, text in (("log", log.getvalue()), ("events", json.dumps(events)), ("answers", repr(answers))):
            with self.subTest(where=name):
                self.assertNotIn(CODE, text)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_page_without_a_token_stores_the_one_the_code_gives(self):
        self.serve()
        self.set_code()
        script = ('import {showLogin} from "' + os.path.abspath(os.path.join(STATIC_JS, "login.js")) + '";'
                  "const [base, code] = process.argv.slice(1), real = fetch, stored = {}, out = [];"
                  "const form = {hidden: true}, input = {value: ''}, note = {textContent: ''};"
                  "globalThis.document = {getElementById: id => ({login: form, 'login-code': input, 'login-note': note})[id]};"
                  "globalThis.localStorage = {setItem: (k, v) => { stored[k] = v; }};"
                  "let reloaded = 0; globalThis.location = {reload: () => { reloaded++; }};"
                  "globalThis.fetch = (path, options) => real(base + path, options);"
                  "showLogin();"
                  "for (const typed of ['wrong!', code]) { input.value = typed; await form.onsubmit({preventDefault() {}});"
                  "  out.push([form.hidden, input.value, note.textContent, {...stored}, reloaded]); }"
                  "console.log(JSON.stringify(out));")
        done = subprocess.run(["node", "--input-type=module", "-e", script, f"http://127.0.0.1:{self.port}", CODE],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [[False, "", "wrong code", {}, 0], [False, "", "", {"switchyard-token": TOKEN}, 1]])

    def test_the_page_serves_the_form_without_a_token(self):
        self.serve()
        status, page = self.call("GET", "/", token=None)
        self.assertEqual(status, 200)
        self.assertIn(b'id="login-code"', page)
        self.assertEqual(self.call("GET", "/js/login.js", token=None)[0], 200)
        with open(os.path.join(STATIC_JS, "main.js"), encoding="utf-8") as f:
            self.assertIn("showLogin();", f.read())


if __name__ == "__main__":
    unittest.main()
