"""APT install-by-name: repository builder, source installer, and installed payload.

Covers the operator flow ``vortex desktop deb`` -> ``vortex desktop repo`` ->
``install-repo.sh`` -> ``sudo apt install linux-vortex-terminal``, including
the upgrade rule (a repo carrying several versions resolves to the newest)
and the installed-layout smoke test (the extracted .deb must boot and serve).
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import http.server
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from backend.debbuild import PACKAGE, build_deb, build_repo, deb_status
from backend.vortex_backend import APP_VERSION

ROOT = Path(__file__).resolve().parent.parent
MAKE_REPO = ROOT / "packaging" / "deb" / "make-repo.sh"
INSTALL_REPO = ROOT / "packaging" / "deb" / "install-repo.sh"
BUILD_SH = ROOT / "packaging" / "deb" / "build.sh"
HOMEPAGE = "https://github.com/mrtc-solutions/linux-vortex-terminal"
FAKE_ARMOR = (
    "-----BEGIN PGP PUBLIC KEY BLOCK-----\n"
    "Comment: test fixture, not a real key\n"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
    "-----END PGP PUBLIC KEY BLOCK-----\n"
)


def _run(*args: str, env: dict | None = None, timeout: int = 120, cwd: str | Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, check=False, env=env, timeout=timeout, cwd=cwd)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _contained_env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    data = home / "data"
    env["VORTEX_DATA_DIR"] = str(data)
    env["VORTEX_CONFIG_DIR"] = str(home / "config")
    env["VORTEX_RUNTIME_DIR"] = str(home / "runtime")
    env["HOME"] = str(home)
    env["XDG_DATA_HOME"] = str(home / ".local" / "share")
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_CACHE_HOME"] = str(home / ".cache")
    for leaked in ("VORTEX_SIDECAR_TOKEN", "VORTEX_HOST", "VORTEX_PORT", "VORTEX_GPG_KEY", "VORTEX_DPKG_DEB"):
        env.pop(leaked, None)
    return env


def _parse_packages(path: Path) -> list[dict[str, str]]:
    stanzas = []
    for chunk in path.read_text(encoding="utf-8").split("\n\n"):
        fields: dict[str, str] = {}
        for line in chunk.splitlines():
            if line and not line.startswith((" ", "\t")) and ":" in line:
                key, _, value = line.partition(":")
                fields[key.strip()] = value.strip()
        if fields:
            stanzas.append(fields)
    return stanzas


def _parse_release_sha256(release: Path) -> dict[str, tuple[str, int]]:
    hashed: dict[str, tuple[str, int]] = {}
    in_sha256 = False
    for line in release.read_text(encoding="utf-8").splitlines():
        if line == "SHA256:":
            in_sha256 = True
            continue
        if in_sha256:
            parts = line.split()
            if len(parts) != 3 or len(parts[0]) != 64:
                in_sha256 = False
                continue
            hashed[parts[2]] = (parts[0], int(parts[1]))
    return hashed


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _write_gpg_stub(directory: Path, *, fail: bool = False, log: Path | None = None) -> Path:
    """Test double for gpg: emulates the clearsign/detach-sign/export interface.

    Self-contained (key text and log path are embedded) because the backend
    runs builders with a minimal environment. Only gpg's internal
    cryptography stays trusted (correctly so); every byte of our signing
    plumbing — argument passing, file placement, key export validation,
    failure propagation — runs for real through VORTEX_GPG.
    """
    import sys as _sys

    body = (
        "import os, sys\n"
        f"LOG = {str(log) if log else None!r}\n"
        f"KEY = {FAKE_ARMOR!r}\n"
        f"FAIL = {bool(fail)!r}\n"
        "if LOG:\n"
        '    open(LOG, "a", encoding="utf-8").write(" ".join(sys.argv[1:]) + "\\n")\n'
        "if FAIL or os.environ.get('VORTEX_GPG_STUB_FAIL'):\n"
        "    sys.exit(1)\n"
        "args = sys.argv[1:]\n"
        "if '--export' in args:\n"
        "    sys.stdout.write(KEY)\n"
        "    sys.exit(0)\n"
        "out = args[args.index('-o') + 1]\n"
        "body = open(args[-1], encoding='utf-8').read()\n"
        "text = '-----BEGIN PGP SIGNED MESSAGE-----\\n\\n' + body if '--clearsign' in args else 'stub-detached-signature\\n'\n"
        "open(out, 'w', encoding='utf-8').write(text)\n"
    )
    stub = directory / "gpg-stub"
    stub.write_text("#!" + _sys.executable + "\n" + body, encoding="utf-8")
    stub.chmod(0o755)
    return stub


@contextlib.contextmanager
def _file_server(directory: Path):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


class _DebCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dpkg_deb = shutil.which("dpkg-deb")
        if cls.dpkg_deb is None:
            raise unittest.SkipTest("dpkg-deb is required for APT packaging tests")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        os.environ["VORTEX_DATA_DIR"] = str(self.home / "vdata")
        self.out = self.home / "deb"
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.environ.pop, "VORTEX_DATA_DIR", None)

    def _build(self) -> Path:
        return Path(build_deb(output_dir=self.out)["path"])


class ControlFieldsTests(_DebCase):
    def test_control_carries_identity_dependency_and_homepage(self):
        path = self._build()
        fields = {}
        for name in ("Package", "Version", "Architecture", "Maintainer", "Depends", "Section", "Priority", "Homepage", "Installed-Size"):
            proc = _run(self.dpkg_deb, "--field", str(path), name)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            fields[name] = proc.stdout.strip()
        self.assertEqual(fields["Package"], PACKAGE)
        self.assertEqual(fields["Version"], APP_VERSION)
        self.assertEqual(fields["Architecture"], "all")
        self.assertEqual(fields["Maintainer"], "mrtc-solutions")
        self.assertEqual(fields["Homepage"], HOMEPAGE)
        # Python floor stays at 3.10 so Ubuntu 22.04 can install the package;
        # the compatibility gate below keeps that promise honest.
        self.assertIn("python3 (>= 3.10)", fields["Depends"])
        self.assertTrue(fields["Installed-Size"].isdigit() and int(fields["Installed-Size"]) > 0)

    def test_no_conffiles_member_so_upgrades_replace_every_file(self):
        path = self._build()
        proc = _run(self.dpkg_deb, "--info", str(path), "conffiles")
        self.assertNotEqual(proc.returncode, 0, "a conffiles member would preserve stale files across upgrades")

    def test_repo_tooling_ships_inside_the_package(self):
        path = self._build()
        extract = self.home / "extract"
        extract.mkdir()
        proc = _run(self.dpkg_deb, "--extract", str(path), str(extract))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in ("build.sh", "make-repo.sh", "install-repo.sh"):
            script = extract / "usr" / "share" / "vortex" / "packaging" / "deb" / name
            self.assertTrue(script.is_file(), name)
            self.assertTrue(script.stat().st_mode & 0o111, f"{name} must stay executable")

    def test_homepage_override_rejects_control_injection(self):
        env = dict(os.environ)
        env["VORTEX_HOMEPAGE"] = "https://example.com\nEvil: 1"
        proc = _run("bash", str(BUILD_SH), str(self.home / "evil"), env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("VORTEX_HOMEPAGE", proc.stderr or proc.stdout)
        self.assertEqual(list((self.home / "evil").glob("*.deb")) if (self.home / "evil").exists() else [], [])

    def test_version_override_rejects_non_debian_underscore_before_building(self):
        env = dict(os.environ)
        env["VORTEX_VERSION"] = "0.3_bad"
        output = self.home / "bad-version"
        proc = _run("bash", str(BUILD_SH), str(output), env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("VORTEX_VERSION", proc.stderr or proc.stdout)
        self.assertEqual(list(output.glob("*.deb")) if output.exists() else [], [])


class ShippedPythonTests(_DebCase):
    # Python 3.11/3.12-only constructs that must never appear in shipped code
    # (the control Depends floor is 3.10 for Ubuntu 22.04). Grammar is gated
    # by parsing, APIs by this sweep; extend both when the floor moves.
    _FORBIDDEN_APIS = (
        "assert_never", "LiteralString", "TypeVarTuple", "reveal_type", "typing.Self",
        "typing.Never", "assert_type", "StrEnum", "ReprEnum", "TaskGroup",
        "asyncio.timeout", "asyncio.Runner", "getasyncgenstate", "getasyncgenlocals",
        "file_digest", "HTTPMethod", "contextlib.chdir", "getLevelNamesMapping",
        "sys.exception(", "locale.getencoding", "operator.call", "math.cbrt",
        "math.exp2", "datetime.UTC", "tomllib", "add_note", ".is_junction(",
        "enum.nonmember", "enum.member", "enum.verify",
    )

    def test_shipped_code_runs_on_python_310(self):
        import ast
        import re

        path = self._build()
        extract = self.home / "compat"
        extract.mkdir()
        proc = _run(self.dpkg_deb, "--extract", str(path), str(extract))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        shipped = sorted((extract / "usr" / "share" / "vortex").rglob("*.py"))
        self.assertGreater(len(shipped), 10, "compat gate must see the shipped modules")
        forbidden = re.compile("|".join(re.escape(token) for token in self._FORBIDDEN_APIS))
        for module in shipped:
            source = module.read_text(encoding="utf-8")
            try:
                ast.parse(source, filename=str(module), feature_version=(3, 10))
            except SyntaxError as exc:
                self.fail(f"{module.name} needs newer grammar (line {exc.lineno}: {exc.msg})")
            hit = forbidden.search(source)
            self.assertIsNone(hit, f"{module.name} uses a post-3.10 API: {hit.group(0) if hit else ''}")


class InstalledPayloadTests(_DebCase):
    def _extract(self) -> Path:
        extract = self.home / "installed"
        extract.mkdir()
        proc = _run(self.dpkg_deb, "--extract", str(self._build()), str(extract))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return extract

    def test_extracted_cli_reports_single_sourced_version(self):
        import sys

        tree = self._extract()
        # The FHS wrapper only resolves after dpkg installs it, so prove the
        # mapping statically and execute the extracted entry point directly.
        wrapper = (tree / "usr" / "bin" / "vortex").read_text(encoding="utf-8")
        self.assertIn('exec /usr/bin/python3 -X utf8 /usr/share/vortex/cli/vortex.py "$@"', wrapper)
        entry = tree / "usr" / "share" / "vortex" / "cli" / "vortex.py"
        self.assertTrue(entry.is_file())
        proc = _run(sys.executable, str(entry), "--version", env=_contained_env(self.home / "cli-home"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"vortex {APP_VERSION}")

    def test_extracted_payload_boots_and_serves_health_and_ui(self):
        import secrets
        import sys
        import urllib.error

        tree = self._extract()
        entry = tree / "usr" / "share" / "vortex" / "cli" / "vortex.py"
        port = _free_port()
        token = secrets.token_hex(32)
        env = _contained_env(self.home / "serve-home")
        env["VORTEX_SIDECAR_TOKEN"] = token
        proc = subprocess.Popen(
            [sys.executable, str(entry), "serve", "--bind-host", "127.0.0.1", "--bind-port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            health = None
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    self.fail(f"installed sidecar exited early with status {proc.returncode}")
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/health",
                        headers={"X-Vortex-Token": token},
                    )
                    with urllib.request.urlopen(req, timeout=5) as response:
                        if response.status == 200:
                            health = json.loads(response.read().decode("utf-8"))
                            break
                except Exception:
                    time.sleep(0.5)
            self.assertIsNotNone(health, "installed sidecar never answered /api/health")
            assert health is not None
            self.assertEqual(health.get("version"), APP_VERSION)
            self.assertEqual(health.get("backend"), "online")
            # Unauthenticated API access must remain denied (401) in the packaged payload.
            with self.assertRaises(urllib.error.HTTPError) as unauth:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5)
            self.assertEqual(unauth.exception.code, 401)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as response:
                body = response.read()
                self.assertEqual(response.status, 200)
                self.assertIn(b"vortex.rfb.v1", body, "installed UI must be the bundled noVNC shell")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=15)

    def test_extracted_payload_boots_with_no_host_tools_on_path(self):
        import secrets
        import sys

        tree = self.home / "installed-min"
        tree.mkdir()
        proc = _run(self.dpkg_deb, "--extract", str(self._build()), str(tree))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entry = tree / "usr" / "share" / "vortex" / "cli" / "vortex.py"
        port = _free_port()
        token = secrets.token_hex(32)
        env = _contained_env(self.home / "minimal-home")
        env["VORTEX_SIDECAR_TOKEN"] = token
        # A bare user PC may lack curl, git, ss, and friends: the sidecar must
        # boot and serve with every host-tool probe reporting absent.
        env["PATH"] = str(self.home / "empty-path")
        Path(env["PATH"]).mkdir()
        proc = subprocess.Popen(
            [sys.executable, str(entry), "serve", "--bind-host", "127.0.0.1", "--bind-port", str(port)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            health = None
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    self.fail(f"sidecar with empty PATH exited early with status {proc.returncode}")
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/health",
                        headers={"X-Vortex-Token": token},
                    )
                    with urllib.request.urlopen(req, timeout=5) as response:
                        if response.status == 200:
                            health = json.loads(response.read().decode("utf-8"))
                            break
                except Exception:
                    time.sleep(0.5)
            self.assertIsNotNone(health, "sidecar with empty PATH never answered /api/health")
            assert health is not None
            self.assertEqual(health.get("version"), APP_VERSION)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=15)


    def test_serve_names_the_conflict_when_port_is_taken(self):
        import sys

        tree = self.home / "installed-busy"
        tree.mkdir()
        proc = _run(self.dpkg_deb, "--extract", str(self._build()), str(tree))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entry = tree / "usr" / "share" / "vortex" / "cli" / "vortex.py"
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        try:
            env = _contained_env(self.home / "busy-home")
            proc = _run(sys.executable, str(entry), "serve", "--bind-host", "127.0.0.1",
                        "--bind-port", str(port), env=env, timeout=120)
        finally:
            holder.close()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"cannot serve on 127.0.0.1:{port}", proc.stderr)
        self.assertIn("already running", proc.stderr)
        self.assertIn("--bind-port", proc.stderr)
        self.assertIn("Address already in use", proc.stderr)


    def test_utf8_mode_survives_hostile_locale(self):
        import sys

        tree = self.home / "installed-locale"
        tree.mkdir()
        proc = _run(self.dpkg_deb, "--extract", str(self._build()), str(tree))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entry = tree / "usr" / "share" / "vortex" / "cli" / "vortex.py"
        env = _contained_env(self.home / "locale-home")
        env["LC_ALL"] = "C"
        env["PYTHONCOERCECLOCALE"] = "0"
        env["PYTHONUTF8"] = "0"
        pinned = _run(sys.executable, "-X", "utf8", str(entry), "plan", "hello", env=env, timeout=120)
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        self.assertIn("…", pinned.stdout)
        bare = _run(sys.executable, str(entry), "plan", "hello", env=env, timeout=120)
        self.assertNotEqual(bare.returncode, 0, "without -X utf8 the hostile locale must still bite (proves the wrapper flag is load-bearing)")


    def test_direct_module_serve_reports_conflict_cleanly(self):
        import sys

        tree = self.home / "installed-direct"
        tree.mkdir()
        proc = _run(self.dpkg_deb, "--extract", str(self._build()), str(tree))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        module = tree / "usr" / "share" / "vortex" / "backend" / "vortex_backend.py"
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        try:
            env = _contained_env(self.home / "direct-home")
            proc = _run(sys.executable, str(module), "--port", str(port), env=env, timeout=120)
        finally:
            holder.close()
        self.assertEqual(proc.returncode, 2)
        self.assertIn(f"cannot serve on 127.0.0.1:{port}", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


    def test_extracted_first_run_doctor_reports_facts(self):
        import sys

        tree = self.home / "installed-doctor"
        tree.mkdir()
        proc = _run(self.dpkg_deb, "--extract", str(self._build()), str(tree))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entry = tree / "usr" / "share" / "vortex" / "cli" / "vortex.py"
        proc = _run(sys.executable, str(entry), "doctor", "--json",
                    env=_contained_env(self.home / "doctor-home"), timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIn("doctor", payload)
        self.assertIn("architecture", payload["doctor"])


class DpkgRootTests(_DebCase):
    """Real dpkg install/upgrade/remove transactions in an unprivileged --root.

    dpkg refuses to run without its root helpers present, so the tests provide
    logging stubs for ldconfig/start-stop-daemon and then assert the stubs were
    never invoked: this package ships no libraries, triggers, or maintainer
    scripts, so real dpkg must never need them. Failure modes dpkg itself
    would hit on a user PC (malformed archive, unmet dependency, conffile
    prompts) fail here the same way.
    """

    def _dpkg_root(self) -> tuple:
        dpkg = shutil.which("dpkg")
        if dpkg is None:
            self.skipTest("dpkg is required for install-transaction tests")
        native = _run(dpkg, "--print-architecture")
        self.assertEqual(native.returncode, 0, native.stderr)
        root = self.home / f"fakeroot-{len(list(self.home.glob('fakeroot-*')))}"
        (root / "var" / "lib" / "dpkg").mkdir(parents=True)
        (root / "var" / "lib" / "dpkg" / "status").write_text(
            "Package: python3\nStatus: install ok installed\nPriority: important\nSection: python\n"
            f"Installed-Size: 100\nMaintainer: test\nArchitecture: {native.stdout.strip()}\nVersion: 3.99.0-1\nDescription: python3\n",
            encoding="utf-8",
        )
        stub = self.home / "dpkgstub"
        stub.mkdir(exist_ok=True)
        log = self.home / "helper-calls.log"
        if log.exists():
            log.unlink()
        for helper in ("ldconfig", "start-stop-daemon"):
            (stub / helper).write_text(f"#!/bin/sh\necho {helper} >> {log}\nexit 0\n", encoding="utf-8")
            (stub / helper).chmod(0o755)
        env = dict(os.environ)
        env["PATH"] = f"{stub}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        self._dpkg = dpkg
        self._dpkg_log = log
        return root, env

    def _install(self, root: Path, env: dict, deb: Path) -> None:
        proc = _run(self._dpkg, "--force-not-root", f"--root={root}", "--install", str(deb), env=env, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def _status_fields(self, root: Path, env: dict) -> dict:
        proc = _run(self._dpkg, "--force-not-root", f"--root={root}", "--status", PACKAGE, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        fields: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if line and not line.startswith(" ") and ":" in line:
                key, _, value = line.partition(":")
                fields[key.strip()] = value.strip()
        return fields

    def test_real_dpkg_install_configures_cleanly(self):
        import sys

        root, env = self._dpkg_root()
        deb = self._build()
        self._install(root, env, deb)
        status = self._status_fields(root, env)
        self.assertEqual(status["Status"], "install ok installed")
        self.assertEqual(status["Version"], APP_VERSION)
        info = root / "var" / "lib" / "dpkg" / "info"
        scripts = [path.name for path in info.glob(f"{PACKAGE}.*")
                   if path.suffix in (".conffiles", ".postinst", ".preinst", ".prerm", ".postrm", ".triggers")]
        self.assertEqual(scripts, [], "dpkg must record no scripts, triggers, or conffiles")
        self.assertFalse(self._dpkg_log.exists(), "dpkg must never invoke root helpers for this package")
        self.assertTrue((root / "usr" / "bin" / "vortex").is_file())
        proc = _run(sys.executable, str(root / "usr" / "share" / "vortex" / "cli" / "vortex.py"),
                    "--version", env=_contained_env(self.home / "rt-home"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"vortex {APP_VERSION}")

    def test_real_dpkg_upgrade_repairs_damaged_files(self):
        root, env = self._dpkg_root()
        current = self._build()
        build_env = dict(os.environ)
        build_env["VORTEX_VERSION"] = "0.2.0"
        old_out = self.home / "old-deb"
        proc = _run("bash", str(BUILD_SH), str(old_out), env=build_env)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        old = next(old_out.glob(f"{PACKAGE}_0.2.0_all.deb"))
        self._install(root, env, old)
        self.assertEqual(self._status_fields(root, env)["Version"], "0.2.0")
        victim = root / "usr" / "share" / "vortex" / "frontend" / "index.html"
        victim.write_bytes(victim.read_bytes() + b"<!-- damaged -->\n")
        self._install(root, env, current)
        status = self._status_fields(root, env)
        self.assertEqual(status["Version"], APP_VERSION)
        self.assertEqual(status["Status"], "install ok installed")
        pristine = self.home / "pristine"
        pristine.mkdir()
        proc = _run(shutil.which("dpkg-deb"), "--extract", str(current), str(pristine))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(victim.read_bytes(),
                         (pristine / "usr" / "share" / "vortex" / "frontend" / "index.html").read_bytes(),
                         "upgrade must restore the damaged file to packaged bytes")
        self.assertFalse(self._dpkg_log.exists())

    def test_real_dpkg_remove_leaves_no_packaged_files(self):
        root, env = self._dpkg_root()
        self._install(root, env, self._build())
        proc = _run(self._dpkg, "--force-not-root", f"--root={root}", "--remove", PACKAGE, env=env, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertFalse((root / "usr" / "bin" / "vortex").exists())
        self.assertFalse((root / "usr" / "share" / "vortex").exists())
        gone = _run(self._dpkg, "--force-not-root", f"--root={root}", "--status", PACKAGE, env=env)
        self.assertNotEqual(gone.returncode, 0, "no conffiles means nothing to remember after remove")


class MakeRepoTests(_DebCase):
    def _make_repo(self, *debs: Path, extra: list[str] | None = None, env: dict | None = None) -> Path:
        repo = self.home / f"repo-{len(list(self.home.glob('repo-*')))}"
        command = ["bash", str(MAKE_REPO), "--output", str(repo)]
        for deb in debs:
            command.extend(["--deb", str(deb)])
        command.extend(extra or [])
        proc = _run(*command, env=env or dict(os.environ))
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        return repo

    def test_repo_layout_hashes_recompute(self):
        deb = self._build()
        repo = self._make_repo(deb)
        packages = repo / "dists" / "stable" / "main" / "binary-all" / "Packages"
        self.assertTrue(packages.is_file())
        self.assertTrue((packages.parent / "Packages.gz").is_file())
        stanzas = _parse_packages(packages)
        self.assertEqual(len(stanzas), 1)
        stanza = stanzas[0]
        self.assertEqual(stanza["Package"], PACKAGE)
        self.assertEqual(stanza["Version"], APP_VERSION)
        self.assertEqual(stanza["Architecture"], "all")
        payload = repo / stanza["Filename"]
        self.assertEqual(payload.resolve().parent, (repo / "pool" / "main").resolve())
        self.assertEqual(str(payload.stat().st_size), stanza["Size"])
        self.assertEqual(_sha256(payload), stanza["SHA256"])
        release = repo / "dists" / "stable" / "Release"
        text = release.read_text(encoding="utf-8")
        self.assertIn("Codename: stable", text)
        self.assertIn("Components: main", text)
        hashed = _parse_release_sha256(release)
        self.assertGreaterEqual(len(hashed), 2)
        for rel, (digest, size) in hashed.items():
            candidate = repo / "dists" / "stable" / rel
            self.assertTrue(candidate.is_file(), rel)
            self.assertEqual(candidate.stat().st_size, size, rel)
            self.assertEqual(_sha256(candidate), digest, rel)
        self.assertFalse((repo / "dists" / "stable" / "InRelease").exists(), "default repo must stay unsigned")

    def test_packages_index_is_byte_deterministic(self):
        deb = self._build()
        first = self._make_repo(deb)
        second = self._make_repo(deb)
        names = ["Packages", "Packages.gz"]
        if (first / "dists" / "stable" / "main" / "binary-all" / "Packages.xz").is_file():
            names.append("Packages.xz")
        for name in names:
            a = first / "dists" / "stable" / "main" / "binary-all" / name
            b = second / "dists" / "stable" / "main" / "binary-all" / name
            self.assertEqual(a.read_bytes(), b.read_bytes(), name)
        release_a = (first / "dists" / "stable" / "Release").read_text(encoding="utf-8").splitlines()
        release_b = (second / "dists" / "stable" / "Release").read_text(encoding="utf-8").splitlines()
        strip = lambda lines: [line for line in lines if not line.startswith("Date: ")]
        self.assertEqual(strip(release_a), strip(release_b), "only the Date header may differ between runs")

    def test_multi_version_repo_lists_every_version(self):
        current = self._build()
        old_out = self.home / "old-deb"
        env = dict(os.environ)
        env["VORTEX_VERSION"] = "0.2.0"
        proc = _run("bash", str(BUILD_SH), str(old_out), env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        old = next(old_out.glob(f"{PACKAGE}_0.2.0_all.deb"))
        repo = self._make_repo(old, current)
        versions = sorted(stanza["Version"] for stanza in _parse_packages(repo / "dists" / "stable" / "main" / "binary-all" / "Packages"))
        self.assertEqual(versions, ["0.2.0", APP_VERSION])

    def test_rejects_duplicates_bad_tokens_existing_output_and_missing_tools(self):
        deb = self._build()
        repo = self.home / "dup-repo"
        proc = _run("bash", str(MAKE_REPO), "--output", str(repo), "--deb", str(deb), "--deb", str(deb))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("duplicate", proc.stderr)
        proc = _run("bash", str(MAKE_REPO), "--output", str(self.home / "bad"), "--deb", str(deb), "--codename", "../x")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("codename", proc.stderr)
        target = self._make_repo(deb)
        proc = _run("bash", str(MAKE_REPO), "--output", str(target), "--deb", str(deb))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("refusing to overwrite", proc.stderr)
        env = dict(os.environ)
        env["VORTEX_DPKG_DEB"] = "/nonexistent/dpkg-deb"
        proc = _run("bash", str(MAKE_REPO), "--output", str(self.home / "notools"), "--deb", str(deb), env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("dpkg-deb", proc.stderr)

    def test_sign_without_gpg_is_an_honest_error(self):
        if shutil.which("gpg") is not None:
            self.skipTest("gpg is installed; the missing-gpg path cannot trigger here")
        deb = self._build()
        proc = _run("bash", str(MAKE_REPO), "--output", str(self.home / "sig"), "--deb", str(deb), "--sign", "testkey")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("gpg", proc.stderr)

    def test_spaced_pool_filename_is_rejected(self):
        deb = self._build()
        spaced = self.home / "spaced name.deb"
        shutil.copy(deb, spaced)
        proc = _run("bash", str(MAKE_REPO), "--output", str(self.home / "spaced"), "--deb", str(spaced))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("whitespace", proc.stderr)
        self.assertFalse((self.home / "spaced").exists())

    def test_signing_plumbing_with_stub_gpg(self):
        deb = self._build()
        log = self.home / "gpg-args.log"
        stub = _write_gpg_stub(self.home, log=log)
        env = dict(os.environ)
        env["VORTEX_GPG"] = str(stub)
        repo = self.home / "signed-repo"
        proc = _run("bash", str(MAKE_REPO), "--output", str(repo), "--deb", str(deb), "--sign", "testkey", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        dists = repo / "dists" / "stable"
        inrelease = (dists / "InRelease").read_text(encoding="utf-8")
        self.assertIn("BEGIN PGP SIGNED MESSAGE", inrelease)
        self.assertIn("Codename: stable", inrelease)
        self.assertTrue((dists / "Release.gpg").is_file())
        self.assertEqual((repo / "vortex-archive-key.asc").read_text(encoding="utf-8"), FAKE_ARMOR)
        calls = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len([call for call in calls if "--local-user testkey" in call]), 2)
        self.assertTrue(any(call.startswith("--batch") and "--export" in call for call in calls))

    def test_signing_failure_leaves_no_output(self):
        deb = self._build()
        stub = _write_gpg_stub(self.home, fail=True)
        env = dict(os.environ)
        env["VORTEX_GPG"] = str(stub)
        repo = self.home / "failed-repo"
        proc = _run("bash", str(MAKE_REPO), "--output", str(repo), "--deb", str(deb), "--sign", "testkey", env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(repo.exists(), "a failed sign must not publish a half-signed repo")

    def test_repo_ships_installer_and_next_steps(self):
        deb = self._build()
        repo = self._make_repo(deb, extra=["--codename", "legacy", "--component", "apps"])
        shipped = repo / "install-repo.sh"
        self.assertTrue(shipped.is_file())
        self.assertTrue(shipped.stat().st_mode & 0o111, "shipped installer must stay executable")
        self.assertEqual(shipped.read_bytes(), INSTALL_REPO.read_bytes())
        steps = (repo / "NEXT-STEPS.txt").read_text(encoding="utf-8")
        self.assertIn("suite legacy, component apps", steps)
        self.assertIn("sudo ./install-repo.sh --repo-path . --trust-unsigned", steps)
        self.assertIn("sudo apt install linux-vortex-terminal", steps)
        self.assertIn("Restart any running 'vortex serve'", steps)

    def test_signed_repo_next_steps_point_at_shipped_key(self):
        deb = self._build()
        stub = _write_gpg_stub(self.home)
        env = dict(os.environ)
        env["VORTEX_GPG"] = str(stub)
        repo = self._make_repo(deb, env=env, extra=["--sign", "testkey"])
        steps = (repo / "NEXT-STEPS.txt").read_text(encoding="utf-8")
        self.assertIn("--key ./vortex-archive-key.asc", steps)
        self.assertNotIn("--trust-unsigned", steps)

    def test_repo_tree_is_readable_by_apt_sandbox_user(self):
        # apt runs its acquire methods as the unprivileged _apt user. mktemp
        # staged the tree 0700, so `sudo apt update` against the published
        # directory failed with "Permission denied" on a real Debian 12 host.
        repo = self._make_repo(self._build())
        self.assertEqual(repo.stat().st_mode & 0o777, 0o755, "repository root must be world-traversable")
        for item in sorted(repo.rglob("*")):
            mode = item.stat().st_mode & 0o777
            if item.is_dir():
                self.assertEqual(mode, 0o755, f"{item.relative_to(repo)} must be 0755")
            elif item.name == "install-repo.sh":
                self.assertEqual(mode, 0o755, "installer must stay executable")
            else:
                self.assertEqual(mode, 0o644, f"{item.relative_to(repo)} must be 0644")
        self.assertIn("_apt", (repo / "NEXT-STEPS.txt").read_text(encoding="utf-8"))

    def test_signed_repo_tree_is_readable_by_apt_sandbox_user(self):
        # gpg and cp create files with their own modes; the publish step must
        # normalize them too, not only the redirection-created indexes.
        stub = _write_gpg_stub(self.home)
        env = dict(os.environ)
        env["VORTEX_GPG"] = str(stub)
        repo = self._make_repo(self._build(), extra=["--sign", "TESTKEY"], env=env)
        for name in ("dists/stable/InRelease", "dists/stable/Release.gpg", "vortex-archive-key.asc"):
            self.assertEqual((repo / name).stat().st_mode & 0o777, 0o644, name)

    def test_make_repo_without_installer_nearby_refuses(self):
        lone = self.home / "lone"
        lone.mkdir()
        shutil.copy(MAKE_REPO, lone / "make-repo.sh")
        deb = self._build()
        proc = _run("bash", str(lone / "make-repo.sh"), "--output", str(self.home / "nope"), "--deb", str(deb))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("install-repo.sh", proc.stderr)
        self.assertFalse((self.home / "nope").exists())

    def test_real_apt_resolves_package_by_name_and_picks_newest(self):
        apt_get = shutil.which("apt-get")
        apt_cache = shutil.which("apt-cache")
        if apt_get is None or apt_cache is None:
            self.skipTest("apt is required for the install-by-name proof")
        current = self._build()
        env = dict(os.environ)
        env["VORTEX_VERSION"] = "0.2.0"
        old_out = self.home / "old-deb"
        proc = _run("bash", str(BUILD_SH), str(old_out), env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        old = next(old_out.glob(f"{PACKAGE}_0.2.0_all.deb"))
        repo = self._make_repo(old, current)
        apt_dir = self.home / "apt"
        (apt_dir / "lists" / "partial").mkdir(parents=True)
        (apt_dir / "archives" / "partial").mkdir(parents=True)
        (apt_dir / "sources.list").write_text(f"deb [trusted=yes] file://{repo} stable main\n", encoding="utf-8")
        base = [
            f"-o=Dir::Etc::sourcelist={apt_dir / 'sources.list'}",
            "-o=Dir::Etc::sourceparts=/dev/null",
            f"-o=Dir::State::Lists={apt_dir / 'lists'}",
            f"-o=Dir::Cache::archives={apt_dir / 'archives'}",
            "-o=Debug::NoLocking=1",
        ]
        update = _run(apt_get, *base, "update", timeout=180)
        self.assertEqual(update.returncode, 0, update.stderr)
        policy = _run(apt_cache, *base, "policy", PACKAGE, timeout=60)
        self.assertEqual(policy.returncode, 0, policy.stderr)
        self.assertIn(f"Candidate: {APP_VERSION}", policy.stdout)
        self.assertIn("0.2.0", policy.stdout)
        install = _run(apt_get, *base, "--download-only", "install", PACKAGE, timeout=180)
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertIn(f"{PACKAGE} all {APP_VERSION}", install.stdout)

    def test_real_apt_upgrades_old_version_and_repairs_current(self):
        apt_get = shutil.which("apt-get")
        if apt_get is None:
            self.skipTest("apt is required for the upgrade/repair proof")
        current = self._build()
        env = dict(os.environ)
        env["VORTEX_VERSION"] = "0.2.0"
        old_out = self.home / "old-deb"
        proc = _run("bash", str(BUILD_SH), str(old_out), env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        old = next(old_out.glob(f"{PACKAGE}_0.2.0_all.deb"))
        repo = self._make_repo(old, current)
        apt_dir = self.home / "apt"
        (apt_dir / "lists" / "partial").mkdir(parents=True)
        (apt_dir / "archives" / "partial").mkdir(parents=True)
        (apt_dir / "sources.list").write_text(f"deb [trusted=yes] file://{repo} stable main\n", encoding="utf-8")
        status = apt_dir / "status"
        base = [
            f"-o=Dir::Etc::sourcelist={apt_dir / 'sources.list'}",
            "-o=Dir::Etc::sourceparts=/dev/null",
            f"-o=Dir::State::Lists={apt_dir / 'lists'}",
            f"-o=Dir::Cache::archives={apt_dir / 'archives'}",
            f"-o=Dir::State::status={status}",
            "-o=Debug::NoLocking=1",
        ]
        update = _run(apt_get, *base, "update", timeout=180)
        self.assertEqual(update.returncode, 0, update.stderr)

        def simulate(installed: str, *extra: str) -> str:
            status.write_text(
                f"Package: {PACKAGE}\nStatus: install ok installed\nPriority: optional\nSection: utils\n"
                f"Maintainer: mrtc-solutions\nArchitecture: all\nVersion: {installed}\nDescription: Linux Vortex Terminal\n\n"
                "Package: python3\nStatus: install ok installed\nPriority: important\nSection: python\n"
                "Maintainer: test\nArchitecture: amd64\nVersion: 3.99.0-1\nDescription: python3\n",
                encoding="utf-8",
            )
            proc = _run(apt_get, *base, "-s", *extra, "install", PACKAGE, timeout=180)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout

        upgrade = simulate("0.2.0")
        self.assertIn(f"Inst {PACKAGE} [0.2.0] ({APP_VERSION}", upgrade)
        repair = simulate(APP_VERSION, "--reinstall")
        self.assertIn(f"Inst {PACKAGE} [{APP_VERSION}] ({APP_VERSION}", repair)

    def test_user_keystrokes_from_copied_dir_to_apt_candidate(self):
        apt_get = shutil.which("apt-get")
        apt_cache = shutil.which("apt-cache")
        if apt_get is None or apt_cache is None:
            self.skipTest("apt is required for the keystroke proof")
        repo = self._make_repo(self._build())
        usb = self.home / "usb-copy"
        shutil.copytree(repo, usb)
        staged = self.home / "staged"
        proc = _run("bash", "./install-repo.sh", "--repo-path", ".", "--trust-unsigned",
                    "--root", str(staged), cwd=usb, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sources = (staged / "etc" / "apt" / "sources.list.d" / "vortex.sources").read_text(encoding="utf-8")
        self.assertIn(f"URIs: file://{usb.resolve()}", sources)
        apt_dir = self.home / "apt"
        (apt_dir / "lists" / "partial").mkdir(parents=True)
        (apt_dir / "archives" / "partial").mkdir(parents=True)
        (apt_dir / "sources.list").write_text(f"deb [trusted=yes] file://{usb.resolve()} stable main\n", encoding="utf-8")
        base = [
            f"-o=Dir::Etc::sourcelist={apt_dir / 'sources.list'}",
            "-o=Dir::Etc::sourceparts=/dev/null",
            f"-o=Dir::State::Lists={apt_dir / 'lists'}",
            f"-o=Dir::Cache::archives={apt_dir / 'archives'}",
            "-o=Debug::NoLocking=1",
        ]
        update = _run(apt_get, *base, "update", timeout=180)
        self.assertEqual(update.returncode, 0, update.stderr)
        policy = _run(apt_cache, *base, "policy", PACKAGE, timeout=60)
        self.assertEqual(policy.returncode, 0, policy.stderr)
        self.assertIn(f"Candidate: {APP_VERSION}", policy.stdout)

    def test_repo_upgrade_resolves_newest_whatever_it_is(self):
        apt_get = shutil.which("apt-get")
        if apt_get is None:
            self.skipTest("apt is required for the upgrade proof")
        current = self._build()
        env = dict(os.environ)
        env["VORTEX_VERSION"] = "0.4.0"
        new_out = self.home / "new-deb"
        proc = _run("bash", str(BUILD_SH), str(new_out), env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        new = next(new_out.glob(f"{PACKAGE}_0.4.0_all.deb"))
        repo = self._make_repo(current, new)
        apt_dir = self.home / "apt"
        (apt_dir / "lists" / "partial").mkdir(parents=True)
        (apt_dir / "archives" / "partial").mkdir(parents=True)
        (apt_dir / "sources.list").write_text(f"deb [trusted=yes] file://{repo} stable main\n", encoding="utf-8")
        status = apt_dir / "status"
        status.write_text(
            f"Package: {PACKAGE}\nStatus: install ok installed\nPriority: optional\nSection: utils\n"
            f"Maintainer: mrtc-solutions\nArchitecture: all\nVersion: {APP_VERSION}\nDescription: Linux Vortex Terminal\n\n"
            "Package: python3\nStatus: install ok installed\nPriority: important\nSection: python\n"
            "Maintainer: test\nArchitecture: amd64\nVersion: 3.99.0-1\nDescription: python3\n",
            encoding="utf-8",
        )
        base = [
            f"-o=Dir::Etc::sourcelist={apt_dir / 'sources.list'}",
            "-o=Dir::Etc::sourceparts=/dev/null",
            f"-o=Dir::State::Lists={apt_dir / 'lists'}",
            f"-o=Dir::Cache::archives={apt_dir / 'archives'}",
            f"-o=Dir::State::status={status}",
            "-o=Debug::NoLocking=1",
        ]
        update = _run(apt_get, *base, "update", timeout=180)
        self.assertEqual(update.returncode, 0, update.stderr)
        upgrade = _run(apt_get, *base, "-s", "install", PACKAGE, timeout=180)
        self.assertEqual(upgrade.returncode, 0, upgrade.stderr)
        self.assertIn(f"Inst {PACKAGE} [{APP_VERSION}] (0.4.0", upgrade.stdout)


class InstallRepoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.dpkg_deb = shutil.which("dpkg-deb")
        if self.dpkg_deb is None:
            raise unittest.SkipTest("dpkg-deb is required for APT packaging tests")
        os.environ["VORTEX_DATA_DIR"] = str(self.home / "vdata")
        self.addCleanup(os.environ.pop, "VORTEX_DATA_DIR", None)
        deb = Path(build_deb(output_dir=self.home / "deb")["path"])
        self.repo = self.home / "repo"
        proc = _run("bash", str(MAKE_REPO), "--output", str(self.repo), "--deb", str(deb))
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_trusted_local_repo_registers_trusted_source(self):
        root = self.home / "staged"
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo), "--trust-unsigned", "--root", str(root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sources = root / "etc" / "apt" / "sources.list.d" / "vortex.sources"
        self.assertEqual(
            sources.read_text(encoding="utf-8"),
            f"Types: deb\nURIs: file://{self.repo}\nSuites: stable\nComponents: main\nTrusted: yes\n",
        )
        self.assertEqual(sources.stat().st_mode & 0o777, 0o644)
        self.assertIn("WITHOUT signature verification", proc.stderr)
        self.assertIn("sudo apt install linux-vortex-terminal", proc.stdout)

    def test_signed_repo_registers_keyring_and_signed_by(self):
        key = self.home / "key.asc"
        key.write_text(FAKE_ARMOR, encoding="utf-8")
        root = self.home / "staged"
        proc = _run("bash", str(INSTALL_REPO), "--repo-url", "https://example.com/vortex", "--key", str(key), "--root", str(root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sources = root / "etc" / "apt" / "sources.list.d" / "vortex.sources"
        self.assertEqual(
            sources.read_text(encoding="utf-8"),
            "Types: deb\nURIs: https://example.com/vortex\nSuites: stable\nComponents: main\nSigned-By: /usr/share/keyrings/vortex-archive-keyring.asc\n",
        )
        keyring = root / "usr" / "share" / "keyrings" / "vortex-archive-keyring.asc"
        self.assertEqual(keyring.read_bytes(), FAKE_ARMOR.encode("utf-8"))
        self.assertEqual(keyring.stat().st_mode & 0o777, 0o644)

    def test_unsigned_repo_is_refused_without_explicit_trust(self):
        root = self.home / "staged"
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo), "--root", str(root))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("signing key is required", proc.stderr)
        self.assertFalse((root / "etc" / "apt" / "sources.list.d" / "vortex.sources").exists())

    def test_invalid_inputs_write_nothing(self):
        for args in (
            ["--repo-path", str(self.home / "missing"), "--trust-unsigned"],
            ["--repo-path", str(self.home), "--trust-unsigned"],
            ["--repo-url", "https://example.com/vortex", "--key", str(self.home / "missing.asc")],
            ["--repo-url", "ftp://example.com/vortex", "--trust-unsigned"],
            ["--repo-url", "https://example.com/vortex", "--trust-unsigned", "--codename", "a b"],
        ):
            root = self.home / f"staged-{len(list(self.home.glob('staged-*')))}"
            proc = _run("bash", str(INSTALL_REPO), *args, "--root", str(root))
            self.assertNotEqual(proc.returncode, 0, " ".join(args))
            self.assertFalse((root / "etc" / "apt" / "sources.list.d" / "vortex.sources").exists(), " ".join(args))
        garbage = self.home / "garbage.asc"
        garbage.write_text("not a key", encoding="utf-8")
        root = self.home / "staged-key"
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo), "--key", str(garbage), "--root", str(root))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("ASCII-armored", proc.stderr)

    def test_key_url_downloads_armor_over_http(self):
        if shutil.which("curl") is None:
            self.skipTest("curl is required for the --key-url download path")
        served = self.home / "served"
        served.mkdir()
        (served / "key.asc").write_text(FAKE_ARMOR, encoding="utf-8")
        with _file_server(served) as base_url:
            root = self.home / "staged"
            proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo),
                        "--key-url", f"{base_url}/key.asc", "--root", str(root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        keyring = root / "usr" / "share" / "keyrings" / "vortex-archive-keyring.asc"
        self.assertEqual(keyring.read_bytes(), FAKE_ARMOR.encode("utf-8"))
        sources = (root / "etc" / "apt" / "sources.list.d" / "vortex.sources").read_text(encoding="utf-8")
        self.assertIn("Signed-By: /usr/share/keyrings/vortex-archive-keyring.asc", sources)

    def test_truncated_key_is_rejected(self):
        key = self.home / "truncated.asc"
        key.write_text("-----BEGIN PGP PUBLIC KEY BLOCK-----\nAAAA\n", encoding="utf-8")
        root = self.home / "staged"
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo), "--key", str(key), "--root", str(root))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("BEGIN and END", proc.stderr)
        self.assertFalse((root / "etc" / "apt" / "sources.list.d" / "vortex.sources").exists())

    def test_suite_and_component_mismatch_are_rejected(self):
        deb = next((self.home / "deb").glob("*.deb"))
        other = self.home / "other-repo"
        proc = _run("bash", str(MAKE_REPO), "--output", str(other), "--deb", str(deb), "--codename", "legacy")
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        root = self.home / "staged"
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(other), "--trust-unsigned", "--root", str(root))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("missing dists/stable/Release", proc.stderr)
        # A tree whose Release names another suite than its directory is
        # corrupt (or hand-mixed): refuse it naming the mismatch.
        mixed = self.home / "mixed-repo"
        shutil.copytree(other, mixed)
        (mixed / "dists" / "stable").mkdir(parents=True)
        shutil.copytree(mixed / "dists" / "legacy", mixed / "dists" / "stable", dirs_exist_ok=True)
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(mixed), "--trust-unsigned", "--root", str(root))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("different suite", proc.stderr)
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo), "--trust-unsigned",
                    "--component", "other", "--root", str(root))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no component", proc.stderr)
        self.assertFalse((root / "etc" / "apt" / "sources.list.d" / "vortex.sources").exists())

    def test_system_root_requires_privileges(self):
        if os.geteuid() == 0:
            self.skipTest("refusal path only triggers unprivileged")
        if Path("/etc/apt/sources.list.d/vortex.sources").exists():
            self.skipTest("a Vortex source is already registered on this machine")
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo), "--trust-unsigned")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("requires root", proc.stderr)

    def _apt_sandbox_user_exists(self) -> bool:
        proc = _run("id", "_apt")
        return proc.returncode == 0 and shutil.which("apt-get") is not None

    def _private_copy(self) -> Path:
        # Debian 12+ / Ubuntu home directories are 0700/0750: a repository
        # copied under one is unreadable to _apt even when its own tree is
        # 0755. Model that with a private parent directory.
        private = self.home / "private-home"
        private.mkdir(mode=0o700)
        copy = private / "vortex-apt"
        shutil.copytree(self.repo, copy)
        return copy

    def test_unreadable_repo_is_refused_before_any_write(self):
        if not self._apt_sandbox_user_exists():
            self.skipTest("the _apt sandbox user does not exist on this host")
        if Path("/etc/apt/sources.list.d/vortex.sources").exists():
            self.skipTest("a Vortex source is already registered on this machine")
        copy = self._private_copy()
        # Same shadow technique as the apt-get check: pretend to be root so the
        # script reaches the readability preflight, which must refuse before
        # touching /etc/apt (unprivileged, any write attempt would also fail).
        driver = self.home / "shadow-root.sh"
        driver.write_text(
            "#!/usr/bin/env bash\n"
            "id() { if [[ \"${1:-}\" == \"-u\" ]]; then echo 0; else builtin command id \"$@\"; fi; }\n"
            "export -f id\n"
            f'exec bash "{INSTALL_REPO}" "$@"\n',
            encoding="utf-8",
        )
        driver.chmod(0o755)
        proc = _run("bash", str(driver), "--repo-path", str(copy), "--trust-unsigned", timeout=120)
        self.assertEqual(proc.returncode, 2, proc.stderr or proc.stdout)
        self.assertIn("_apt", proc.stderr)
        self.assertIn(f"{copy.parent} is mode 700", proc.stderr)
        self.assertIn("/srv/vortex-apt", proc.stderr)
        self.assertIn("--trust-unsigned", proc.stderr)
        self.assertNotIn("requires root", proc.stderr)
        self.assertFalse(Path("/etc/apt/sources.list.d/vortex.sources").exists())

    def test_unreadable_file_inside_repo_is_named(self):
        if not self._apt_sandbox_user_exists():
            self.skipTest("the _apt sandbox user does not exist on this host")
        world = self.home / "world"
        world.mkdir(mode=0o755)
        self.home.chmod(0o755)
        copy = world / "vortex-apt"
        shutil.copytree(self.repo, copy)
        victim = copy / "dists" / "stable" / "main" / "binary-all" / "Packages"
        victim.chmod(0o600)
        driver = self.home / "shadow-root.sh"
        driver.write_text(
            "#!/usr/bin/env bash\n"
            "id() { if [[ \"${1:-}\" == \"-u\" ]]; then echo 0; else builtin command id \"$@\"; fi; }\n"
            "export -f id\n"
            f'exec bash "{INSTALL_REPO}" "$@"\n',
            encoding="utf-8",
        )
        driver.chmod(0o755)
        proc = _run("bash", str(driver), "--repo-path", str(copy), "--trust-unsigned", timeout=120)
        self.assertEqual(proc.returncode, 2, proc.stderr or proc.stdout)
        self.assertIn(f"{victim} is mode 600 (files need o+r)", proc.stderr)

    def test_staged_registration_only_warns_about_unreadable_repo(self):
        if not self._apt_sandbox_user_exists():
            self.skipTest("the _apt sandbox user does not exist on this host")
        copy = self._private_copy()
        root = self.home / "staged"
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(copy), "--trust-unsigned", "--root", str(root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WARNING", proc.stderr)
        self.assertIn("_apt", proc.stderr)
        self.assertTrue((root / "etc" / "apt" / "sources.list.d" / "vortex.sources").is_file())

    def test_world_readable_repo_passes_the_preflight_silently(self):
        world = self.home / "world"
        world.mkdir(mode=0o755)
        self.home.chmod(0o755)
        copy = world / "vortex-apt"
        shutil.copytree(self.repo, copy)
        root = self.home / "staged"
        proc = _run("bash", str(INSTALL_REPO), "--repo-path", str(copy), "--trust-unsigned", "--root", str(root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("_apt", proc.stderr)

    def test_registration_is_idempotent(self):
        root = self.home / "staged"
        first = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo), "--trust-unsigned", "--root", str(root))
        self.assertEqual(first.returncode, 0, first.stderr)
        sources = root / "etc" / "apt" / "sources.list.d" / "vortex.sources"
        before = sources.read_bytes()
        second = _run("bash", str(INSTALL_REPO), "--repo-path", str(self.repo), "--trust-unsigned", "--root", str(root))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(sources.read_bytes(), before)

    def test_missing_apt_get_fails_before_any_write(self):
        if os.geteuid() == 0:
            self.skipTest("shadow technique only proves the unprivileged path")
        if Path("/etc/apt/sources.list.d/vortex.sources").exists():
            self.skipTest("a Vortex source is already registered on this machine")
        driver = self.home / "shadow-driver.sh"
        driver.write_text(
            "#!/usr/bin/env bash\n"
            'command() { if [[ "${1:-}" == "-v" && "${2:-}" == "apt-get" ]]; then return 1; fi; builtin command "$@"; }\n'
            "id() { echo 0; }\n"
            "export -f command id\n"
            f'exec bash "{INSTALL_REPO}" "$@"\n',
            encoding="utf-8",
        )
        driver.chmod(0o755)
        proc = _run("bash", str(driver), "--repo-path", str(self.repo), "--trust-unsigned", timeout=120)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("apt-get not found", proc.stderr)
        self.assertFalse(Path("/etc/apt/sources.list.d/vortex.sources").exists())


class BackendRepoTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("dpkg-deb") is None:
            raise unittest.SkipTest("dpkg-deb is required for APT packaging tests")
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        os.environ["VORTEX_DATA_DIR"] = str(self.home / "vdata")
        self.addCleanup(os.environ.pop, "VORTEX_DATA_DIR", None)

    def _tree_bytes(self, tree: Path) -> dict[str, str]:
        return {str(path.relative_to(tree)): _sha256(path) for path in sorted(tree.rglob("*")) if path.is_file()}

    def test_default_repo_builds_from_latest_deb_and_verifies(self):
        built = build_deb()
        result = build_repo()
        self.assertTrue(result["ok"])
        self.assertEqual(result["codename"], "stable")
        self.assertEqual(result["component"], "main")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["packages"][0]["version"], APP_VERSION)
        self.assertEqual(result["packages"][0]["sha256"], built["sha256"])
        self.assertFalse(result["signed"])
        self.assertTrue(result["installer"])
        tree = Path(result["path"])
        self.assertTrue((tree / "dists" / "stable" / "Release").is_file())
        self.assertIn("sudo apt install linux-vortex-terminal", result["message"])

    def test_existing_repo_requires_replace_and_replaces_cleanly(self):
        build_deb()
        first = Path(build_repo()["path"])
        sentinel = first / "sentinel.txt"
        sentinel.write_text("stale", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "pass replace=True"):
            build_repo()
        self.assertTrue(sentinel.is_file(), "refused rebuild must not touch the existing repo")
        second = build_repo(replace=True)
        self.assertTrue(second["ok"])
        self.assertEqual(second["path"], str(first))
        self.assertFalse(sentinel.exists(), "replace must publish a fresh tree")
        leftovers = list(first.parent.glob(".vortex-repo-backup-*")) + list(first.parent.glob(".vortex-repo-build-*"))
        self.assertEqual(leftovers, [])

    def test_failed_rebuild_preserves_last_verified_repo(self):
        build_deb()
        target = Path(build_repo()["path"])
        before = self._tree_bytes(target)
        with mock.patch("backend.debbuild._verify_repo", side_effect=RuntimeError("verification fixture")):
            with self.assertRaisesRegex(RuntimeError, "verification fixture"):
                build_repo(replace=True)
        self.assertEqual(self._tree_bytes(target), before)
        leftovers = list(target.parent.glob(".vortex-repo-backup-*")) + list(target.parent.glob(".vortex-repo-build-*"))
        self.assertEqual(leftovers, [])

    def test_missing_deb_and_bad_inputs_are_honest_errors(self):
        with self.assertRaisesRegex(RuntimeError, "vortex desktop deb"):
            build_repo()
        build_deb()
        with self.assertRaises(ValueError):
            build_repo(codename="../x")
        for bad_key in ("-x", "a\nb", "k" * 129, ""):
            with self.assertRaises(ValueError, msg=repr(bad_key)):
                build_repo(sign_key=bad_key)

    def test_foreign_package_and_symlink_inputs_are_rejected(self):
        build_deb()
        foreign = self.home / "foreign"
        (foreign / "DEBIAN").mkdir(parents=True)
        (foreign / "DEBIAN" / "control").write_text(
            "Package: foreign\nVersion: 1.0\nArchitecture: all\nMaintainer: test\nDescription: foreign\n", encoding="utf-8"
        )
        proc = _run(shutil.which("dpkg-deb"), "--build", "--root-owner-group", str(foreign), str(self.home / "foreign_1.0_all.deb"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with self.assertRaisesRegex(RuntimeError, "not a linux-vortex-terminal package"):
            build_repo(debs=[self.home / "foreign_1.0_all.deb"], output_dir=self.home / "repo-foreign")
        real = Path(deb_status()["path"])
        link = self.home / "linked.deb"
        link.symlink_to(real)
        with self.assertRaisesRegex(RuntimeError, "cannot be a symlink"):
            build_repo(debs=[link], output_dir=self.home / "repo-link")

    def test_verification_catches_payload_and_index_tampering(self):
        from backend.debbuild import _verify_repo

        build_deb()
        tree = Path(build_repo()["path"])
        payload = tree / "pool" / "main" / f"{PACKAGE}_{APP_VERSION}_all.deb"
        with payload.open("r+b") as handle:
            handle.seek(-1, 2)
            last = handle.read(1)
            handle.seek(-1, 2)
            handle.write(b"\x00" if last != b"\x00" else b"\x01")
        with self.assertRaisesRegex(RuntimeError, "hash mismatch"):
            _verify_repo(tree, "stable", "main")

    def test_verification_catches_unlisted_index(self):
        from backend.debbuild import _verify_repo

        build_deb()
        tree = Path(build_repo()["path"])
        stray = tree / "dists" / "stable" / "main" / "binary-all" / "Packages.stray"
        stray.write_text("stray", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "not covered by Release"):
            _verify_repo(tree, "stable", "main")

    def test_published_repo_is_world_readable_and_verification_enforces_it(self):
        from backend.debbuild import _verify_repo

        build_deb()
        tree = Path(build_repo()["path"])
        self.assertEqual(tree.stat().st_mode & 0o777, 0o755)
        for item in tree.rglob("*"):
            needed = 0o005 if item.is_dir() else 0o004
            self.assertEqual(item.stat().st_mode & needed, needed, str(item.relative_to(tree)))
        _verify_repo(tree, "stable", "main")
        (tree / "pool").chmod(0o700)
        with self.assertRaisesRegex(RuntimeError, r"not world-readable.*pool is mode 0700"):
            _verify_repo(tree, "stable", "main")
        (tree / "pool").chmod(0o755)
        (tree / "dists" / "stable" / "Release").chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, r"not world-readable.*Release is mode 0600"):
            _verify_repo(tree, "stable", "main")


    def test_empty_inputs_and_bad_output_are_rejected(self):
        build_deb()
        with self.assertRaisesRegex(ValueError, "at least one repo input"):
            build_repo(debs=[])
        with self.assertRaisesRegex(ValueError, "invalid repo output"):
            build_repo(output_dir="/")
        with self.assertRaisesRegex(ValueError, "invalid repo output"):
            build_repo(output_dir=str(self.home / "sub" / ".."))

    def test_symlink_output_is_rejected(self):
        build_deb()
        link = self.home / "repo-link"
        link.symlink_to(self.home / "target")
        with self.assertRaisesRegex(PermissionError, "cannot be a symlink"):
            build_repo(output_dir=link)

    def test_sign_without_trusted_gpg_is_an_honest_error(self):
        if shutil.which("gpg") is not None:
            self.skipTest("gpg is installed; the missing-gpg path cannot trigger here")
        build_deb()
        with self.assertRaisesRegex(RuntimeError, "trusted gpg"):
            build_repo(sign_key="testkey")

    def test_signed_repo_reports_key_hint(self):
        import backend.debbuild as _debbuild

        stub = _write_gpg_stub(self.home)
        build_deb()
        real_trusted = _debbuild._trusted_tool

        def _stubbed(name: str) -> str:
            if name == "gpg":
                return str(stub)
            return real_trusted(name)

        with mock.patch("backend.debbuild._trusted_tool", side_effect=_stubbed):
            result = build_repo(output_dir=self.home / "signed", sign_key="testkey")
        self.assertTrue(result["signed"])
        self.assertTrue(result["key_shipped"])
        self.assertIn("--key ./vortex-archive-key.asc", result["message"])


    def test_verification_rejects_missing_installer(self):
        from backend.debbuild import _verify_repo

        build_deb()
        tree = Path(build_repo()["path"])
        (tree / "install-repo.sh").unlink()
        with self.assertRaisesRegex(RuntimeError, "executable installer"):
            _verify_repo(tree, "stable", "main")


class CliRepoTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("dpkg-deb") is None:
            raise unittest.SkipTest("dpkg-deb is required for APT packaging tests")
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.env = _contained_env(self.home)

    def test_version_matches_app_version(self):
        proc = _run("python3", str(ROOT / "cli" / "vortex.py"), "--version", env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"vortex {APP_VERSION}")

    def test_desktop_repo_end_to_end(self):
        deb = _run("python3", str(ROOT / "cli" / "vortex.py"), "desktop", "deb", "--json", env=self.env, timeout=300)
        self.assertEqual(deb.returncode, 0, deb.stderr)
        self.assertTrue(json.loads(deb.stdout)["deb"]["ok"])
        repo = _run("python3", str(ROOT / "cli" / "vortex.py"), "desktop", "repo", "--json", env=self.env, timeout=300)
        self.assertEqual(repo.returncode, 0, repo.stderr)
        payload = json.loads(repo.stdout)["repo"]
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["packages"][0]["version"], APP_VERSION)
        again = _run("python3", str(ROOT / "cli" / "vortex.py"), "desktop", "repo", "--json", env=self.env, timeout=300)
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("replace", again.stderr)


    def test_user_launcher_is_valid_and_pinned_to_utf8(self):
        prefix = self.home / "bin"
        proc = _run("python3", str(ROOT / "cli" / "vortex.py"), "install", "--user", "--prefix", str(prefix),
                    env=self.env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        launcher = prefix / "vortex"
        self.assertIn("-X utf8", launcher.read_text(encoding="utf-8"))
        run = _run("sh", str(launcher), "--version", env=self.env, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), f"vortex {APP_VERSION}")


    def test_desktop_help_lists_deb_and_repo(self):
        proc = _run("python3", str(ROOT / "cli" / "vortex.py"), "desktop", "--help", env=self.env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("{deb,repo}", proc.stdout)
        self.assertIn("--replace", proc.stdout)
        self.assertIn("--sign", proc.stdout)


class DocsTests(unittest.TestCase):
    def _complete(self, words: list[str], index: int) -> list[str]:
        driver = (
            f"source {ROOT / 'assets' / 'completions' / 'vortex.bash'}; "
            f"COMP_WORDS=({' '.join(words)}); COMP_CWORD={index}; COMPREPLY=(); "
            "_vortex_completions; printf '%s\\n' \"${COMPREPLY[@]}\""
        )
        proc = _run("bash", "-c", driver, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [line for line in proc.stdout.splitlines() if line]

    def test_bash_completes_desktop_action(self):
        self.assertIn("desktop", self._complete(["vortex", ""], 1))
        self.assertEqual(sorted(self._complete(["vortex", "desktop", ""], 2)), ["deb", "repo"])

    def test_all_completions_list_desktop(self):
        for name in ("vortex.bash", "vortex.zsh", "vortex.fish"):
            text = (ROOT / "assets" / "completions" / name).read_text(encoding="utf-8")
            self.assertIn("desktop", text, name)
            self.assertIn("deb repo", text, name)

    def test_man_page_documents_desktop(self):
        page = (ROOT / "packaging" / "deb" / "vortex.1").read_text(encoding="utf-8")
        self.assertIn(".BR desktop", page)
        self.assertIn("APT repository", page)


if __name__ == "__main__":
    unittest.main()
