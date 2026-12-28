"""Regression tests for defects reproduced on 2026-12-17 (hark/harden-2026-12-17).

1. Stored XSS: a client's order brief was rendered into the owner
   console with innerHTML unescaped (owner.js orderCard), so a client
   could run script in the owner's page and read the owner token from
   localStorage. Checked by rendering the real orderCard() in node.
2. Anonymous problem flood: POST /api/orders/<anything>/record-payment
   with no token created a new urgent "payment" problem per distinct
   id (texts John at once, kept forever). Now refused before the
   problem reporter.
3. Request body: a negative / non-numeric Content-Length blocked a
   worker or dropped the connection; an oversized body was read in
   full. Now 400 / 413 before reading.
4. GET /frontend/ (empty file name) returned a 500 with a filesystem
   path in the error. Now 404.
"""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

PAYLOAD = '<img src=x onerror="window.__pwned=1">'
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "jga_server_hardening", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["jga_server_hardening"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(
        base + path, data=None if body is None else json.dumps(body).encode(),
        headers=h, method="GET" if body is None else "POST")
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def raw_status(port, request, timeout=3):
    s = socket.create_connection(("127.0.0.1", port))
    s.settimeout(timeout)
    try:
        s.sendall(request)
        return s.recv(4096).split(b"\r\n")[0].decode()
    except socket.timeout:
        return "TIMEOUT"
    finally:
        s.close()


def render_order_card(order):
    """Run the owner console's own orderCard()/esc() in node; return HTML."""
    js = open(os.path.join(HERE, "frontend", "owner.js")).read()
    start = js.index("function orderCard(")
    end = js.index("\n}\n", start) + 3
    esc_at = js.index("function esc(")
    esc_src = js[esc_at:js.index("\n", esc_at)]
    script = ("const money=(c)=>'$'+(c/100).toFixed(2);\n" + esc_src + "\n"
              + js[start:end] + "\nconst o=JSON.parse(require('fs').readFileSync(0,'utf8'));"
              "process.stdout.write(orderCard(o));")
    out = subprocess.run(["node", "-e", script], input=json.dumps(order),
                         capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return out.stdout


class TestHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_isolated_server()
        cls.srv = cls.mod.ThreadingHTTPServer(("127.0.0.1", 0), cls.mod.Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["JGA_OWNER_SETUP_TOKEN"] = "test-only-bootstrap-token"
        _, r = call(cls.base, "/api/setup-owner", {"password": "owner-pass-123",
                                                   "setup_token": "test-only-bootstrap-token"})
        assert r.get("ok"), r
        cls.owner = call(cls.base, "/api/login-owner", {"password": "owner-pass-123"})[1]["token"]
        call(cls.base, "/api/clients", {"name": "Eve", "email": "eve@example.com",
                                        "password": "client-pass-123"})
        cls.client = call(cls.base, "/api/login-client", {"email": "eve@example.com",
                                                          "password": "client-pass-123"})[1]["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    @unittest.skipUnless(shutil.which("node"), "node is required to render owner.js")
    def test_client_brief_is_escaped_in_owner_console(self):
        s, order = call(self.base, "/api/orders", {"package_id": "logo", "brief": PAYLOAD}, self.client)
        self.assertEqual(s, 200, order)
        s, orders = call(self.base, "/api/orders", token=self.owner)
        mine = [o for o in orders if o["order_id"] == order["order_id"]][0]
        self.assertEqual(mine["brief"], PAYLOAD)  # stored as typed; escaping is at render
        html = render_order_card(mine)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;img src=x onerror=&quot;window.__pwned=1&quot;&gt;", html)

    def test_frontend_never_inserts_unescaped_brief_or_title(self):
        for name in ("owner.js", "app.js"):
            src = open(os.path.join(HERE, "frontend", name)).read()
            for raw in ("${o.brief", "${o.title}", "${e.message}"):
                self.assertNotIn(raw, src, "%s renders %s unescaped" % (name, raw))

    def test_anonymous_record_payment_creates_no_problem(self):
        before = len(call(self.base, "/api/owner/problems", token=self.owner)[1]["problems"])
        for i in range(20):
            s, r = call(self.base, "/api/orders/FAKE%d/record-payment" % i,
                        {"stripe_object_id": "pi_x", "amount_cents": 1, "kind": "deposit"})
            self.assertEqual(s, 400, r)
        # A signed-in client is refused the same way (owner only).
        s, _ = call(self.base, "/api/orders/FAKE-C/record-payment",
                    {"stripe_object_id": "pi_x", "amount_cents": 1, "kind": "deposit"}, self.client)
        self.assertEqual(s, 400)
        # The owner naming an order that does not exist is refused, not a problem.
        s, r = call(self.base, "/api/orders/order-9999/record-payment",
                    {"stripe_object_id": "pi_x", "amount_cents": 1, "kind": "deposit"}, self.owner)
        self.assertEqual(s, 400)
        self.assertIn("no such order", r["error"])
        after = len(call(self.base, "/api/owner/problems", token=self.owner)[1]["problems"])
        self.assertEqual(before, after)

    def test_bad_content_length_is_refused_before_reading(self):
        self.assertIn(" 400 ", raw_status(self.port,
            b"POST /api/login-owner HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n{}"))
        self.assertIn(" 400 ", raw_status(self.port,
            b"POST /api/login-owner HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n{}"))
        big = self.mod.MAX_BODY_BYTES + 1
        self.assertIn(" 413 ", raw_status(self.port,
            b"POST /api/login-owner HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % big))
        # A normal small body still works.
        s, _ = call(self.base, "/api/login-owner", {"password": "owner-pass-123"})
        self.assertEqual(s, 200)

    def test_frontend_directory_is_404_not_500(self):
        s, r = call(self.base, "/frontend/")
        self.assertEqual(s, 404, r)
        self.assertNotIn("/", r.get("error", "").replace("not found", ""))


if __name__ == "__main__":
    unittest.main()
