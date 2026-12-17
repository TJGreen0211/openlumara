"""
SSRF / DNS-rebinding tests for modules/http/module.py.

Uses a fake `core` (no app bootstrap). No real network: DNS is faked by patching
socket.getaddrinfo for the test hostnames (IP literals still resolve for real,
which never touches the network), and sockets are faked by patching the
create_connection the guarded urllib3 connection uses. Redirect tests replace
the guarded adapter's send() with canned responses.

Run:  venv\\Scripts\\python tests\\test_http_ssrf.py
"""
import asyncio
import io
import os
import socket
import sys
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

LOGS = []

# ---- fake core ----------------------------------------------------------------
core = types.ModuleType("core")
core.log = lambda category, msg: LOGS.append((category, msg))
core_module = types.ModuleType("core.module")


class _Config(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class Module:
    settings = {}

    def __init__(self, config=None):
        self.name = type(self).__name__.lower()
        self.disabled_tools = []
        merged = {k: v["default"] for k, v in self.settings.items()}
        merged.update(config or {})
        self.config = _Config(merged)

    def log(self, category, message):
        LOGS.append((category, message))

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}


def _tool(func=None, bypass_timeout=False, approval=False, reason=""):
    """stand-in for core.module.tool (@core.module.tool marks AI tools)"""
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


core_module.Module = Module
core_module.tool = _tool
core.module = core_module
core.config = types.ModuleType("core.config")
core.config.get = lambda *path, default=None: default
sys.modules["core.config"] = core.config
sys.modules["core"] = core
sys.modules["core.module"] = core_module

import requests  # noqa: E402
from requests.structures import CaseInsensitiveDict  # noqa: E402

def _load_module(name):
    """modules/<name>/module.py as `modules.<name>`. the real loader (core/modules.py) resolves
    that import to the folder's entry file; the fake core above doesn't install it"""
    import importlib.util
    import modules as modules_pkg
    path = os.path.join(ROOT, "modules", name, "module.py")
    spec = importlib.util.spec_from_file_location(
        f"modules.{name}", path, submodule_search_locations=[os.path.dirname(path)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"modules.{name}"] = mod
    setattr(modules_pkg, name, mod)
    spec.loader.exec_module(mod)
    return mod


http = _load_module("http")

PUBLIC_IP = "93.184.216.34"
_real_getaddrinfo = socket.getaddrinfo


def addrinfo(ip, port):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port or 0, 0, 0) if family == socket.AF_INET6 else (ip, port or 0)
    return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]


class FakeDNS:
    """getaddrinfo stand-in: answers for the given hostnames (a list of answers is
    served one per call, the last one repeating), everything else resolves for real."""

    def __init__(self, answers):
        self.answers = {h.lower(): (a if isinstance(a, list) else [a]) for h, a in answers.items()}
        self.calls = []

    def __call__(self, host, port, *args, **kwargs):
        key = str(host).lower()
        if key in self.answers:
            self.calls.append(key)
            queue = self.answers[key]
            ip = queue.pop(0) if len(queue) > 1 else queue[0]
            return addrinfo(ip, port)
        return _real_getaddrinfo(host, port, *args, **kwargs)


def make_http(**config):
    module = http.Http({"censor_public_ip": False, "https_only": False, **config})
    asyncio.run(module.on_ready())
    return module


def canned(status, url, headers=None, body=b""):
    resp = requests.Response()
    resp.status_code = status
    resp.reason = "OK" if status < 300 else "Redirect"
    resp.headers = CaseInsensitiveDict(headers or {})
    resp.raw = io.BytesIO(body)
    resp.url = url
    resp.encoding = "utf-8"
    return resp


class Network:
    """Patches DNS + socket creation; records where the guard tried to connect."""

    def __init__(self, answers):
        self.dns = FakeDNS(answers)
        self.connects = []

    def _connect(self, address, *args, **kwargs):
        self.connects.append(address)
        raise OSError("no network in tests")

    def __enter__(self):
        self._patches = [
            mock.patch.object(http.socket, "getaddrinfo", self.dns),
            mock.patch.object(http.urllib3_connection, "create_connection", self._connect),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


class Redirects:
    """Replaces GuardedAdapter.send with a scripted list of responses and records the requests."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def _send(self, adapter, request, **kwargs):
        self.requests.append(request)
        resp = self.responses.pop(0)
        resp.request = request
        return resp

    def __enter__(self):
        self._patch = mock.patch.object(http.GuardedAdapter, "send", autospec=True, side_effect=self._send)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()


class IpBlockTests(unittest.TestCase):
    def test_blocked_addresses(self):
        for ip in ("127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
                   "0.0.0.0", "224.0.0.1", "240.0.0.1", "255.255.255.255", "::", "::1", "fe80::1", "fd00::1",
                   "fc00::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::127.0.0.1",
                   "64:ff9b::7f00:1", "2002:7f00:1::", "2002:a9fe:a9fe::",
                   "2001:0:4136:e378:8000:63bf:80ff:fffe", "not-an-ip"):
            self.assertTrue(http._ip_is_blocked(ip), ip)

    def test_public_addresses(self):
        for ip in ("8.8.8.8", PUBLIC_IP, "2606:4700::1111", "2002:808:808::"):
            self.assertFalse(http._ip_is_blocked(ip), ip)

    def test_noncanonical_numeric_hosts(self):
        for host in ("2130706433", "0x7f.1", "0177.0.0.1", "127.1", "0x7f000001", "010.0.0.1"):
            self.assertTrue(http._is_noncanonical_ip_host(host), host)
        for host in ("127.0.0.1", "8.8.8.8", "example.com", "1.example.com", "123abc.com"):
            self.assertFalse(http._is_noncanonical_ip_host(host), host)


class ConnectionGuardTests(unittest.TestCase):
    def setUp(self):
        self.http = make_http()

    def test_rebinding_never_connects_to_loopback(self):
        # first lookup (the policy pre-check) is public, the second (the connect) is loopback
        with Network({"rebind.test": [PUBLIC_IP, "127.0.0.1"]}) as net:
            result = asyncio.run(self.http.get("http://rebind.test/"))
        self.assertEqual(result, {"status": "error", "content": "URL blocked by security policy"})
        self.assertEqual(net.dns.calls, ["rebind.test", "rebind.test"])
        self.assertEqual(net.connects, [])

    def test_rebinding_to_metadata_address(self):
        with Network({"rebind.test": [PUBLIC_IP, "169.254.169.254"]}) as net:
            result = asyncio.run(self.http.get("http://rebind.test/latest/meta-data/"))
        self.assertEqual(result["status"], "error")
        self.assertEqual(net.connects, [])

    def test_guarded_session_alone_refuses_blocked_resolution(self):
        with Network({"rebind.test": "10.0.0.5"}) as net:
            with self.assertRaises(http.BlockedAddressError):
                http.guarded_session().get("https://rebind.test/", timeout=5)
        self.assertEqual(net.connects, [])

    def test_connects_to_the_validated_ip(self):
        with Network({"public.test": PUBLIC_IP}) as net:
            result = asyncio.run(self.http.get("http://public.test:8080/x"))
        self.assertEqual(result, {"status": "error", "content": "Connection error"})
        self.assertEqual(net.connects, [(PUBLIC_IP, 8080)])

    def test_environment_proxy_is_ignored(self):
        env = {"HTTP_PROXY": "http://127.0.0.1:8888", "HTTPS_PROXY": "http://127.0.0.1:8888", "NO_PROXY": ""}
        with mock.patch.dict(os.environ, env), Network({"public.test": PUBLIC_IP}) as net:
            asyncio.run(self.http.get("http://public.test/"))
        self.assertEqual(net.connects, [(PUBLIC_IP, 80)])

    def test_integer_encoded_loopback_refused(self):
        # emulate a glibc-style resolver that turns numeric hosts into 127.0.0.1
        hosts = {"2130706433": "127.0.0.1", "0x7f.1": "127.0.0.1", "0177.0.0.1": "127.0.0.1"}
        for host in hosts:
            with Network(hosts) as net:
                result = asyncio.run(self.http.get(f"http://{host}/"))
            self.assertEqual(result["status"], "error", host)
            self.assertEqual(net.connects, [], host)
        # and the connection guard alone refuses it too
        with Network(hosts) as net:
            with self.assertRaises(http.BlockedAddressError):
                http.guarded_session().get("http://2130706433/", timeout=5)
        self.assertEqual(net.connects, [])

    def test_ipv4_mapped_ipv6_loopback_refused(self):
        for url in ("http://[::ffff:127.0.0.1]/", "http://[::ffff:7f00:1]:8080/", "http://[::1]/"):
            with Network({}) as net:
                result = asyncio.run(self.http.get(url))
            self.assertEqual(result, {"status": "error", "content": "URL blocked by security policy"}, url)
            self.assertEqual(net.connects, [], url)
        with Network({}) as net:
            with self.assertRaises(http.BlockedAddressError):
                http.guarded_session().get("http://[::ffff:127.0.0.1]/", timeout=5)
        self.assertEqual(net.connects, [])


class RedirectTests(unittest.TestCase):
    def setUp(self):
        self.http = make_http()
        self.dns = {"public.test": PUBLIC_IP, "other.test": "198.41.0.4", "evil.test": "10.0.0.5"}

    def test_redirect_to_private_ip_refused(self):
        for target in ("http://127.0.0.1/admin", "http://evil.test/", "http://169.254.169.254/latest/"):
            with Network(self.dns), Redirects([canned(302, "http://public.test/", {"Location": target})]) as r:
                result = asyncio.run(self.http.get("http://public.test/"))
            self.assertEqual(result, {"status": "error", "content": "URL blocked by security policy"}, target)
            self.assertEqual(len(r.requests), 1, target)

    def test_cross_origin_redirect_strips_credentials(self):
        headers = {"Authorization": "Bearer s3cret", "Cookie": "sid=1", "X-Api-Key": "k", "X-Trace": "keep"}
        responses = [
            canned(302, "http://public.test/", {"Location": "/same-origin"}),
            canned(302, "http://public.test/same-origin", {"Location": "http://other.test/"}),
            canned(200, "http://other.test/", {"Content-Type": "text/plain"}, b"ok"),
        ]
        with Network(self.dns), Redirects(responses) as r:
            result = asyncio.run(self.http.get("http://public.test/", headers=headers))
        self.assertEqual(result["status"], "success")
        same, cross = r.requests[1].headers, r.requests[2].headers
        self.assertEqual(same.get("Authorization"), "Bearer s3cret")
        self.assertEqual(same.get("Cookie"), "sid=1")
        for name in ("Authorization", "Cookie", "X-Api-Key"):
            self.assertNotIn(name, cross)
        self.assertEqual(cross.get("X-Trace"), "keep")

    def test_303_after_post_becomes_get_without_body(self):
        responses = [
            canned(303, "http://public.test/form", {"Location": "/done"}),
            canned(200, "http://public.test/done", {"Content-Type": "text/plain"}, b"ok"),
        ]
        with Network(self.dns), Redirects(responses) as r:
            asyncio.run(self.http.post("http://public.test/form", json={"a": 1}))
        self.assertEqual(r.requests[0].method, "POST")
        self.assertEqual(r.requests[1].method, "GET")
        self.assertIsNone(r.requests[1].body)
        self.assertNotIn("Content-Type", r.requests[1].headers)

    def test_307_keeps_method_and_body(self):
        responses = [
            canned(307, "http://public.test/form", {"Location": "/again"}),
            canned(200, "http://public.test/again", {"Content-Type": "text/plain"}, b"ok"),
        ]
        with Network(self.dns), Redirects(responses) as r:
            asyncio.run(self.http.post("http://public.test/form", data={"a": "1"}))
        self.assertEqual(r.requests[1].method, "POST")
        self.assertEqual(r.requests[1].body, "a=1")

    def test_query_params_not_reappended_on_redirect(self):
        responses = [
            canned(302, "http://public.test/search?q=x", {"Location": "/results?q=x"}),
            canned(200, "http://public.test/results?q=x", {"Content-Type": "text/plain"}, b"ok"),
        ]
        with Network(self.dns), Redirects(responses) as r:
            asyncio.run(self.http.get("http://public.test/search", params={"q": "x"}))
        self.assertEqual(r.requests[1].url, "http://public.test/results?q=x")


if __name__ == "__main__":
    unittest.main()
