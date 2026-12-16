"""独立断网回归。使用真实 OCI SDK 的签名和序列化，只模拟预检和 HTTP 传输。"""

import json
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def offline(event, args):
    if event.startswith("socket."):
        raise AssertionError("禁止联网")


if __name__ == "__main__":
    sys.addaudithook(offline)

import oci
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from oci._vendor import requests
from urllib3.exceptions import HeaderParsingError

ROOT = Path(__file__).resolve().parent
RETRIES = "OCI_HEADER_PARSING_ERROR_MAX_RETRIES"


class Transport(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        self.enterContext(patch.dict(os.environ, {"HOME": directory.name}, clear=True))
        self.addCleanup(os.umask, os.umask(0o077))

        # 只使用临时合成的签名密钥和身份。
        key = rsa.generate_private_key(65537, 2048)
        Path("key").write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        Path("profile").write_text(
            f"[DEFAULT]\nuser=ocid1.user.oc1..{'a'*60}\ntenancy=ocid1.tenancy.oc1..{'b'*60}\n"
            f"region=us-phoenix-1\nfingerprint={':'.join(['aa']*16)}\nkey_file={Path('key').resolve()}\n")
        cfg = json.loads((ROOT / "config.example.json").read_text())
        cfg["oci"].update(config_file_path=str(Path("profile").resolve()), accept_billing_risk=True,
                          ssh_public_key=key.public_key().public_bytes(
                              serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode())
        Path("config.json").write_text(json.dumps(cfg))
        self.main = runpy.run_path(str(ROOT / "oci_instance_grabber_v3.py"))["main"]
        self.main.__globals__["preflight"] = lambda *_: "phx-AD-1"
        # 在真实 Session.send 入口记录每次调用的重定向限制，保留 SDK 自身的重定向逻辑。
        send = requests.Session.send
        self.redirects = []
        self.default_redirects = requests.models.DEFAULT_REDIRECT_LIMIT

        def observe(session, request, **kwargs):
            self.redirects.append((request.method, session.max_redirects))
            return send(session, request, **kwargs)

        self.enterContext(patch.object(requests.Session, "send", observe))
        self.sleep = self.enterContext(patch("time.sleep"))
        self.enterContext(patch.object(requests.adapters.HTTPAdapter, "send", self.send))
        self.state = Path("grabber-state.json")
        self.posts = []
        self.queries = []
        self.match = False

    def send(self, request, **kwargs):
        self.assertTrue(request.headers.get("authorization"))
        status = 200
        if request.method == "POST":
            body = json.loads(request.body)
            self.posts.append((body, request.headers["opc-retry-token"], os.getenv(RETRIES)))
            status = self.actions.pop(0)
            if status == "header":
                raise HeaderParsingError(["error"], b"x")
            data = {"id": "instance"} if status == 200 else {
                "code": "TooManyRequests" if status == 429 else "InternalError",
                "message": "Out of host capacity." if status == 500 else "other"}
        else:
            self.queries.append(os.getenv(RETRIES))
            if request.url.split("?")[0].endswith("/instances"):
                data = [{"id": "instance", "freeformTags": self.posts[0][0]["freeformTags"]}] if self.match else []
            else:
                data = {"id": "instance", "lifecycleState": "RUNNING"}
        reply = requests.Response()
        reply.request, reply.url, reply.status_code = request, request.url, status
        reply.headers.update({"content-type": "application/json", "retry-after": "200"})
        if status in (307, 308):
            reply.headers["Location"] = request.url + "?redirect=1"
        reply._content = json.dumps(data).encode()
        reply._content_consumed = True
        return reply

    def test_uncertain(self):
        for original in (None, "3"):
            if original:
                os.environ[RETRIES] = original
            for event in (307, 308, "header"):
                with self.subTest(event=event, original=original):
                    self.redirects.clear()
                    self.posts.clear()
                    self.queries.clear()
                    self.match = False
                    self.state.unlink(missing_ok=True)
                    # 若 SDK 自动重发请求，容量响应会诱发第三次跨 FD 提交。
                    self.actions = [event, 500, 200]
                    result = self.main()
                    self.assertEqual(len(self.posts), 1)
                    self.assertEqual(result, 4)
                    self.assertEqual(self.posts[0][2], "0")
                    pending = json.loads(self.state.read_text())
                    self.assertEqual(pending["phase"], "pending")
                    self.assertEqual(pending["task"], self.posts[0][0]["freeformTags"]["grabber_task"])
                    self.assertEqual(self.main(), 4)
                    self.assertEqual(json.loads(self.state.read_text()), pending)
                    self.match = True
                    self.assertEqual(self.main(), 0)
                    self.assertEqual(self.main(), 0)
                    self.assertEqual(len(self.posts), 1)
                    self.assertEqual(self.queries, [original] * 4)
                    self.assertEqual(self.redirects, [("POST", 0)] + [("GET", self.default_redirects)] * 4)
                    self.assertEqual(os.getenv(RETRIES), original)

    def test_rate_then_capacity(self):
        os.environ[RETRIES] = "3"
        self.actions = [429, 500, 200]
        self.assertEqual(self.main(), 0)
        first, second, third = self.posts
        self.assertEqual(first, second)
        self.assertNotEqual(second[1], third[1])
        self.assertEqual([post[0]["faultDomain"] for post in self.posts],
                         ["FAULT-DOMAIN-1", "FAULT-DOMAIN-1", "FAULT-DOMAIN-2"])
        self.assertEqual(self.sleep.call_args_list[0].args, (200,))
        self.assertEqual([post[2] for post in self.posts], ["0"] * 3)
        self.assertEqual(self.queries, ["3"])
        self.assertEqual(self.redirects, [("POST", 0)] * 3 + [("GET", self.default_redirects)])
        self.assertEqual(os.getenv(RETRIES), "3")


if __name__ == "__main__":
    print("OCI SDK", oci.__version__)
    unittest.main()
