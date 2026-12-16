"""仅供隔离进程运行，所有 SDK、HTTP 调用均由桩代替。"""

import contextlib
import io
import json
import os
import runpy
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch


def offline(event, args):
    if event.startswith("socket."):
        raise AssertionError("禁止联网")


ROOT = Path(__file__).resolve().parent


class ServiceError(Exception):
    def __init__(self, status, message="SECRET", headers=None):
        self.status, self.message, self.headers = status, message, headers or {}
        self.code = "ServiceError"


def response(data, page=None):
    return Obj(data=data, next_page=page)


class Grabber(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)
        self.enterContext(patch.dict(os.environ, HOME=temp.name))
        self.addCleanup(os.umask, os.umask(0o077))
        self.addCleanup(signal.signal, signal.SIGALRM, signal.getsignal(signal.SIGALRM))
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))
        self.client = api = Mock()
        api.list_region_subscriptions.return_value = response([Obj(region_name="home", is_home_region=True)])
        api.list_availability_domains.return_value = response([Obj(name="region-AD-1")])
        api.get_subnet.return_value = response(Obj(lifecycle_state="AVAILABLE", availability_domain=None,
                                                   prohibit_public_ip_on_vnic=False))
        api.get_image.return_value = response(Obj(lifecycle_state="AVAILABLE", size_in_mbs=48000, id="image"))
        api.list_shapes.return_value = response([Obj(shape="VM.Standard.A1.Flex")])
        api.get_resource_availability.return_value = response(Obj(available=12))
        api.list_instances.return_value = response([])
        api.list_volumes.return_value = api.list_boot_volumes.return_value = response([])
        api.launch_instance.return_value = response(Obj(id="instance"))
        api.get_instance.return_value = response(Obj(id="instance", lifecycle_state="RUNNING"))
        sdk = Mock()
        sdk.config.from_file.return_value = dict(key_file="key", tenancy="tenant", region="home")
        sdk.exceptions.ServiceError = ServiceError
        sdk.exceptions.ConnectTimeout = TimeoutError
        sdk.util.to_dict = lambda x: x
        for client in (sdk.identity.IdentityClient, sdk.core.ComputeClient, sdk.core.VirtualNetworkClient,
                       sdk.core.BlockstorageClient, sdk.limits.LimitsClient):
            client.return_value = api
        sdk.core.models = Obj(**{name: dict for name in (
            "LaunchInstanceDetails", "LaunchInstanceShapeConfigDetails",
            "InstanceSourceViaImageDetails", "CreateVnicDetails")})
        self.http = Obj(post=Mock(), Timeout=TimeoutError)
        modules = {"oci": sdk, "requests": self.http,
                   "cryptography.hazmat.primitives.serialization": Obj(load_ssh_public_key=Mock())}
        with patch.dict(sys.modules, modules):
            self.main = runpy.run_path(str(ROOT / "oci_instance_grabber_v3.py"))["main"]
        self.sleep = self.enterContext(patch("time.sleep"))
        self.cfg = json.loads((ROOT / "config.example.json").read_text())
        self.conf = self.cfg["oci"]
        self.conf.update(config_file_path="profile", accept_billing_risk=True, user_data="SECRET")
        self.cfg["telegram"].update(enabled=True, bot_token="SECRET")
        for path in ("profile", "key"):
            Path(path).touch()
        self.state = Path("grabber-state.json")

    def invoke(self, dry=False):
        Path("config.json").write_text(json.dumps(self.cfg))
        result = self.main(dry)
        self.assertNotIn("SECRET", self.output.getvalue())
        if self.state.exists():
            self.assertNotIn("SECRET", self.state.read_text())
        return result

    def test_dry_and_cost(self):
        self.conf.pop("accept_billing_risk")
        self.assertEqual(self.invoke(True), 0)
        self.assertEqual(self.invoke(), 2)
        self.assertFalse(self.state.exists())
        self.client.launch_instance.assert_not_called()
        self.http.post.assert_not_called()

    def test_network_and_ad(self):
        self.conf["availability_domain"] = "AD-9"
        self.assertEqual(self.invoke(), 2)
        self.conf.update(availability_domain="AD-1", assign_public_ip=True)
        self.client.get_subnet.return_value.data.prohibit_public_ip_on_vnic = True
        self.assertEqual(self.invoke(), 2)
        self.client.launch_instance.assert_not_called()

    def test_budget_pages(self):
        self.client.list_boot_volumes.side_effect = [
            response([], "next"), response([Obj(size_in_gbs=151, lifecycle_state="AVAILABLE")])]
        self.assertEqual(self.invoke(), 2)
        self.client.launch_instance.assert_not_called()

    def test_existing_stopped(self):
        self.client.list_instances.return_value = response([Obj(
            display_name="existing", freeform_tags={}, shape=self.conf["shape"],
            shape_config=Obj(ocpus=2, memory_in_gbs=12), lifecycle_state="STOPPED")])
        self.assertEqual(self.invoke(), 2)
        self.client.launch_instance.assert_not_called()

    def test_limit_image_home(self):
        self.client.get_resource_availability.return_value.data.available = 0
        self.assertEqual(self.invoke(), 2)
        self.client.list_shapes.return_value = response([])
        self.assertEqual(self.invoke(), 2)
        self.client.list_region_subscriptions.return_value = response([])
        self.assertEqual(self.invoke(), 2)
        self.client.launch_instance.assert_not_called()

    def test_recovery_after_crash(self):
        def crash(*args, **kwargs):
            self.assertEqual(json.loads(self.state.read_text())["phase"], "pending")
            raise KeyboardInterrupt
        self.client.launch_instance.side_effect = crash
        self.assertEqual(self.invoke(), 130)
        self.conf["memory_in_gbs"] = 9
        self.assertEqual(self.invoke(), 4)
        self.client.list_instances.return_value = self.match()
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.invoke(), 0)
        self.client.launch_instance.assert_called_once()
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def match(self):
        task = json.loads(self.state.read_text())["task"]
        return response([Obj(id="instance", freeform_tags={"grabber_task": task})])

    def test_timeout_accepted(self):
        def timeout(*args, **kwargs):
            self.client.list_instances.return_value = self.match()
            raise TimeoutError("SECRET")
        self.client.launch_instance.side_effect = timeout
        self.client.get_instance.side_effect = [
            response(Obj(id="instance", lifecycle_state="PROVISIONING")), self.client.get_instance.return_value]
        self.http.post.side_effect = RuntimeError("SECRET")
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.invoke(), 0)
        self.http.post.assert_called_once()
        self.client.get_instance.assert_called_with("instance")
        self.sleep.assert_called_once_with(15)
        self.client.launch_instance.assert_called_once()

    def test_invalid_telegram_does_not_change_success(self):
        for settings in (None, ["SECRET"], "SECRET", {"enabled": True}):
            with self.subTest(settings_type=type(settings).__name__):
                self.cfg["telegram"] = settings
                self.state.unlink(missing_ok=True)
                self.client.launch_instance.reset_mock()
                result = self.invoke()
                self.assertEqual(json.loads(self.state.read_text())["phase"], "done")
                self.assertEqual(result, 0)
                self.assertEqual(self.invoke(), 0)
                self.client.launch_instance.assert_called_once()
                self.http.post.assert_not_called()

    def test_unknown(self):
        self.client.launch_instance.side_effect = ServiceError(503)
        self.assertEqual(self.invoke(), 4)
        self.assertEqual(self.invoke(), 4)
        self.client.launch_instance.assert_called_once()
        self.http.post.assert_not_called()

    def test_rate_and_capacity(self):
        self.client.launch_instance.side_effect = [
            ServiceError(429, headers={"Retry-After": "180"}), ServiceError(500, "Out of host capacity."),
            self.client.launch_instance.return_value]
        self.assertEqual(self.invoke(), 0)
        first, second, third = self.client.launch_instance.call_args_list
        self.assertEqual(first.kwargs["opc_retry_token"], second.kwargs["opc_retry_token"])
        self.assertNotEqual(second.kwargs["opc_retry_token"], third.kwargs["opc_retry_token"])
        self.assertEqual(first.args, second.args)
        self.assertEqual(third.args[0]["fault_domain"], "FAULT-DOMAIN-2")
        self.assertEqual(self.sleep.call_args_list[0].args, (180,))

    def test_expired_token_after_429(self):
        self.client.launch_instance.side_effect = [ServiceError(429), self.client.launch_instance.return_value]
        with patch("time.monotonic", side_effect=[0, 86401]):
            self.assertEqual(self.invoke(), 0)
        first, second = self.client.launch_instance.call_args_list
        self.assertNotEqual(first.kwargs["opc_retry_token"], second.kwargs["opc_retry_token"])

    def test_capacity_restart(self):
        self.client.launch_instance.side_effect = [
            ServiceError(500, "Out of capacity"), self.client.launch_instance.return_value]
        self.sleep.side_effect = KeyboardInterrupt
        self.assertEqual(self.invoke(), 130)
        self.sleep.side_effect = None
        self.assertEqual(self.invoke(), 0)
        self.assertGreater(self.sleep.call_args.args[0], 85)
        self.assertEqual(self.client.launch_instance.call_args.args[0]["fault_domain"], "FAULT-DOMAIN-2")

    def test_write_failure(self):
        with patch("os.replace", side_effect=OSError("SECRET")):
            self.assertEqual(self.invoke(), 2)
        self.client.launch_instance.assert_not_called()

    def test_accepted_write_failure(self):
        replace = os.replace
        def fail_accepted(src, dst):
            if json.loads(src.read_text())["phase"] == "accepted":
                raise OSError("SECRET")
            replace(src, dst)
        with patch("os.replace", side_effect=fail_accepted):
            self.assertEqual(self.invoke(), 4)
        self.assertEqual(self.invoke(), 4)
        self.client.launch_instance.assert_called_once()

    def test_permanent(self):
        self.client.launch_instance.side_effect = ServiceError(401)
        self.assertEqual(self.invoke(), 2)
        self.client.launch_instance.assert_called_once()
        self.sleep.assert_not_called()

    def test_private_key_and_permissions(self):
        self.conf["ssh_public_key"] = "-----BEGIN OPENSSH PRIVATE KEY-----SECRET"
        self.assertEqual(self.invoke(), 2)
        Path("key").chmod(0o644)
        self.assertEqual(self.invoke(), 2)
        self.client.launch_instance.assert_not_called()

    def test_deadline_and_resume(self):
        self.cfg["retry"]["max_duration_hours"] = .00001
        self.client.get_instance.side_effect = lambda *_: signal.pause()
        self.assertEqual(self.invoke(), 3)
        self.http.post.assert_not_called()
        self.client.get_instance.side_effect = None
        self.assertEqual(self.invoke(), 0)
        self.client.launch_instance.assert_called_once()

    def test_busy(self):
        # 用独立进程持有同目录的锁，避免仅验证进程内互斥。
        lock = """import os, fcntl
fd = os.open(".", os.O_RDONLY)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
input()
"""
        with subprocess.Popen([sys.executable, "-ISB", "-c", lock], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as other:
            try:
                self.assertEqual(other.stdout.readline().strip(), "locked")
                self.assertEqual(self.invoke(), 5)
            finally:
                other.communicate("\n", timeout=5)
        self.client.launch_instance.assert_not_called()

    def test_legacy_and_corrupt(self):
        self.state.write_text("null")
        self.assertNotEqual(self.invoke(), 0)
        self.state.unlink()
        Path("instance_details.json").touch()
        self.assertEqual(self.invoke(), 4)
        self.client.launch_instance.assert_not_called()


if __name__ == "__main__":
    sys.addaudithook(offline)
    unittest.main()
