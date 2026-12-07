#!/usr/bin/env python3
"""Checks for the 0x44 retry in send_control() (#26): a 0x44 from an old token gets one fresh login
and one resend of the same frame; a 0x44 from a fresh token, a done command and a failed login are
left alone. Nothing here touches the network or real data.

    python3 tools/control_selftest.py
"""
import atexit
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
atexit.register(_TMP.cleanup)
os.environ["CARLINKO_DATA"] = _TMP.name        # never the real creds.json / token.txt
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auth     # noqa: E402
import server   # noqa: E402

OP = "741001"
REFUSED = {"code": "0000", "data": "x__" + OP + "44"}
DONE = {"code": "0000", "data": "x__" + OP + "00"}


class Retry44(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(_TMP.name, "creds.json"), "w") as f:
            json.dump({"vehicle_id": "1", "device_sn": "SN", "control_plain": True}, f)
        with open(auth.TOKEN_FILE, "w") as f:
            f.write("old-token")
        self.age(2 * 3600)

    def age(self, seconds):
        t = time.time() - seconds
        os.utime(auth.TOKEN_FILE, (t, t))

    def run_with(self, replies, login=None):
        sent = []
        def once(vid, dsn, data, timeout):
            sent.append(data)
            return dict(replies[len(sent) - 1])
        with patch.object(server, "_control_data", side_effect=lambda op: op), \
             patch.object(server, "_send_control_once", side_effect=once), \
             patch.object(auth, "login", side_effect=login or (lambda *a, **k: "new")) as lg:
            d = server.send_control(OP)
        return d, sent, lg.call_count

    def test_old_token_relogs_and_resends_once(self):
        d, sent, logins = self.run_with([REFUSED, DONE])
        self.assertEqual((logins, sent), (1, [OP, OP]))
        self.assertTrue(d.get("relogged"))
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "00")

    def test_still_44_after_fresh_login_is_not_retried_again(self):
        d, sent, logins = self.run_with([REFUSED, REFUSED])
        self.assertEqual((logins, len(sent)), (1, 2))
        self.assertTrue(d.get("relogged"))

    def test_fresh_token_is_taken_as_allow_list(self):
        self.age(60)
        d, sent, logins = self.run_with([REFUSED])
        self.assertEqual((logins, len(sent)), (0, 1))
        self.assertFalse(d.get("relogged"))

    def test_done_command_never_relogs(self):
        d, sent, logins = self.run_with([DONE])
        self.assertEqual((logins, len(sent)), (0, 1))

    def test_login_refused_keeps_the_original_verdict(self):
        def boom(*a, **k): raise auth.LoginWait("guard", wait=60)
        d, sent, logins = self.run_with([REFUSED], login=boom)
        self.assertEqual(len(sent), 1)
        self.assertIn("relogin_error", d)
        self.assertEqual(server.control_verdict(OP, d["data"])[1], "44")


if __name__ == "__main__":
    unittest.main(verbosity=2)
