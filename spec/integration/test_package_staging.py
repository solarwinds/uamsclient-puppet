"""Exercise the full Puppet class only inside a disposable Linux container."""

import functools
import hashlib
import http.server
import base64
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import pwd
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest


STAGING = Path("/tmp/uams")
SAFE_MARKER = Path("/root/uams-puppet-safe")
ATTACKER_MARKER = Path("/root/uams-puppet-attacker")


class PackageServer(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/cross/"):
            self.send_response(302)
            self.send_header("Location", f"//127.0.0.1:{self.server.cross_port}{self.path.removeprefix('/cross')}")
            self.end_headers()
        elif self.path.startswith("/auth/"):
            expected = "Basic " + base64.b64encode(b"test-user:synthetic-password").decode()
            if self.headers.get("Authorization") != expected:
                self.send_response(401)
                self.end_headers()
                return
            self.path = self.path.removeprefix("/auth")
            super().do_GET()
        elif self.path.startswith("/redirect/"):
            self.send_response(302)
            self.send_header("Location", self.path.removeprefix("/redirect"))
            self.end_headers()
        else:
            super().do_GET()


def run(*args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, **kwargs)


class PackageStagingTests(unittest.TestCase):
    kind = "rpm" if shutil.which("rpmbuild") else "deb"

    @classmethod
    def setUpClass(cls):
        if os.getuid() != 0 or not Path("/.dockerenv").exists():
            raise RuntimeError("Run only in a disposable container")
        if run("id", "-u", "swagent").returncode != 0:
            result = run("useradd", "--system", "--no-create-home", "swagent")
            assert result.returncode == 0, result.stderr
        cls.root = Path(tempfile.mkdtemp(prefix="uams-puppet-test-"))
        cls.root.chmod(0o755)
        cls.web = cls.root / "web"
        cls.web.mkdir()
        for version, marker in [("999.1", SAFE_MARKER), ("999.2", ATTACKER_MARKER)]:
            package = cls.root / version
            config = package / "opt/solarwinds/uamsclient/etc/dynamic_config.yaml"
            config.parent.mkdir(parents=True)
            ctl = package / "opt/solarwinds/uamsclient/sbin/uamsclient-ctl"
            ctl.parent.mkdir(parents=True)
            ctl.write_text(
                "#!/bin/sh\nset -eu\numask 077\n"
                "config=/opt/solarwinds/uamsclient/etc/dynamic_config.yaml\n"
                "case \"$1\" in\n"
                "  set-swo-url) printf 'example.invalid\\n' >> \"$config\" ;;\n"
                "  set-metadata) printf 'provisioner:puppet\\n' >> \"$config\" ;;\n"
                "  set-access-token) printf 'synthetic' > /opt/solarwinds/uamsclient/etc/solarwinds.uamsclient.access-token ;;\n"
                "esac\n"
            )
            ctl.chmod(0o755)
            output = cls.root / f"{version}.{cls.kind}"
            if cls.kind == "deb":
                control = package / "DEBIAN"
                control.mkdir(parents=True)
                (control / "control").write_text(
                    f"Package: uamsclient\nVersion: {version}\nArchitecture: all\n"
                    "Maintainer: Test <test@example.invalid>\nDescription: inert staging fixture\n"
                )
                (control / "postinst").write_text(
                    f"#!/bin/sh\nchown -R swagent:swagent /opt/solarwinds/uamsclient\ntouch {marker}\n"
                )
                (control / "postinst").chmod(0o755)
                result = run("dpkg-deb", "--build", str(package), str(output))
            else:
                spec = package / "uamsclient.spec"
                spec.write_text(
                    f"Name: uamsclient\nVersion: {version}\nRelease: 1\n"
                    "Summary: inert staging fixture\nLicense: MIT\nBuildArch: noarch\n"
                    "%description\nInert staging fixture\n%install\n"
                    f"mkdir -p %{{buildroot}}/opt\ncp -a {package}/opt/solarwinds %{{buildroot}}/opt/\n"
                    "%files\n/opt/solarwinds/uamsclient\n%post\n"
                    f"chown -R swagent:swagent /opt/solarwinds/uamsclient\ntouch {marker}\n"
                )
                result = run(
                    "rpmbuild", "-bb", "--define", f"_topdir {package}/build", str(spec)
                )
                if result.returncode == 0:
                    shutil.copy(
                        next((package / "build/RPMS/noarch").glob("*.rpm")), output
                    )
            assert result.returncode == 0, result.stderr
        cls.safe = (cls.root / f"999.1.{cls.kind}").read_bytes()
        cls.digest = hashlib.sha256(cls.safe).hexdigest()
        handler = functools.partial(PackageServer, directory=str(cls.web))
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        shutil.rmtree(cls.root)

    def setUp(self):
        if self.kind == "deb":
            run("dpkg", "--purge", "uamsclient")
        else:
            run("rpm", "-e", "uamsclient")
        for name in ("dynamic_config.yaml", "solarwinds.uamsclient.access-token"):
            Path("/opt/solarwinds/uamsclient/etc", name).unlink(missing_ok=True)
        self.remove_staging()
        SAFE_MARKER.unlink(missing_ok=True)
        ATTACKER_MARKER.unlink(missing_ok=True)
        (self.web / f"uamsclient.{self.kind}").write_bytes(self.safe)
        (self.web / f"uamsclient.{self.kind}.sha256").write_text(self.digest)

    def tearDown(self):
        self.remove_staging()

    @staticmethod
    def remove_staging():
        if STAGING.is_symlink():
            STAGING.unlink()
        elif STAGING.exists():
            shutil.rmtree(STAGING)

    def plant(self, parent_owner=1002, child_owner=1002):
        STAGING.mkdir(mode=0o755)
        child = STAGING / f"uamsclient.{self.kind}"
        shutil.copy(self.root / f"999.2.{self.kind}", child)
        os.chown(STAGING, parent_owner, parent_owner)
        os.chown(child, child_owner, child_owner)
        if child_owner == 1002:
            result = run(
                "python3",
                "-c",
                f"import os; os.utime('/tmp/uams/uamsclient.{self.kind}', (4102444800, 4102444800))",
                user=1002,
                group=1002,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def apply(self, staging=None, source=None, env=None):
        manifest = self.root / "test.pp"
        content = (
            "class { 'uamsclient':\n"
            "  uams_access_token => 'synthetic-only',\n"
            "  swo_url => 'example.invalid',\n"
            "  dev_container_test => true,\n"
            f"  install_pkg_url => '{source or self.url}',\n"
            f"  uams_local_pkg_path => '{staging or STAGING}',\n"
            "}\n"
        )
        if env and "UAMS_TEST_READY" in env:
            variables = ", ".join(
                repr(f"{key}={env[key]}")
                for key in ("RUBYOPT", "UAMS_TEST_READY", "UAMS_TEST_RELEASE")
            )
            manager = "apt" if self.kind == "deb" else "dnf"
            content += f"Exec <| title == 'install_package_{manager}' |> {{ environment +> [{variables}], }}\n"
            env = env.copy()
            env.pop("RUBYOPT")
        manifest.write_text(content)
        result = run(
            "puppet",
            "apply",
            "--detailed-exitcodes",
            "--modulepath",
            "/opt/testmodules:/etc/puppetlabs/code/modules",
            "--color",
            "false",
            str(manifest),
            env=env,
            timeout=90,
        )
        self.assertFalse(ATTACKER_MARKER.exists(), result.stdout + result.stderr)
        return result

    def assert_success(self, result):
        self.assertIn(result.returncode, (0, 2), result.stdout + result.stderr)
        self.assertTrue(SAFE_MARKER.exists(), result.stdout + result.stderr)

    def assert_failure(self, result, reason):
        output = result.stdout + result.stderr
        self.assertNotIn(result.returncode, (0, 2), output)
        self.assertIn(f"returns: UAMS package installation failed: {reason}", output)

    def test_attacker_owned_future_mtime_package_is_not_installed(self):
        self.plant()
        result = self.apply()
        self.assert_failure(result, "Unsafe staging")
        self.assertEqual(STAGING.stat().st_uid, 1002)

    def test_configuration_and_token_are_owned_by_agent_user(self):
        self.assert_success(self.apply())
        agent = pwd.getpwnam("swagent")
        for name in ("dynamic_config.yaml", "solarwinds.uamsclient.access-token"):
            path = Path("/opt/solarwinds/uamsclient/etc", name)
            with self.subTest(file=name):
                self.assertTrue(path.is_file())
                self.assertEqual(path.stat().st_uid, agent.pw_uid)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                result = run("test", "-r", str(path), user=agent.pw_uid, group=agent.pw_gid)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_attacker_owned_child_in_root_directory_is_not_installed(self):
        self.plant(parent_owner=0)
        self.assert_success(self.apply())

    def test_root_owned_child_in_attacker_directory_is_rejected(self):
        self.plant(child_owner=0)
        result = self.apply()
        self.assert_failure(result, "Unsafe staging")
        self.assertEqual(STAGING.stat().st_uid, 1002)

    def test_parent_symlink_is_rejected_without_changing_target(self):
        before = Path("/root").stat().st_mode
        STAGING.symlink_to("/root")
        result = self.apply()
        self.assert_failure(result, "Unsafe staging")
        self.assertEqual(Path("/root").stat().st_mode, before)

    def test_existing_child_symlink_is_not_used(self):
        STAGING.mkdir()
        target = self.root / f"999.2.{self.kind}"
        before = target.read_bytes()
        (STAGING / f"uamsclient.{self.kind}").symlink_to(target)
        self.assert_success(self.apply())
        self.assertEqual(target.read_bytes(), before)

    def test_missing_or_incorrect_checksum_fails_closed(self):
        for checksum in (None, "0" * 64):
            with self.subTest(checksum=checksum):
                sidecar = self.web / f"uamsclient.{self.kind}.sha256"
                if checksum is None:
                    sidecar.unlink(missing_ok=True)
                else:
                    sidecar.write_text(checksum)
                result = self.apply()
                reason = "Package-source request failed: HTTP 404" if checksum is None else "Package SHA-256 checksum mismatch"
                self.assert_failure(result, reason)
                self.assertFalse(SAFE_MARKER.exists())
                self.assertEqual(list(STAGING.iterdir()), [])

    def test_failed_install_removes_private_staging(self):
        invalid = b"not a package"
        (self.web / f"uamsclient.{self.kind}").write_bytes(invalid)
        (self.web / f"uamsclient.{self.kind}.sha256").write_text(
            hashlib.sha256(invalid).hexdigest()
        )
        result = self.apply()
        self.assert_failure(result, "Package installation failed")
        self.assertEqual(list(STAGING.iterdir()), [])

    def test_first_install_and_repeat_keep_private_staging_clean(self):
        self.assert_success(self.apply())
        self.assertEqual(list(STAGING.iterdir()), [])
        SAFE_MARKER.unlink()
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(SAFE_MARKER.exists(), result.stdout + result.stderr)
        self.assertEqual(list(STAGING.iterdir()), [])

    def test_attacker_owned_ancestor_is_rejected(self):
        parent = self.root / "attacker-parent"
        parent.mkdir()
        os.chown(parent, 1002, 1002)
        base = parent / "root-owned"
        base.mkdir()
        result = self.apply(staging=base)
        self.assert_failure(result, "Unsafe staging")

    def test_custom_root_owned_staging_parent(self):
        base = self.root / "custom"
        self.assert_success(self.apply(staging=base))
        self.assertEqual(list(base.iterdir()), [])

    def test_custom_staging_parent_with_trailing_slash(self):
        base = self.root / "custom"
        self.assert_success(self.apply(staging=f"{base}/"))
        self.assertEqual(list(base.iterdir()), [])

    def test_http_redirects_and_local_file_sources(self):
        local = self.root / "local files #?"
        local.mkdir()
        for filename in (f"uamsclient.{self.kind}", f"uamsclient.{self.kind}.sha256"):
            shutil.copy(self.web / filename, local / filename)
        for source in (f"{self.url}/redirect", self.web.as_uri(), str(local)):
            with self.subTest(source=source):
                if self.kind == "deb":
                    run("dpkg", "--purge", "uamsclient")
                else:
                    run("rpm", "-e", "uamsclient")
                SAFE_MARKER.unlink(missing_ok=True)
                self.assert_success(self.apply(source=source))
                self.assertEqual(list(STAGING.iterdir()), [])

    def test_http_basic_authenticated_source(self):
        source = self.url.replace("http://", "http://test-user:synthetic-password@") + "/auth"
        self.assert_success(self.apply(source=source))
        self.assertEqual(list(STAGING.iterdir()), [])

    def test_source_password_is_not_logged_on_failure(self):
        source = self.url.replace("http://", "http://test-user:incorrect-secret@") + "/auth"
        result = self.apply(source=source)
        self.assertNotIn(result.returncode, (0, 2), result.stdout + result.stderr)
        self.assertNotIn("incorrect-secret", result.stdout + result.stderr)

    def test_puppet_configured_http_proxy(self):
        received = []

        class ProxyServer(PackageServer):
            def do_GET(self):
                received.append(self.path)
                expected = "Basic " + base64.b64encode(b"proxy-user:proxy-password").decode()
                if self.headers.get("Proxy-Authorization") != expected:
                    self.send_response(407)
                    self.end_headers()
                    return
                self.path = self.path.removeprefix("http://mirror.invalid")
                super().do_GET()

        handler = functools.partial(ProxyServer, directory=str(self.web))
        proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        config_result = run("puppet", "config", "print", "config", "--section", "agent")
        self.assertEqual(config_result.returncode, 0, config_result.stderr)
        config = Path(config_result.stdout.strip())
        original = config.read_bytes() if config.exists() else None
        config.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        for key in ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY"):
            env.pop(key, None)
        try:
            config.write_text(
                f"[agent]\nhttp_proxy_host = 127.0.0.1\nhttp_proxy_port = {proxy.server_port}\n"
                "http_proxy_user = proxy-user\nhttp_proxy_password = proxy-password\nno_proxy = 127.0.0.1\n"
            )
            self.assert_success(self.apply(source="http://mirror.invalid", env=env))
            self.assertEqual(received, [
                f"http://mirror.invalid/uamsclient.{self.kind}.sha256",
                f"http://mirror.invalid/uamsclient.{self.kind}",
            ])
            if self.kind == "deb":
                run("dpkg", "--purge", "uamsclient")
            else:
                run("rpm", "-e", "uamsclient")
            SAFE_MARKER.unlink()
            self.assert_success(self.apply(env=env))
            self.assertEqual(len(received), 2)
        finally:
            if original is None:
                config.unlink(missing_ok=True)
            else:
                config.write_bytes(original)
            proxy.shutdown()
            proxy.server_close()
            thread.join()

    def test_redirect_to_another_origin_does_not_send_source_credentials(self):
        received = []

        class CaptureServer(PackageServer):
            def do_GET(self):
                received.append(self.headers.get("Authorization"))
                super().do_GET()

        handler = functools.partial(CaptureServer, directory=str(self.web))
        target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=target.serve_forever, daemon=True)
        thread.start()
        self.server.cross_port = target.server_port
        source = self.url.replace("http://", "http://test-user:synthetic-password@") + "/cross"
        try:
            self.assert_success(self.apply(source=source))
            self.assertEqual(received, [None, None])
        finally:
            target.shutdown()
            target.server_close()
            thread.join()

    def test_ipv6_http_mirror(self):
        class IPv6Server(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6

        handler = functools.partial(PackageServer, directory=str(self.web))
        server = IPv6Server(('::1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.assert_success(self.apply(source=f'http://[::1]:{server.server_port}'))
            self.assertEqual(list(STAGING.iterdir()), [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_https_requires_a_trusted_certificate(self):
        cert = self.root / "test-ca.pem"
        key = self.root / "test-key.pem"
        generated = run(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        )
        self.assertEqual(generated.returncode, 0, generated.stderr)
        handler = functools.partial(PackageServer, directory=str(self.web))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        source = f"https://127.0.0.1:{server.server_port}"
        try:
            result = self.apply(source=source)
            self.assertNotIn(result.returncode, (0, 2), result.stdout + result.stderr)
            self.assertIn("certificate verify failed", result.stdout + result.stderr)
            self.assertFalse(SAFE_MARKER.exists())
            self.assertEqual(list(STAGING.iterdir()), [])

            config_result = run("puppet", "config", "print", "config", "--section", "agent")
            self.assertEqual(config_result.returncode, 0, config_result.stderr)
            config = Path(config_result.stdout.strip())
            original = config.read_bytes() if config.exists() else None
            config.parent.mkdir(parents=True, exist_ok=True)
            try:
                config.write_text(f"[agent]\nssl_trust_store = {cert}\n")
                self.assert_success(self.apply(source=source))
            finally:
                if original is None:
                    config.unlink(missing_ok=True)
                else:
                    config.write_bytes(original)

            if self.kind == "deb":
                run("dpkg", "--purge", "uamsclient")
            else:
                run("rpm", "-e", "uamsclient")
            SAFE_MARKER.unlink()
            env = os.environ.copy()
            env["SSL_CERT_FILE"] = str(cert)
            self.assert_success(self.apply(source=source, env=env))
            self.assertEqual(list(STAGING.iterdir()), [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_writable_nonsticky_staging_parent_is_rejected(self):
        STAGING.mkdir()
        STAGING.chmod(0o777)
        result = self.apply()
        self.assertNotIn(result.returncode, (0, 2), result.stdout + result.stderr)
        self.assertIn("Unsafe staging", result.stdout + result.stderr)
        self.assertEqual(STAGING.stat().st_mode & 0o7777, 0o777)

    def test_root_owned_sticky_staging_parent_is_allowed(self):
        STAGING.mkdir()
        STAGING.chmod(0o1777)
        self.assert_success(self.apply())
        self.assertEqual(STAGING.stat().st_mode & 0o7777, 0o1777)
        self.assertEqual(list(STAGING.iterdir()), [])

    def test_group_writable_nonsticky_staging_parent_is_rejected(self):
        STAGING.mkdir()
        STAGING.chmod(0o775)
        result = self.apply()
        self.assertNotIn(result.returncode, (0, 2), result.stdout + result.stderr)
        self.assertIn("Unsafe staging", result.stdout + result.stderr)
        self.assertEqual(STAGING.stat().st_mode & 0o7777, 0o775)

    def test_swap_after_hash_before_install_is_denied(self):
        STAGING.mkdir(mode=0o755)
        STAGING.chmod(0o755)
        attacker = self.root / "attacker"
        attacker.mkdir(mode=0o700)
        os.chown(attacker, 1002, 1002)
        replacement = attacker / f"uamsclient.{self.kind}"
        shutil.copy(self.root / f"999.2.{self.kind}", replacement)
        os.chown(replacement, 1002, 1002)
        control = attacker / "control"
        command = "import os,sys; os.replace(sys.argv[1], sys.argv[2])"
        result = run(
            "python3",
            "-c",
            command,
            str(replacement),
            str(control),
            user=1002,
            group=1002,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        os.rename(control, replacement)

        hook = self.root / "digest_barrier.rb"
        hook.write_text(
            """require 'digest'\nrequire 'timeout'\nclass << Digest::SHA256\n  alias_method :original_file, :file\n  def file(path, *args)\n    result = original_file(path, *args)\n    if path.include?('/package-') && File.basename(path).start_with?('uamsclient.')\n      File.write(ENV.fetch('UAMS_TEST_READY'), 'ready')\n      Timeout.timeout(15) { sleep 0.01 until File.exist?(ENV.fetch('UAMS_TEST_RELEASE')) }\n    end\n    result\n  end\nend\n"""
        )
        ready, release = self.root / "ready", self.root / "release"
        env = os.environ.copy()
        env.update(
            {
                "RUBYOPT": f"-r{hook}",
                "UAMS_TEST_READY": str(ready),
                "UAMS_TEST_RELEASE": str(release),
            }
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.apply, env=env)
            try:
                deadline = time.monotonic() + 15
                while (
                    not ready.exists()
                    and time.monotonic() < deadline
                    and not future.done()
                ):
                    time.sleep(0.01)
                self.assertTrue(
                    ready.exists(), "download and hash did not reach the test barrier"
                )
                stages = list(STAGING.glob("package-*"))
                self.assertEqual(len(stages), 1)
                package = stages[0] / f"uamsclient.{self.kind}"
                self.assertEqual(
                    hashlib.sha256(package.read_bytes()).hexdigest(), self.digest
                )
                result = run(
                    "python3",
                    "-c",
                    command,
                    str(replacement),
                    str(package),
                    user=1002,
                    group=1002,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            finally:
                release.write_text("continue")
            self.assert_success(future.result(timeout=30))
        self.assertEqual(list(STAGING.iterdir()), [])

    if kind == "rpm":
        def test_yum_and_rpm_branches_are_safe_and_idempotent(self):
            facts = self.root / "custom-facts"
            facts.mkdir()
            env = os.environ.copy()
            env["FACTERLIB"] = str(facts)
            for os_name, manager in (("Rocky", "yum"), ("SLES", "rpm")):
                with self.subTest(manager=manager):
                    run("rpm", "-e", "uamsclient")
                    self.remove_staging()
                    SAFE_MARKER.unlink(missing_ok=True)
                    (facts / "os_override.rb").write_text(
                        "Facter.add(:os) do\n  has_weight 999\n"
                        f"  setcode {{ {{ 'name' => '{os_name}', 'family' => 'RedHat', "
                        "'release' => { 'major' => '9', 'full' => '9' } } }\nend\n"
                    )
                    self.plant()
                    rejected = self.apply(env=env)
                    self.assertNotIn(rejected.returncode, (0, 2), rejected.stdout + rejected.stderr)
                    self.assertIn("Unsafe staging", rejected.stdout + rejected.stderr)
                    self.remove_staging()
                    installed = self.apply(env=env)
                    self.assert_success(installed)
                    self.assertIn(f"Exec[install_package_{manager}]", installed.stdout + installed.stderr)
                    self.assertEqual(list(STAGING.iterdir()), [])
                    SAFE_MARKER.unlink()
                    repeated = self.apply(env=env)
                    self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
                    self.assertFalse(SAFE_MARKER.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
