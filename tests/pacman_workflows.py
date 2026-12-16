#!/usr/bin/env python3
"""Exercise production FLU binaries with real Pacman in a disposable namespace.

Run with sudo on a disposable Linux development machine. No test switches or
mock commands are added to the shipped binaries. Service and authorization
launchers are substituted only inside the private namespace, to run the real
compiled helper and worker against the disposable package database.
The test repositories contain synthetic packages. Vendor-conflict scenarios use
an isolated signing key and signed repository; ordinary scenarios are unsigned.
"""

import argparse
import base64
import functools
import http.server
import io
import json
import os
import re
import pwd
from pathlib import Path
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback


def run(args, *, expected=0, **kwargs):
    result = subprocess.run(
        [str(arg) for arg in args], text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=120, **kwargs
    )
    if expected is not None and result.returncode != expected:
        raise AssertionError(f"{args}: exit {result.returncode}\n{result.stdout}")
    return result


def package(directory, name, version, *, metadata=(), payload=None, files=None,
            packager="FLU regression fixture", arch="any"):
    archive = directory / f"{name}-{version}-{arch}.pkg.tar.gz"
    contents = files or {f"usr/share/flu-test/{name}": payload or version.encode()}
    info = "\n".join([
        f"pkgname = {name}", f"pkgver = {version}", "pkgdesc = FLU isolated test",
        "builddate = 1", f"packager = {packager}", f"arch = {arch}",
        f"size = {sum(len(value) for value in contents.values())}", "license = MIT",
        *metadata, "",
    ]).encode()
    with tarfile.open(archive, "w:gz") as tar:
        for filename, data in {".PKGINFO": info, **contents}.items():
            entry = tarfile.TarInfo(filename)
            entry.size = len(data)
            entry.mode = 0o644
            tar.addfile(entry, io.BytesIO(data))
    return archive


class Server(http.server.SimpleHTTPRequestHandler):
    delay = 0.0
    unavailable = set()

    def log_message(self, *_):
        pass

    def send_header(self, keyword, value):
        # libcurl also compares the response timestamp itself, even after a
        # 200 response. Every fixture database is a new revision, including
        # repairs of deliberately corrupt archives; never cache by timestamp.
        if keyword.lower() != "last-modified":
            super().send_header(keyword, value)

    def do_GET(self):
        # Fixtures rebuild the repository several times per second. Do not let
        # HTTP's one-second timestamp resolution hide a new fixture behind 304.
        if "If-Modified-Since" in self.headers:
            del self.headers["If-Modified-Since"]
        if self.path.rsplit("/", 1)[-1] in self.unavailable:
            self.send_error(503, "Deliberate regression-test failure")
        elif self.headers.get("Range", "").startswith("bytes="):
            # Pacman resumes its .part file with a normal HTTP range request.
            path = Path(self.translate_path(self.path))
            start = int(self.headers["Range"].split("=", 1)[1].split("-", 1)[0])
            size = path.stat().st_size
            if start >= size:
                self.send_error(416)
                return
            self.send_response(206)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size - start))
            self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
            self.end_headers()
            with path.open("rb") as source:
                source.seek(start)
                self.copyfile(source, self.wfile)
        else:
            super().do_GET()

    def copyfile(self, source, destination):
        try:
            while data := source.read(64 * 1024):
                destination.write(data)
                destination.flush()
                if self.path.endswith(".pkg.tar.gz"):
                    time.sleep(self.delay)
        except (BrokenPipeError, ConnectionResetError):
            pass


class Workflows:
    def __init__(self, base, helper, worker, controller=None):
        self.base, self.helper, self.worker = base, helper, worker
        self.controller = controller
        for name in ("root", "db", "cache", "etc", "tmp", "repo", "hooks"):
            (base / name).mkdir()
        (base / "pacman.log").touch()
        handler = functools.partial(Server, directory=str(base / "repo"))
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        port = self.server.server_address[1]
        (base / "pacman.conf").write_text(
            f"[options]\nRootDir = {base}/root\nDBPath = /var/lib/pacman\n"
            f"CacheDir = /var/cache/pacman/pkg\nLogFile = /var/log/pacman.log\n"
            f"HookDir = {base}/hooks\nArchitecture = auto\nSigLevel = Never\n"
            f"[flu-test]\nServer = http://127.0.0.1:{port}\n"
        )
        # The parent first created a private mount and PID namespace. Refuse to
        # bind anything if that isolation was lost; these paths would be live.
        assert os.getpid() == 1, "workflow runner must be namespace PID 1"
        assert os.readlink("/proc/self/ns/mnt") != os.environ["FLU_HOST_MOUNT_NS"]
        for source, target in (
            (base / "db", "/var/lib/pacman"),
            (base / "cache", "/var/cache/pacman/pkg"),
            (base / "etc", "/etc/pacman.d"),
            (base / "tmp", "/tmp"),
            (base / "pacman.log", "/var/log/pacman.log"),
            (base / "pacman.conf", "/etc/pacman.conf"),
        ):
            run(["mount", "--bind", source, target])
        self.checkdb = Path("/tmp/flufflinux-checkupdates-1000")
        self.checkdb.mkdir()
        self.state = base / "etc/flufflinux-update-state.json"
        self.policy = base / "etc/flufflinux-update-package-protection.json"
        self.policy.write_text(json.dumps({"protected": [], "warning": []}))
        stub = base / "systemctl"
        stub.write_text(
            "#!/usr/bin/python3\n"
            "import os, signal, subprocess, sys, time\n"
            f"worker = {str(worker)!r}\nbase = {str(base)!r}\n"
            "assert len(sys.argv) == 3 and sys.argv[2] == 'flufflinux-update.service'\n"
            "pidfile = base + '/worker.pid'\n"
            "if sys.argv[1] == 'start':\n"
            "    with open(base + '/worker.stdout', 'ab') as output:\n"
            "        child = subprocess.Popen([worker], stdout=output, stderr=output, start_new_session=True)\n"
            "    with open(pidfile, 'w') as file: file.write(str(child.pid))\n"
            "elif sys.argv[1] == 'stop':\n"
            "    pid = int(open(pidfile).read())\n"
            "    cmd = '/proc/' + str(pid) + '/cmdline'\n"
            "    if os.path.exists(cmd):\n"
            "        assert open(cmd, 'rb').read().split(b'\\0')[0] == worker.encode()\n"
            "        children = '/proc/' + str(pid) + '/task/' + str(pid) + '/children'\n"
            "        for child in open(children).read().split():\n"
            "            try: os.kill(int(child), signal.SIGTERM)\n"
            "            except ProcessLookupError: pass\n"
            "        time.sleep(0.3)\n"
            "        try: os.killpg(pid, signal.SIGTERM)\n"
            "        except ProcessLookupError: pass\n"
            "else: sys.exit(2)\n"
        )
        stub.chmod(0o755)
        run(["mount", "--bind", stub, "/usr/bin/systemctl"])
        if controller:
            run(["pacman-key", "--init"])
            # Root is already authorized inside this private fixture; replace
            # only the polkit launcher here to exercise the real controller.
            launcher = base / "pkexec"
            launcher.write_text(f"#!/bin/sh\necho request >> '{base}/polkit-requests'\nexport PKEXEC_UID=0\n\"$@\" > '{base}/helper-output' 2>&1\nstatus=$?\ncat '{base}/helper-output'\nexit $status\n")
            launcher.chmod(0o755)
            run(["mount", "--bind", launcher, "/usr/bin/pkexec"])
            run(["mount", "--bind", helper, "/usr/lib/flufflinux-update/flufflinux-update-helper"])
        self.results = []

    def pacman(self, *args, expected=0):
        return run(["/usr/bin/pacman", *args], expected=expected,
                   env={**os.environ, "LC_ALL": "C"})

    def installed(self, name):
        result = self.pacman("-Q", name, expected=None)
        return result.stdout.strip() if result.returncode == 0 else None

    def refresh(self, *packages):
        repo = self.base / "repo"
        for old in repo.glob("flu-test.db*"):
            old.unlink()
        for old in repo.glob("flu-test.files*"):
            old.unlink()
        run(["repo-add", repo / "flu-test.db.tar.gz", *packages])
        self.pacman("-Syy", "--noconfirm")
        local = self.checkdb / "local"
        if not local.exists():
            local.symlink_to("/var/lib/pacman/local", target_is_directory=True)
        self.pacman("--dbpath", self.checkdb, "-Syy", "--noconfirm")

    def plan(self, expected=None):
        return run([self.helper, self.checkdb], expected=expected,
                   env={**os.environ, "PKEXEC_UID": "1000"})

    def state_value(self):
        try:
            return json.loads(self.state.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def start(self):
        encoded = base64.urlsafe_b64encode(b"[]").decode()
        run([self.helper, "--install", "fixture", "fixture", "false", encoded])

    @staticmethod
    def sleep_inhibitors():
        result = run(["busctl", "--system", "--json=short", "call",
                      "org.freedesktop.login1", "/org/freedesktop/login1",
                      "org.freedesktop.login1.Manager", "ListInhibitors"])
        return [entry for entry in json.loads(result.stdout)["data"][0]
                if entry[1] == "org.flufflinux.update.worker"]

    def assert_sleep_inhibited(self):
        entries = self.sleep_inhibitors()
        assert len(entries) == 1, entries
        what, who, why, mode, uid, pid = entries[0]
        assert what == "sleep" and mode == "block" and uid == 0 and pid > 1, entries
        assert why == "Updating", entries

    def assert_sleep_released(self):
        until = time.monotonic() + 5
        while time.monotonic() < until:
            self.reap()
            if not self.sleep_inhibitors():
                return
            time.sleep(0.02)
        raise AssertionError(f"leaked sleep inhibitor: {self.sleep_inhibitors()}")

    def finish(self, *, timeout=30):
        snapshots = []
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            state = self.state_value()
            snapshots.append(state)
            if state.get("phase") in ("complete", "failed", "cancelled"):
                # Permit the worker to quit and reap adopted child processes.
                time.sleep(0.05)
                self.reap()
                self.assert_sleep_released()
                return state, snapshots
            time.sleep(0.01)
        raise AssertionError(f"worker timeout: {self.state_value()}")

    @staticmethod
    def reap():
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass

    def test(self, name, function):
        if getattr(self, "selected_test", None) and self.selected_test not in name:
            return
        started = time.monotonic()
        print(f"RUN {name}", flush=True)
        self.assert_sleep_released()
        details = function() or {}
        self.assert_sleep_released()
        result = {"test": name, "passed": True,
                  "seconds": round(time.monotonic() - started, 3), **details}
        self.results.append(result)
        print(f"PASS {name}: {json.dumps(details)}", flush=True)

    def replacement_and_update(self):
        repo = self.base / "repo"
        old = package(repo, "flu-test-old-calculator", "1-1")
        initial = package(repo, "flu-test-upgrade", "1-1")
        upgrade = package(repo, "flu-test-upgrade", "2-1", payload=os.urandom(8 * 1024 * 1024))
        replacement = package(repo, "flu-test-new-calculator", "1-1", metadata=[
            "replaces = flu-test-old-calculator",
        ])
        self.pacman("-U", "--noconfirm", old, initial)
        self.refresh(upgrade, replacement)
        plan = self.plan()
        assert "FLU_REPLACEMENT:flu-test-old-calculator|1-1|flu-test-new-calculator|1-1" in plan.stdout, plan.stdout
        assert "FLU_PLANNED_PACKAGE:flu-test-upgrade|2-1" in plan.stdout, plan.stdout
        assert f"FLU_PACKAGE_DOWNLOAD_SIZE:flu-test-upgrade|{upgrade.stat().st_size}" in plan.stdout, plan.stdout
        assert f"FLU_PACKAGE_DOWNLOAD_SIZE:flu-test-new-calculator|{replacement.stat().st_size}" in plan.stdout, plan.stdout
        assert self.installed("flu-test-old-calculator")
        assert self.installed("flu-test-upgrade") == "flu-test-upgrade 1-1"
        assert not self.installed("flu-test-new-calculator")
        Server.delay = 0.015
        self.start()
        state, snapshots = self.finish()
        Server.delay = 0
        assert state.get("phase") == "complete", state
        assert state["progress"] == 100, state
        assert self.installed("flu-test-upgrade") == "flu-test-upgrade 2-1"
        assert self.installed("flu-test-new-calculator")
        assert not self.installed("flu-test-old-calculator")
        assert any(s.get("phase") == "downloading" and 0 < s.get("progress", 0) < 100 for s in snapshots)
        assert any(s.get("phase") == "installing" for s in snapshots)
        assert list((self.base / "cache").glob("flu-test-upgrade-2-1*.pkg.tar.gz"))
        assert not (self.base / "db/db.lck").exists()
        return {"replacement": "replaces-only metadata", "phases": sorted({s.get("phase", "") for s in snapshots}),
                "download_progress_observed": True, "planner_did_not_install": True}

    def architecture_replacements(self, architecture, installer, *, swapped=False, count=1, foreign_only=False, only_replacements=False):
        # Payloads are plain data, so both configured architectures can be
        # exercised safely without emulating executable code from another CPU.
        config = self.base / "pacman.conf"
        original_config = config.read_text()
        config.write_text(original_config.replace("Architecture = auto", f"Architecture = {architecture}"))
        tag = f"flu-test-arch-{architecture}-{'installer' if installer else 'desktop'}-{int(swapped)}-{count}-{int(foreign_only)}-{int(only_replacements)}"
        repo = self.base / "repo"
        foreign = "aarch64" if architecture == "x86_64" else "x86_64"
        installed, incoming, accepted, rejected = [], [], [], []
        for i in range(count):
            old = f"{tag}-old-{i}"
            installed.append(package(repo, old, "1-1"))
            # Swap metadata deliberately: a package-name suffix is not an
            # architecture guarantee. The metadata alone must decide.
            for suffix, arch in [("fnrdp", "aarch64" if swapped else "x86_64"),
                                 ("fnrdp-aarch64", "x86_64" if swapped else "aarch64")]:
                name = f"{tag}-{i}-{suffix}"
                if foreign_only and arch == architecture:
                    continue
                incoming.append(package(repo, name, "1-1", arch=arch, metadata=[f"replaces = {old}"]))
                (accepted if arch == architecture else rejected).append(name)
        any_old, any_new = f"{tag}-any-old", f"{tag}-any-new"
        ordinary = f"{tag}-ordinary"
        installed.extend([package(repo, any_old, "1-1"), package(repo, ordinary, "1-1")])
        incoming.extend([package(repo, any_new, "1-1", arch="any", metadata=[f"replaces = {any_old}"]),
                         package(repo, ordinary, "1-1" if only_replacements else "2-1", arch=architecture)])
        accepted.append(any_new)
        try:
            self.pacman("-U", "--noconfirm", *installed)
            self.refresh(*incoming)
            plan = self.plan(expected=1)
            if only_replacements:
                run(["pacman-key", "--init"])
                checked = run([self.helper, "--check"], expected=1, env={**os.environ, "PKEXEC_UID": "1000"})
                assert "FLU_NO_UPDATES" not in checked.stdout, checked.stdout
                for name in accepted:
                    assert f"FLU_PLANNED_PACKAGE:{name}|" in checked.stdout, checked.stdout
                if self.controller:
                    model = json.loads(run([self.controller, "check"]).stdout)
                    assert model["checkComplete"] and model["updatesAvailable"] and not model["checkError"], model
                    visible = {p["newName"] for p in model["updatePackages"]}
                    assert set(accepted) <= visible and not set(rejected) & visible, model
            for name in accepted:
                assert f"FLU_PLANNED_PACKAGE:{name}|" in plan.stdout, plan.stdout
                assert f"FLU_PACKAGE_DOWNLOAD_SIZE:{name}|" in plan.stdout, plan.stdout
            for name in rejected:
                assert f"FLU_PLANNED_PACKAGE:{name}|" not in plan.stdout, plan.stdout
                assert not re.search(r"FLU_REPLACEMENT:[^\n]*\|" + re.escape(name) + r"\|", plan.stdout), plan.stdout
                # Confirm the planner sends n at each foreign candidate prompt.
                assert re.search(re.escape(f"/{name}") + r"\? \[Y/n\] n", plan.stdout), plan.stdout
            if installer:
                run(["pacman-key", "--init"])
                result = run([self.worker, "--installer-in-target"], expected=0)
                state = json.loads(result.stdout.splitlines()[-1])["state"]
            else:
                self.start()
                state, _ = self.finish(timeout=120)
            assert state["phase"] == "complete", state
            assert state["total_packages"] == len(accepted) + (not only_replacements), state
            for name in accepted:
                assert self.installed(name), name
            for name in rejected:
                assert not self.installed(name), name
            for i in range(count):
                assert bool(self.installed(f"{tag}-old-{i}")) == foreign_only
            assert not self.installed(any_old)
            assert self.installed(ordinary) == f"{ordinary} {'1-1' if only_replacements else '2-1'}"
            log = (self.base / "etc/flufflinux-update.log").read_text()
            for name in rejected:
                assert f"[replacement architecture skipped in preview] {name}" in log, log
                # No foreign candidate is downloaded even when it was offered first.
                assert not list((self.base / "cache").glob(f"{name}-*-{foreign}.pkg.tar.gz"))
            self.pacman("-Dk")
            cleanup = [*accepted, ordinary]
            if foreign_only:
                cleanup.extend(f"{tag}-old-{i}" for i in range(count))
            self.pacman("-R", "--noconfirm", *cleanup)
            return {"architecture": architecture, "installer": installer,
                    "accepted_native": len(accepted)-1, "accepted_any": True,
                    "rejected_foreign": len(rejected), "misleading_suffixes": swapped,
                    "foreign_only_keeps_original": foreign_only}
        finally:
            config.write_text(original_config)

    def shared_replacements(self, extra):
        # Both FNRDP builds replace two installed packages in one transaction.
        repo = self.base / "repo"
        pairs = {"fnrdp": ["krdp", "remmina"],
                 "flufflinux-login-manager": ["plasma-login-manager"],
                 "flufflinux-plasma-nm": ["plasma-nm"]}
        native = run(["pacman-conf", "Architecture"]).stdout.strip()
        assert native in ("x86_64", "aarch64")
        old = [name for names in pairs.values() for name in names]
        installed = [package(repo, name, "1-1") for name in old]
        incoming, accepted, rejected = [], [], []
        # Rebuilt archives have new checksums. Give each scenario a distinct
        # release so Pacman never reuses the other scenario's cached payload.
        version = "2026.12-3" if extra else "2026.12-2"
        for name, removed in pairs.items():
            for arch, suffix in (("x86_64", ""), ("aarch64", "-aarch64")):
                target = name + suffix
                incoming.append(package(repo, target, version, arch=arch, metadata=[
                    *(f"replaces = {item}" for item in removed), f"conflict = {removed[0]}"]))
                (accepted if arch == native else rejected).append(target)
        for i in range(extra):
            name = f"flu-test-independent-package-{i:04}"
            installed.append(package(repo, name, "2026.11-1"))
            incoming.append(package(repo, name, "2026.12-2", arch="any"))
            accepted.append(name)
        self.pacman("-U", "--noconfirm", *installed)
        self.refresh(*incoming)
        plan = self.plan(expected=1).stdout
        for targets, answer in ((accepted, "y"), (rejected, "n")):
            for target, removed in zip(targets, pairs.values()):
                for name in removed:
                    assert f"Replace {name} with flu-test/{target}? [Y/n] {answer}" in plan, plan[:2000]
        preview = json.loads(run([self.controller, "check"]).stdout)["updatePackages"]
        assert {item["newName"] for item in preview} == set(accepted)
        assert {item["name"] for item in preview} >= set(old)
        encoded_size = len(base64.urlsafe_b64encode(json.dumps(preview, separators=(",", ":")).encode()))
        if extra:
            assert encoded_size > 131072, encoded_size
        model = json.loads(run([self.controller, "install"]).stdout)
        assert model["installPhase"] == "complete", (model["installError"], encoded_size)
        state = self.state_value()
        assert state["updates"] == preview and state["total_packages"] == len(accepted)
        names = set(self.pacman("-Qq").stdout.splitlines())
        assert names >= set(accepted) and names.isdisjoint(old + rejected)
        for name in rejected:
            assert not list((self.base / "cache").glob(f"{name}-{version}-*.pkg.tar.gz"))
        self.pacman("-Dk")
        self.pacman("-R", "--noconfirm", *accepted)
        self.reap()
        return {"native": native, "replacements": 4, "installed_targets": len(accepted),
                "legacy_argument_bytes": encoded_size, "foreign_declined": rejected}

    def invalid_preview(self):
        before = self.state_value()
        for invalid in ("", "{}", "[", "[]" + " " * (8 * 1024 * 1024)):
            run([self.helper, "--install", "0", "0", "false"], input=invalid, expected=2)
            assert self.state_value() == before
        return {"malformed_and_oversized_rejected_before_start": True}

    def no_eligible_replacement(self, architecture):
        config = self.base / "pacman.conf"
        original = config.read_text()
        config.write_text(original.replace("Architecture = auto", f"Architecture = {architecture}"))
        old_name = f"flu-test-no-native-{architecture}"
        new_name = old_name + "-foreign"
        foreign = "aarch64" if architecture == "x86_64" else "x86_64"
        repo = self.base / "repo"
        try:
            self.pacman("-U", "--noconfirm", package(repo, old_name, "1-1"))
            self.refresh(package(repo, new_name, "1-1", arch=foreign, metadata=[f"replaces = {old_name}"]))
            self.plan(expected=0)
            run(["pacman-key", "--init"])
            checked = run([self.helper, "--check"], env={**os.environ, "PKEXEC_UID": "1000"})
            assert "FLU_NO_UPDATES" in checked.stdout, checked.stdout
            if self.controller:
                model = json.loads(run([self.controller, "check"]).stdout)
                assert model["checkComplete"] and not model["updatesAvailable"] and not model["checkError"], model
            self.start()
            state, _ = self.finish()
            assert state["phase"] == "complete" and state["total_packages"] == 0, state
            assert self.installed(old_name) and not self.installed(new_name)
            self.pacman("-R", "--noconfirm", old_name)
            return {"architecture": architecture, "original_kept": True, "no_false_update_offer": True}
        finally:
            config.write_text(original)

    def provider_menus(self, arch, installer):
        # Combine consecutive menus with real replacement and removal prompts.
        # The candidate numbers deliberately have no architecture suffix.
        config = self.base / "pacman.conf"
        previous = config.read_text()
        config.write_text(previous.replace("Architecture = auto", f"Architecture = {arch}"))
        repo = self.base / "repo"
        other = "aarch64" if arch == "x86_64" else "x86_64"
        tag = f"flu-test-menu-{arch}-{int(installer)}"
        client, old, blocker = [f"{tag}-{name}" for name in ("client", "old", "blocker")]
        installed = [package(repo, name, "1-1") for name in (client, old, blocker)]
        incoming, wanted, rejected = [], [], []
        constraints = [f"conflict = {blocker}"]
        for i in range(24):
            virtual = f"{tag}-virtual-{i}"
            constraints.append(f"depend = {virtual}")
            options = [(arch, other, "any"), (other, arch, "any"),
                       ("any", arch, other), (other, other, "any")][i % 4]
            selected = next(j for j, cpu in enumerate(options) if cpu != other)
            for j, cpu in enumerate(options):
                name = f"{tag}-provider-{i}-{j}"
                incoming.append(package(repo, name, "1-1", arch=cpu, metadata=[f"provides = {virtual}"]))
                (wanted if j == selected else rejected).append(name)
        for cpu in (other, arch):
            name = f"{tag}-replace-{cpu}"
            incoming.append(package(repo, name, "1-1", arch=cpu, metadata=[f"replaces = {old}"]))
            (wanted if cpu == arch else rejected).append(name)
        incoming.append(package(repo, client, "2-1", metadata=constraints))
        wanted.append(client)
        try:
            self.pacman("-U", "--noconfirm", *installed)
            self.refresh(*incoming)
            for kind, code in (("protected", 20), ("warning", 21), ("automatic", 23)):
                self.policy.write_text(json.dumps({"protected": [blocker] if kind == "protected" else [],
                                                   "warning": [blocker] if kind == "warning" else []}))
                self.plan(expected=code)
                assert bool(self.installed(blocker)) == (kind != "automatic")
            plan = self.plan(expected=1).stdout
            assert plan.count("Enter a number") == 24 and "Proceed with installation?" in plan, plan
            assert set(re.findall(r"FLU_PLANNED_PACKAGE:([^|]+)\|", plan)) == set(wanted), plan
            assert self.installed(old) and self.installed(client) == f"{client} 1-1"
            if installer:
                run(["pacman-key", "--init"])
                result = run([self.worker, "--installer-in-target"])
                state = json.loads(result.stdout.splitlines()[-1])["state"]
            else:
                if self.controller:
                    model = json.loads(run([self.controller, "check"]).stdout)
                    assert model["checkComplete"] and model["updatesAvailable"] and not model["checkError"], model
                    assert {p["newName"] for p in model["updatePackages"]} == set(wanted), model
                self.start()
                state, _ = self.finish(timeout=60)
            log = (self.base / "etc/flufflinux-update.log").read_text()
            assert state["phase"] == "complete" and log.count("Enter a number") == 48, log
            assert not self.installed(old) and self.installed(client) == f"{client} 2-1"
            assert all(self.installed(name) for name in wanted)
            for name in rejected:
                assert not self.installed(name) and not list((self.base / "cache").glob(f"{name}-*.pkg.tar.gz")), name
            self.pacman("-Dk")
            self.pacman("-R", "--noconfirm", *wanted)
            return {"providers_per_phase": 24, "rejected": len(rejected), "installer": installer}
        finally:
            config.write_text(previous)

    def unavailable_providers(self):
        repo = self.base / "repo"
        client = "flu-test-unsatisfied"
        old = package(repo, client, "1-1")
        new = package(repo, client, "2-1", metadata=["depend = flu-test-missing"])
        foreign = "aarch64" if os.uname().machine != "aarch64" else "x86_64"
        choices = [package(repo, f"flu-test-wrong-{i}", "1-1", arch=foreign,
                           metadata=["provides = flu-test-missing"]) for i in range(2)]
        self.pacman("-U", "--noconfirm", old)
        for count, reason in enumerate(("unexpected-question", "unresolved-preview", "provider-selection")):
            self.refresh(new, *choices[:count])
            plan = self.plan(expected=25).stdout
            assert f"FLU_TRANSACTION_SUMMARY_ABORT:{reason}" in plan, plan
            assert self.installed(client) == f"{client} 1-1"
            assert not (self.checkdb / "db.lck").exists()
            self.start()
            state, _ = self.finish()
            assert state["phase"] == "failed" and state["error"] == "TRANSACTION_PREPARE_FAILED", state
            assert not list((self.base / "cache").glob("flu-test-wrong-*.pkg.tar.gz"))
            assert self.installed(client) == f"{client} 1-1"
        self.pacman("-R", "--noconfirm", client)

    def incompatible_ordinary_upgrade(self):
        repo = self.base / "repo"
        old = package(repo, "flu-test-incompatible-upgrade", "1-1")
        new = package(repo, "flu-test-incompatible-upgrade", "2-1", arch="x86_64" if os.uname().machine != "x86_64" else "aarch64",
                      metadata=["replaces = unrelated-package"])
        self.pacman("-U", "--noconfirm", old)
        self.refresh(new)
        self.start()
        state, _ = self.finish()
        assert state["phase"] == "failed", state
        assert self.installed("flu-test-incompatible-upgrade") == "flu-test-incompatible-upgrade 1-1"
        self.pacman("-R", "--noconfirm", "flu-test-incompatible-upgrade")
        return {"ordinary_incompatible_upgrade_not_silently_skipped": True}

    def dependency_policy(self, kind):
        repo = self.base / "repo"
        library = package(repo, "flu-test-library", "1-1")
        newer = package(repo, "flu-test-library", "2-1")
        blocker = package(repo, "flu-test-blocker", "1-1", metadata=["depend = flu-test-library=1-1"])
        self.pacman("-U", "--noconfirm", library, blocker)
        self.refresh(newer)
        self.policy.write_text(json.dumps({"protected": ["flu-test-blocker"] if kind == "protected" else [],
                                          "warning": ["flu-test-blocker"] if kind == "warning" else []}))
        code = {"protected": 20, "warning": 21, "autoremove": 23}[kind]
        result = self.plan(expected=code)
        marker = {"protected": "FLU_PROTECTED_REMOVAL", "warning": "FLU_WARNING_DEPENDENCY",
                  "autoremove": "FLU_AUTOREMOVED"}[kind]
        assert f"{marker}:flu-test-blocker" in result.stdout, result.stdout
        assert bool(self.installed("flu-test-blocker")) == (kind != "autoremove")
        assert self.installed("flu-test-library") == "flu-test-library 1-1"
        assert not (self.checkdb / "db.lck").exists()
        if kind != "autoremove":
            run([self.helper, "--remove-package", "flu-test-blocker"])
        self.pacman("-R", "--noconfirm", "flu-test-library")
        return {"exit_code": code, "marker": marker}

    def file_conflict(self):
        repo = self.base / "repo"
        initial = package(repo, "flu-test-conflict", "1-1")
        files = {f"usr/share/flu-test/unmanaged-{i:03}": b"packaged replacement"
                 for i in range(100)}
        files["usr/share/flu-test/unmanaged with spaces"] = b"packaged replacement"
        files["usr/share/flu-test/unmanaged-link"] = b"packaged replacement"
        upgrade = package(repo, "flu-test-conflict", "2-1", files=files)
        self.pacman("-U", "--noconfirm", initial)
        for name in files:
            original = self.base / "root" / name
            if name.endswith("-link"):
                original.symlink_to("unmanaged-000")
            else:
                original.write_bytes(b"preserve me")
        existing_backup = self.base / "root/usr/share/flu-test/unmanaged-000.preupdate12345"
        existing_backup.write_bytes(b"existing backup")
        self.refresh(upgrade)
        self.start()
        state, _ = self.finish(timeout=120)
        assert state.get("phase") == "complete", state
        assert self.installed("flu-test-conflict") == "flu-test-conflict 2-1"
        log = (self.base / "etc/flufflinux-update.log").read_text()
        assert log.count("[installation]") == 2, log
        assert log.count("[file conflict recovered]") == len(files), log
        for name in files:
            original = self.base / "root" / name
            backups = [p for p in original.parent.glob(original.name + ".preupdate*")
                       if p != existing_backup]
            assert len(backups) == 1, (name, backups)
            if name.endswith("-link"):
                assert backups[0].is_symlink() and os.readlink(backups[0]) == "unmanaged-000"
            else:
                assert backups[0].read_bytes() == b"preserve me"
            assert original.read_bytes() == b"packaged replacement"
        assert existing_backup.read_bytes() == b"existing backup"
        assert not (self.base / "db/db.lck").exists()
        return {"preserved_files": len(files), "single_installation_retry": True,
                "spaces_and_symlinks": True, "existing_backup_unchanged": True}

    def direct_conflict_policy(self, kind):
        repo = self.base / "repo"
        name = f"flu-test-direct-{kind}"
        blocker_name = f"{name}-blocker"
        initial = package(repo, name, "1-1")
        blocker = package(repo, blocker_name, "1-1")
        newer = package(repo, name, "2-1", metadata=[f"conflict = {blocker_name}"])
        self.pacman("-U", "--noconfirm", initial, blocker)
        self.refresh(newer)
        self.policy.write_text(json.dumps({"protected": [blocker_name] if kind == "protected" else [],
                                          "warning": [blocker_name] if kind == "warning" else []}))
        code = {"protected": 20, "warning": 21, "autoremove": 23}[kind]
        result = self.plan(expected=code)
        marker = {"protected": "FLU_PROTECTED_REMOVAL", "warning": "FLU_WARNING_REMOVAL",
                  "autoremove": "FLU_AUTOREMOVED"}[kind]
        assert f"{marker}:{blocker_name}" in result.stdout, result.stdout
        assert bool(self.installed(blocker_name)) == (kind != "autoremove")
        assert self.installed(name) == f"{name} 1-1"
        if kind != "autoremove":
            run([self.helper, "--remove-package", blocker_name])
        self.pacman("-R", "--noconfirm", name)
        return {"exit_code": code, "marker": marker, "planner_did_not_install": True}

    def verified_vendor_conflicts(self):
        # All keys, databases and packages live inside this disposable mount
        # namespace. Never import fixture keys into the machine's keyring.
        home = self.base / "etc/gnupg"
        home.mkdir(mode=0o700, exist_ok=True)
        run(["pacman-key", "--init"])
        gpg = ["gpg", "--homedir", home, "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
        run([*gpg, "--quick-generate-key", "FLU conflict fixture", "ed25519", "sign", "0"])
        listing = run([*gpg, "--with-colons", "--list-keys", "FLU conflict fixture"]).stdout
        fingerprint = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
        untrusted_home = self.base / "untrusted-key"
        untrusted_home.mkdir(mode=0o700)
        untrusted_gpg = ["gpg", "--homedir", untrusted_home, "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
        run([*untrusted_gpg, "--quick-generate-key", "Untrusted fixture", "ed25519", "sign", "0"])
        public_key = run([*untrusted_gpg, "--armor", "--export"]).stdout
        run([*gpg, "--import"], input=public_key)
        config = self.base / "pacman.conf"
        original = config.read_text()
        repo = self.base / "repo"
        results = []
        try:
            scenarios = [
                ("prefix", "fluffnet", "flufflinux-test-prefix", "Other", True, "protected", True),
                ("packager", "fluffnet", "vendor-test-author", "FluffNet LLC", True, "protected", True),
                ("warning", "fluffnet", "flufflinux-test-warning", "Other", True, "warning", True),
                ("unsigned", "fluffnet", "flufflinux-test-unsigned", "Other", False, "protected", False),
                ("foreign", "flu-test", "flufflinux-test-foreign", "FluffNet LLC", True, "protected", False),
                ("ineligible", "fluffnet", "vendor-test-ineligible", "FluffNet LLC impostor", True, "protected", False),
                ("tampered", "fluffnet", "flufflinux-test-tampered", "Other", True, "protected", False),
                ("missing-signature", "fluffnet", "flufflinux-test-nosig", "Other", True, "protected", False),
                ("database-tampered", "fluffnet", "flufflinux-test-baddb", "Other", True, "protected", False),
                ("untrusted-package", "fluffnet", "flufflinux-test-untrusted", "Other", True, "protected", False),
            ]
            for label, repository, name, author, signed, policy, allowed in scenarios:
                config.write_text(original.replace("[flu-test]", f"[{repository}]"))
                blocker = f"vendor-blocker-{label}"
                old = package(repo, name, "1-1")
                blocked = package(repo, blocker, "1-1")
                self.pacman("-U", "--noconfirm", old, blocked)
                new = package(repo, name, "2-1", packager=author, metadata=[f"conflict = {blocker}"])
                if signed and label != "missing-signature":
                    run([*(untrusted_gpg if label == "untrusted-package" else gpg), "--detach-sign", new])
                for path in repo.glob(f"{repository}.db*"):
                    path.unlink()
                for path in repo.glob(f"{repository}.files*"):
                    path.unlink()
                run(["repo-add", *(["-s", "-k", fingerprint] if signed else []), repo / f"{repository}.db.tar.gz", new],
                    env={**os.environ, "GNUPGHOME": str(home)})
                if label == "tampered":
                    with new.open("ab") as archive:
                        archive.write(b"tampered")
                if label == "database-tampered":
                    with (repo / f"{repository}.db.tar.gz").open("ab") as archive:
                        archive.write(b"tampered")
                self.pacman("-Syy", "--noconfirm")
                local = self.checkdb / "local"
                if not local.exists():
                    local.symlink_to("/var/lib/pacman/local", target_is_directory=True)
                self.pacman("--dbpath", self.checkdb, "-Syy", "--noconfirm")
                self.policy.write_text(json.dumps({"protected": [blocker] if policy == "protected" else [],
                                                  "warning": [blocker] if policy == "warning" else []}))
                result = self.plan(expected=1 if allowed else 20)
                if allowed:
                    assert f"FLU_PLANNED_PACKAGE:{name}|2-1" in result.stdout, result.stdout
                assert self.installed(blocker), result.stdout
                assert self.installed(name) == f"{name} 1-1", result.stdout
                if allowed:
                    self.start()
                    state, _ = self.finish(timeout=90)
                    assert state.get("phase") == "complete", (state, (self.base / "etc/flufflinux-update.log").read_text())
                    assert not self.installed(blocker)
                    assert self.installed(name) == f"{name} 2-1"
                else:
                    assert f"FLU_PROTECTED_REMOVAL:{blocker}" in result.stdout, result.stdout
                    self.start()
                    state, _ = self.finish(timeout=90)
                    assert state.get("phase") == "failed", state
                    assert self.installed(blocker), state
                    assert self.installed(name) == f"{name} 1-1", state
                    self.pacman("-R", "--noconfirm", blocker)
                self.pacman("-R", "--noconfirm", name)
                results.append(label)
        finally:
            config.write_text(original)
        return {"scenarios": results, "protected_packages_preserved_during_check": True}

    def mixed_dependency_policy(self):
        repo = self.base / "repo"
        initial = package(repo, "flu-test-mixed", "1-1")
        newer = package(repo, "flu-test-mixed", "2-1")
        automatic = package(repo, "flu-test-a-automatic", "1-1", metadata=["depend = flu-test-mixed=1-1"])
        protected = package(repo, "flu-test-z-protected", "1-1", metadata=["depend = flu-test-mixed=1-1"])
        self.pacman("-U", "--noconfirm", initial, automatic, protected)
        self.refresh(newer)
        self.policy.write_text(json.dumps({"protected": ["flu-test-z-protected"], "warning": []}))
        result = self.plan(expected=20)
        assert "FLU_PROTECTED_REMOVAL:flu-test-z-protected" in result.stdout, result.stdout
        assert self.installed("flu-test-a-automatic")
        assert self.installed("flu-test-z-protected")
        self.pacman("-R", "--noconfirm", "flu-test-a-automatic", "flu-test-z-protected", "flu-test-mixed")
        return {"protected_precedes_automatic": True, "no_packages_removed": True}

    def owned_file_conflict(self, kind):
        repo = self.base / "repo"
        owner = package(repo, f"flu-test-{kind}-owner", "1-1", files={"usr/share/flu-test/owned": b"keep owner"})
        other = package(repo, f"flu-test-{kind}-a-automatic", "1-1", files={"usr/share/flu-test/other-owned": b"keep other owner"})
        initial = package(repo, f"flu-test-{kind}-owned-conflict", "1-1")
        newer = package(repo, f"flu-test-{kind}-owned-conflict", "2-1", files={
            "usr/share/flu-test/owned": b"conflicting payload",
            "usr/share/flu-test/other-owned": b"new other payload",
            "usr/share/flu-test/aaa-unmanaged": b"new"})
        self.pacman("-U", "--noconfirm", owner, other, initial)
        unmanaged = self.base / "root/usr/share/flu-test/aaa-unmanaged"
        unmanaged.write_bytes(b"leave entire batch unchanged")
        self.refresh(newer)
        self.policy.write_text(json.dumps({"protected": [f"flu-test-{kind}-owner"] if kind == "protected" else [],
                                          "warning": [f"flu-test-{kind}-owner"] if kind == "warning" else []}))
        self.start()
        state, _ = self.finish()
        original = self.base / "root/usr/share/flu-test/owned"
        if kind != "automatic":
            assert state["phase"] == "failed", state
            assert state["error"] == kind.upper() + "_FILE_OWNER", state
            assert state["recovery_package"] == f"flu-test-{kind}-owner", state
            assert original.read_bytes() == b"keep owner"
            assert unmanaged.read_bytes() == b"leave entire batch unchanged"
            assert not list(original.parent.glob("owned.preupdate*"))
            assert not list(unmanaged.parent.glob("aaa-unmanaged.preupdate*"))
            assert self.installed(f"flu-test-{kind}-owner")
            assert self.installed(f"flu-test-{kind}-a-automatic")
            assert self.installed(f"flu-test-{kind}-owned-conflict") == f"flu-test-{kind}-owned-conflict 1-1"
            if kind == "protected":
                return {"protected_blocks_entire_batch": True, "no_files_moved": True}
            # The existing warning confirmation removes the selected package
            # through the helper, then checks and starts a fresh installation.
            run([self.helper, "--remove-package", f"flu-test-{kind}-owner"])
            self.plan()
            self.start()
            state, _ = self.finish()
        assert state["phase"] == "complete", state
        assert not self.installed(f"flu-test-{kind}-owner")
        assert not self.installed(f"flu-test-{kind}-a-automatic")
        assert self.installed(f"flu-test-{kind}-owned-conflict") == f"flu-test-{kind}-owned-conflict 2-1"
        assert original.read_bytes() == b"conflicting payload"
        assert not list(original.parent.glob("owned.preupdate*"))
        backups = list(unmanaged.parent.glob("aaa-unmanaged.preupdate*"))
        assert len(backups) == 1 and backups[0].read_bytes() == b"leave entire batch unchanged"
        assert unmanaged.read_bytes() == b"new"
        assert not (self.base / "db/db.lck").exists()
        backups[0].unlink()
        self.pacman("-R", "--noconfirm", f"flu-test-{kind}-owned-conflict")
        return {"owners_removed_through_pacman": True, "updated_successfully": True,
                "unmanaged_file_preserved": True, "warning_required_consent": kind == "warning"}

    def file_recovery_guards(self):
        # Only the private namespace sees this command shim. It isolates guard
        # failures without mutating the live Pacman database or package files.
        shim = self.base / "pacman-file-guards"
        modefile = self.base / "file-guard-mode"
        original = self.base / "root/usr/share/flu-test/guard-file"
        counter = self.base / "file-guard-count"
        shim.write_text(
            "#!/usr/bin/python3\nimport sys\nfrom pathlib import Path\n"
            f"mode=Path({str(modefile)!r}).read_text()\npath=Path({str(original)!r})\n"
            f"counter=Path({str(counter)!r})\n"
            "args=sys.argv[1:]\n"
            "if '-Syup' in args or '--downloadonly' in args: sys.exit(0)\n"
            "if '-Q' in args: print('fixture 1-1'); sys.exit(0)\n"
            "if '-Qo' in args:\n"
            "    if mode == 'ambiguous': print('error: ownership query unavailable'); sys.exit(1)\n"
            "    print(f'error: No package owns {path}'); sys.exit(1)\n"
            "if '-Syu' not in args: sys.exit(1)\n"
            "n=int(counter.read_text())+1; counter.write_text(str(n))\n"
            "if mode == 'readonly' and n == 2: sys.exit(0)\n"
            "if mode == 'repeated' and n == 2: path.write_bytes(b'recreated')\n"
            "if mode == 'locked': Path('/var/lib/pacman/db.lck').write_text('other transaction')\n"
            "print('error: failed to commit transaction (conflicting files)')\n"
            "print(f'fixture: {path} exists in filesystem')\n"
            "print('Errors occurred, no packages were upgraded.')\nsys.exit(1)\n")
        shim.chmod(0o755)
        run(["mount", "--bind", shim, "/usr/bin/pacman"])
        try:
            for mode, diagnostic in [("ambiguous", "ownership check rejected"),
                                     ("locked", "cannot acquire database lock"),
                                     ("directory", "not a regular file"),
                                     ("repeated", "conflict returned after preservation"),
                                     ("readonly", None)]:
                original.parent.mkdir(parents=True, exist_ok=True)
                if mode == "directory":
                    original.mkdir()
                    (original / "keep").write_bytes(b"keep directory")
                else:
                    original.write_bytes(b"preserve me")
                modefile.write_text(mode)
                counter.write_text("0")
                self.state.write_text(json.dumps({"phase": "starting"}))
                observer = None
                if mode == "readonly":
                    observer = subprocess.Popen([sys.executable, "-c",
                        "import ctypes,time; ctypes.CDLL(None).prctl(15,b'pacman',0,0,0); time.sleep(120)"])
                    time.sleep(0.1)
                try:
                    run([self.worker])
                    state, _ = self.finish()
                    log = (self.base / "etc/flufflinux-update.log").read_text()
                    if diagnostic:
                        assert state["phase"] == "failed" and diagnostic in log, (state, log)
                    else:
                        assert state["phase"] == "complete", (state, log)
                    backups = list(original.parent.glob("guard-file.preupdate*"))
                    if mode in ("repeated", "readonly"):
                        assert len(backups) == 1 and backups[0].read_bytes() == b"preserve me"
                        assert counter.read_text() == "2"
                    else:
                        assert not backups and counter.read_text() == "1"
                    if mode == "locked":
                        assert (self.base / "db/db.lck").read_text() == "other transaction"
                    else:
                        assert not (self.base / "db/db.lck").exists()
                finally:
                    if observer:
                        observer.terminate()
                        observer.wait()
                    (self.base / "db/db.lck").unlink(missing_ok=True)
                    if original.is_dir():
                        (original / "keep").unlink()
                        original.rmdir()
                    else:
                        original.unlink(missing_ok=True)
                    for backup in original.parent.glob("guard-file.preupdate*"):
                        backup.unlink()
            return {"ambiguous_ownership_rejected": True, "existing_lock_preserved": True,
                    "directories_untouched": True, "recurring_path_stops_retry": True,
                    "readonly_process_does_not_block_recovery": True}
        finally:
            run(["umount", "/usr/bin/pacman"])

    def record_current_update(self):
        run([self.helper, "--record-current-update"])
        value = json.loads((self.base / "etc/lastupdate.json").read_text())
        assert len(value["last_successful_system_update"]) >= 24, value
        return {"existing_lastupdate_contract": True}

    def desktop_controller(self):
        repo = self.base / "repo"
        first = package(repo, "flu-test-controller", "1-1")
        newer = package(repo, "flu-test-controller", "2-1")
        old = package(repo, "flu-test-controller-old", "1-1")
        replacement = package(repo, "flu-test-controller-new", "1-1", metadata=["replaces = flu-test-controller-old"])
        self.pacman("-U", "--noconfirm", first, old)
        self.policy.write_text(json.dumps({"protected": [], "warning": []}))
        self.refresh(newer, replacement)
        requests = self.base / "polkit-requests"
        before = len(requests.read_text().splitlines()) if requests.exists() else 0
        model = json.loads(run([self.controller, "check"]).stdout)
        assert len(requests.read_text().splitlines()) == before + 1
        assert model["checkComplete"] and model["updatesAvailable"], {
            "model": model,
            "pacman_query": self.pacman("-Qu", "--dbpath", "/tmp/flufflinux-checkupdates-0", expected=None).stdout,
            "checkupdates_query": run(["checkupdates", "--nosync", "--nocolor"], expected=None,
                env={**os.environ, "CHECKUPDATES_DB": "/tmp/flufflinux-checkupdates-0", "LC_ALL": "C"}).stdout,
            "installed": self.installed("flu-test-controller"),
        }
        assert model["checkError"] == "", model
        assert any(p["newName"] == "flu-test-controller-new" for p in model["updatePackages"]), model
        assert self.installed("flu-test-controller") == "flu-test-controller 1-1"
        model = json.loads(run([self.controller, "install"]).stdout)
        assert model["installPhase"] == "complete", model
        assert model["installationSuccessNotice"], model
        assert not model["updatesAvailable"], model
        assert self.installed("flu-test-controller") == "flu-test-controller 2-1"
        assert self.installed("flu-test-controller-new")
        assert not self.installed("flu-test-controller-old")
        self.reap()
        return {"single_authorized_check_and_planner": True, "replacement_visible": True,
                "controller_started_worker": True, "completion_presented": True}

    def overdue_trustdb(self):
        # Let the unprivileged probe traverse the isolated test root.
        self.base.chmod(0o755)
        local = self.checkdb / "local"
        if not local.exists():
            local.symlink_to("/var/lib/pacman/local", target_is_directory=True)
        home = self.base / "etc/gnupg"
        gpg = ["gpg", "--homedir", home, "--batch", "--pinentry-mode", "loopback", "--passphrase", ""]
        config = self.base / "pacman.conf"
        original = config.read_text()
        repo = self.base / "repo"
        old = package(repo, "flu-test-trustdb", "1-1")
        new = package(repo, "flu-test-trustdb", "2-1")
        self.pacman("-U", "--noconfirm", old)
        run([*gpg, "--detach-sign", new])
        for path in repo.glob("flu-test.db*"):
            path.unlink()
        run(["repo-add", "--sign", repo / "flu-test.db.tar.gz", new], env={**os.environ, "GNUPGHOME": str(home)})
        self.pacman("-Syy", "--noconfirm")
        config.write_text(original.replace("SigLevel = Never", "SigLevel = Required TrustedOnly"))
        try:
            self.pacman("--dbpath", self.checkdb, "-Syy", "--noconfirm")
            past = str(int(time.time()) - 2 * 86400) + "!"
            run([*gpg, "--faked-system-time", past, "--quick-generate-key", "Overdue trust fixture", "ed25519", "sign", "1d"])
            run([*gpg, "--faked-system-time", past, "--yes", "--check-trustdb"])
            listing = run([*gpg, "--no-auto-check-trustdb", "--with-colons", "--list-keys"]).stdout
            trust = next(line.split(":") for line in listing.splitlines() if line.startswith("tru:"))
            assert 0 < int(trust[4]) < time.time(), trust
            query = ["setpriv", "--reuid=1000", "--regid=1000", "--clear-groups", "pacman", "-Qu", "--dbpath", self.checkdb]
            before = run(query, expected=None, env={**os.environ, "LC_ALL": "C"})
            assert "missing required signature" in before.stdout, before.stdout
            requests = self.base / "polkit-requests"
            count = len(requests.read_text().splitlines()) if requests.exists() else 0
            model = json.loads(run([self.controller, "check"]).stdout)
            assert model["checkComplete"] and not model["checkError"], (model, (self.base / "helper-output").read_text())
            assert model["updatesAvailable"], model
            assert len(requests.read_text().splitlines()) == count + 1
            after = run(query, expected=None, env={**os.environ, "LC_ALL": "C"})
            assert "missing required signature" not in after.stdout, after.stdout
            config.write_text(original)
            installed = self.installed("flu-test-trustdb")
            assert installed == "flu-test-trustdb 1-1", installed
            return {"real_overdue_trustdb_reproduced": True, "single_polkit_request": True, "no_installation": True}
        finally:
            config.write_text(original)

    def cancellation(self):
        repo = self.base / "repo"
        initial = package(repo, "flu-test-cancel", "1-1")
        newer = package(repo, "flu-test-cancel", "2-1", payload=os.urandom(8 * 1024 * 1024))
        self.pacman("-U", "--noconfirm", initial)
        self.refresh(newer)
        Server.delay = 0.04
        (self.base / "db/db.lck").touch()
        self.start()
        until = time.monotonic() + 20
        while time.monotonic() < until:
            state = self.state_value()
            if state.get("phase") == "downloading" and state.get("downloaded_bytes", 0) > 0:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("no in-progress download to cancel")
        self.assert_sleep_inhibited()
        # A live Pacman transaction is protected; neither another planner nor
        # a package-removal request may delete its lock or modify the database.
        assert (self.base / "db/db.lck").exists()
        self.plan(expected=3)
        run([self.helper, "--remove-package", "flu-test-cancel"], expected=3)
        assert (self.base / "db/db.lck").exists()
        run([self.helper, "--cancel"])
        state = self.state_value()
        assert state["phase"] == "cancelled", state
        assert self.installed("flu-test-cancel") == "flu-test-cancel 1-1"
        assert not (self.base / "db/db.lck").exists()
        self.assert_sleep_released()
        Server.delay = 0
        self.reap()
        # Resume through the same public helper interface, using partial cache.
        self.start()
        state, _ = self.finish()
        assert state["phase"] == "complete", state
        assert self.installed("flu-test-cancel") == "flu-test-cancel 2-1"
        run([self.helper, "--cancel"], expected=4)
        return {"cancelled_without_installing": True, "resume_completed": True,
                "cancel_outside_download_rejected": True, "live_pacman_protected": True,
                "ownerless_stale_lock_cleared": True, "sleep_lock_released_on_cancel": True}

    def sleep_inhibition(self):
        repo = self.base / "repo"
        initial = package(repo, "flu-test-sleep", "1-1")
        newer = package(repo, "flu-test-sleep", "2-1", payload=os.urandom(8 * 1024 * 1024))
        self.pacman("-U", "--noconfirm", initial)
        self.refresh(newer)
        Server.delay = 0.04
        self.start()
        until = time.monotonic() + 20
        while time.monotonic() < until:
            state = self.state_value()
            if state.get("phase") == "downloading" and state.get("downloaded_bytes", 0) > 0:
                break
            time.sleep(0.02)
        else:
            raise AssertionError(f"no protected download: {self.state_value()}")
        # Query the VM's real logind, not a fake D-Bus service. There is no UI
        # process in this scenario: the background worker owns the protection.
        self.assert_sleep_inhibited()
        worker_pid = int((self.base / "worker.pid").read_text())
        assert Path(f"/proc/{worker_pid}/exe").resolve() == self.worker
        # Only our isolated fixture process group is killed. Kernel descriptor
        # cleanup must release the inhibitor even without running Rust Drop.
        os.killpg(worker_pid, signal.SIGKILL)
        self.assert_sleep_released()
        # Reap Pacman as well as the worker before retrying. Closing the
        # worker's descriptor can precede delivery of SIGKILL to its child.
        until = time.monotonic() + 5
        while time.monotonic() < until:
            self.reap()
            try:
                os.killpg(worker_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("isolated worker process group did not exit")
        assert self.installed("flu-test-sleep") == "flu-test-sleep 1-1"
        Server.delay = 0
        self.start()
        state, _ = self.finish()
        assert state["phase"] == "complete", state
        assert self.installed("flu-test-sleep") == "flu-test-sleep 2-1"
        log = (self.base / "etc/flufflinux-update.log").read_text()
        assert log.index("[sleep inhibition acquired]") < log.index("[transaction preparation]")
        assert log.index("[installation]") < log.index("[sleep inhibition released]")
        return {"native_logind_block_sleep": True, "no_gui_required": True,
                "released_after_sigkill": True, "held_for_entire_update": True,
                "released_after_success": True}

    def sleep_inhibitor_failure(self):
        repo = self.base / "repo"
        initial = package(repo, "flu-test-no-inhibitor", "1-1")
        newer = package(repo, "flu-test-no-inhibitor", "2-1")
        self.pacman("-U", "--noconfirm", initial)
        self.refresh(newer)
        before = (self.base / "pacman.log").read_bytes()
        # Use the standard D-Bus address environment, not a production test
        # switch. The missing socket simulates an unavailable system bus.
        self.state.write_text(json.dumps({"phase": "starting"}))
        run([self.worker], env={**os.environ,
            "DBUS_SYSTEM_BUS_ADDRESS": f"unix:path={self.base}/missing-bus"})
        state, _ = self.finish()
        assert state["phase"] == "failed", state
        assert state["error"] == "SLEEP_INHIBITOR_FAILED", state
        assert (self.base / "pacman.log").read_bytes() == before
        assert self.installed("flu-test-no-inhibitor") == "flu-test-no-inhibitor 1-1"
        assert not list((self.base / "cache").glob("flu-test-no-inhibitor-2-1*"))
        assert "[sleep inhibition failed]" in (self.base / "etc/flufflinux-update.log").read_text()
        return {"unavailable_logind_fails_closed": True, "pacman_not_started": True}

    def failed_download(self):
        repo = self.base / "repo"
        initial = package(repo, "flu-test-network", "1-1")
        newer = package(repo, "flu-test-network", "2-1")
        self.pacman("-U", "--noconfirm", initial)
        self.refresh(newer)
        Server.unavailable.add(newer.name)
        self.start()
        state, _ = self.finish()
        Server.unavailable.clear()
        assert state["phase"] == "failed", state
        assert state["error"] == "REPOSITORY_UNAVAILABLE", state
        assert self.installed("flu-test-network") == "flu-test-network 1-1"
        assert not (self.base / "db/db.lck").exists()
        return {"error": state["error"], "installed_version_unchanged": True}

    def operational_failure(self, kind):
        """Real Pacman failures; only fixture mounts, archives and keys change."""
        repo = self.base / "repo"
        name = f"flu-test-error-{kind}"
        initial = package(repo, name, "1-1")
        newer = package(repo, name, "2-1", payload=os.urandom(256 * 1024))
        self.pacman("-U", "--noconfirm", initial)
        self.refresh(newer)
        config = self.base / "pacman.conf"
        saved_config = config.read_text()
        mounted = None
        corrupted = None
        expected = {"signature": "SIGNATURE_INVALID", "storage": "INSUFFICIENT_STORAGE",
                    "storage-install": "INSUFFICIENT_STORAGE",
                    "database": "DATABASE_INVALID", "archive": "PACKAGE_CORRUPTED",
                    "filesystem": "DATABASE_LOCKED", "network": "NETWORK_FAILED"}[kind]
        try:
            if kind == "signature":
                # Private /etc/pacman.d/gnupg, never the VM's keyring.
                run(["pacman-key", "--init"])
                Path(str(newer) + ".sig").write_bytes(b"invalid signature test data\n")
                config.write_text(saved_config.replace("SigLevel = Never", "SigLevel = Required DatabaseOptional"))
            elif kind == "storage":
                mounted = "/var/cache/pacman/pkg"
                run(["mount", "-t", "tmpfs", "-o", "size=64k", "tmpfs", mounted])
                (Path(mounted) / "full").write_bytes(b"x" * 65536)
            elif kind == "storage-install":
                mounted = self.base / "root"
                run(["mount", "-t", "tmpfs", "-o", "size=128k", "tmpfs", mounted])
                config.write_text(saved_config.replace("[options]", "[options]\nCheckSpace"))
            elif kind == "database":
                corrupted = repo / "flu-test.db.tar.gz"
                original = corrupted.read_bytes()
                corrupted.write_bytes(b"not a package database\n")
                (self.checkdb / "sync/flu-test.db").write_bytes(corrupted.read_bytes())
                plan = self.plan(expected=1)
                assert "Unrecognized archive format" in plan.stdout, plan.stdout
                assert not any(marker in plan.stdout for marker in
                    ("FLU_AUTOREMOV", "FLU_WARNING", "FLU_PROTECTED")), plan.stdout
            elif kind == "archive":
                data = bytearray(newer.read_bytes())
                data[len(data) // 2] ^= 0xff
                newer.write_bytes(data)
            elif kind == "filesystem":
                # Pacman hides EROFS behind "unable to lock database" here;
                # the UI must not claim another process is definitely running.
                mounted = "/var/lib/pacman"
                run(["mount", "--bind", self.base / "db", mounted])
                run(["mount", "-o", "remount,bind,ro", mounted])
            elif kind == "network":
                # Reserve a local port without listening: deterministic refusal,
                # no external DNS or public repository involved.
                import socket
                port = socket.socket()
                port.bind(("127.0.0.1", 0))
                config.write_text(saved_config.replace(str(self.server.server_address[1]), str(port.getsockname()[1])))
            self.start()
            state, _ = self.finish()
            assert state["phase"] == "failed" and state["error"] == expected, state
            assert not state.get("recovery_notice_type"), state
            assert not state.get("security_failure_category"), state
            assert self.installed(name) == f"{name} 1-1"
            if self.controller and kind in ("database", "network"):
                model = json.loads(run([self.controller, "check"]).stdout)
                assert model["checkError"] and "unknown error" not in model["checkError"], model
                assert not model["updatesAvailable"] and not model["signingKeySecurityError"], model
                assert not model["recoveryDialogType"] and not model["recoveryActionState"], model
                assert not model["recoveryNotice"], model
            log = (self.base / "etc/flufflinux-update.log").read_text()
            assert "[file conflict recovered]" not in log
            if kind == "storage-install":
                assert "[installation]" in log, log
            return {"error": expected, "real_pacman": True,
                    "no_removal_or_key_recovery": True, "installed_version_unchanged": True}
        finally:
            if mounted:
                run(["umount", mounted])
            if corrupted:
                corrupted.write_bytes(original)
            config.write_text(saved_config)
            if kind == "network":
                port.close()
            # Put only the fixture's databases back in a healthy state.
            self.pacman("-Syy", "--noconfirm")

    def mirror_fallback(self):
        import socket
        repo = self.base / "repo"
        name = "flu-test-mirror-fallback"
        initial = package(repo, name, "1-1")
        newer = package(repo, name, "2-1")
        self.pacman("-U", "--noconfirm", initial)
        self.refresh(newer)
        config = self.base / "pacman.conf"
        saved = config.read_text()
        port = socket.socket()
        port.bind(("127.0.0.1", 0))
        config.write_text(saved.replace("[flu-test]", f"[flu-test]\nServer = http://127.0.0.1:{port.getsockname()[1]}"))
        try:
            if self.controller:
                model = json.loads(run([self.controller, "check"]).stdout)
                assert not model["checkError"] and model["updatesAvailable"], model
            (self.base / "db/sync/flu-test.db").write_bytes(b"old broken database\n")
            self.start()
            state, _ = self.finish()
            assert state["phase"] == "complete", state
            assert self.installed(name) == f"{name} 2-1"
            log = (self.base / "etc/flufflinux-update.log").read_text()
            assert "Failed to connect" in log, log
            return {"failed_first_mirror": True, "successful_fallback_not_rejected": True,
                    "successful_database_refresh_not_rejected": True}
        finally:
            config.write_text(saved)
            port.close()

    def operational_removal_guards(self):
        """Adversarial mixed diagnostics may never authorize package removal.

        Only this namespace's Pacman executable is overlaid. The real helper
        and worker run unchanged; any unexpected command is recorded/rejected.
        """
        shim = self.base / "pacman-errors"
        calls = self.base / "pacman-error-calls"
        transcript = self.base / "pacman-error-output"
        shim.write_text(
            "#!/usr/bin/python3\nimport sys\nfrom pathlib import Path\n"
            f"with Path({str(calls)!r}).open('a') as f: f.write(repr(sys.argv[1:]) + '\\n')\n"
            f"print(Path({str(transcript)!r}).read_text(), flush=True)\nsys.exit(1)\n")
        shim.chmod(0o755)
        self.policy.write_text(json.dumps({"protected": [], "warning": []}))
        run(["mount", "--bind", shim, "/usr/bin/pacman"])
        try:
            for cause in ("No space left on device", "invalid or corrupted database",
                          "invalid or corrupted package (PGP signature)", "Could not resolve host"):
                for conflict in (":: new and old are in conflict. Remove old? [y/N]",
                                 ":: installing new breaks dependency 'new=1' required by old"):
                    calls.write_text("")
                    transcript.write_text(f"error: {cause}\n{conflict}\n")
                    result = self.plan()
                    assert result.returncode not in (0, 20, 21, 22, 23, 24), result.stdout
                    assert not any(marker in result.stdout for marker in
                        ("FLU_AUTOREMOV", "FLU_WARNING", "FLU_PROTECTED", "FLU_SIGNING_KEY")), result.stdout
                    invoked = calls.read_text().splitlines()
                    assert len(invoked) == 1 and "'-Su'" in invoked[0], invoked
            # A bare phrase in an unrelated error is not a dependency report.
            calls.write_text("")
            transcript.write_text("error: service required by old is unavailable\n")
            self.plan(expected=1)
            assert not any("-R" in line for line in calls.read_text().splitlines())
            return {"mixed_diagnostics": 8, "no_removal_calls": True,
                    "unrelated_required_by_not_a_dependency": True}
        finally:
            run(["umount", "/usr/bin/pacman"])

    def reboot_detection(self, terminal=False):
        marker = self.base / "etc/flufflinux-update-reboot.json"
        modules = self.base / "loaded-modules"
        modules.write_text("")
        uname = self.base / "uname-fixture"
        uname.write_text("#!/bin/sh\necho flu-test-release\n")
        uname.chmod(0o755)
        tree = self.base / "module-tree/flu-test-release"
        tree.mkdir(parents=True, exist_ok=True)
        (tree / "pkgbase").write_text("linux\n")
        config = Path("/etc/pacman.conf")
        original_config = config.read_text()
        if terminal:
            # Overlay all hook executables and payloads inside the existing
            # private namespace. No host packages or system hooks are touched.
            upper, work = self.base / "terminal-usr", self.base / "terminal-work"
            upper.mkdir(); work.mkdir()
            run(["mount", "-t", "overlay", "overlay", "-o",
                 f"lowerdir=/usr,upperdir={upper},workdir={work}", "/usr"])
            import shutil
            shutil.copy2(self.worker, "/usr/lib/flufflinux-update/flufflinux-update-worker")
            hookdir = Path("/usr/share/libalpm/hooks")
            for hook in hookdir.glob("*.hook"):
                hook.unlink()
            for hook in (Path(__file__).resolve().parents[1] / "src/hooks").glob("*.hook"):
                shutil.copy2(hook, hookdir / hook.name)
            config.write_text(original_config.replace(f"RootDir = {self.base}/root", "RootDir = /"))
        modinfo = self.base / "modinfo-fixture"
        mapping = self.base / "module-paths.json"
        mapping.write_text("{}")
        modinfo.write_text("#!/usr/bin/python3\nimport json,sys\n"
                           + f"paths=json.load(open({str(mapping)!r}))\n"
                           + "print(paths.get(sys.argv[-1], '/usr/share/flu-test/unowned-module'))\n")
        modinfo.chmod(0o755)
        run(["mount", "--bind", modinfo, "/usr/bin/modinfo"])
        run(["mount", "--bind", modules, "/proc/modules"])
        run(["mount", "--bind", uname, "/usr/bin/uname"])
        run(["mount", "--bind", tree.parent, "/usr/lib/modules"])
        cases = [("linux-lts", "", None), ("linux", "", True),
                 ("nvidia-dkms", "", None), ("nvidia-dkms", "nvidia", True),
                 ("zfs-dkms", "", None), ("zfs-dkms", "zfs", True),
                 ("virtualbox-host-dkms", "vboxdrv", False), ("kwin", "", False),
                 ("flu-test-nvidia-driver", "nvidia", True),
                 ("flu-test-zfs-driver", "zfs", True),
                 ("flu-test-external-driver", "test_extra", False)]
        try:
            for index, (name, module, blocked) in enumerate(cases):
                marker.unlink(missing_ok=True)
                modules.write_text(module + " 1 0 - Live 0\n" if module else "")
                mapping.write_text("{}")
                if name.startswith("flu-test-"):
                    prefix = Path("/") if terminal else self.base / "root"
                    mapping.write_text(json.dumps({module: str(prefix / "usr/share/flu-test" / name)}))
                    missing = "zfs" if module == "nvidia" else "nvidia" if module == "zfs" else "unowned_extra"
                    modules.write_text("".join(item + " 1 0 - Live 0\n" for item in [module, missing]))
                old = package(self.base / "repo", name, f"{index*2+1+(100 if terminal else 0)}-1")
                new = package(self.base / "repo", name, f"{index*2+2+(100 if terminal else 0)}-1")
                self.pacman("-U", "--noconfirm", old)
                self.refresh(new)
                process = None
                if name == "kwin":
                    process = subprocess.Popen([sys.executable, "-c", "import ctypes,time; ctypes.CDLL(None).prctl(15,b'kwin_wayland',0,0,0); time.sleep(120)"])
                    time.sleep(.2)
                try:
                    marker.unlink(missing_ok=True)
                    if terminal:
                        result = self.pacman("-Syu", "--noconfirm")
                        assert "00-flufflinux-update-reboot.hook" in result.stdout, result.stdout
                        assert "zz-flufflinux-update-reboot.hook" in result.stdout, result.stdout
                    else:
                        self.start()
                        state, _ = self.finish()
                        assert state["phase"] == "complete", state
                    if blocked is None:
                        assert not marker.exists(), (name, module, marker.read_text())
                    else:
                        value = json.loads(marker.read_text())
                        assert value["blocked"] is blocked and value["recommended"], (name, module, value)
                        if terminal and name == "linux" and self.controller:
                            self.base.chmod(0o755)
                            (self.base / "tmp").chmod(0o1777)
                            output = self.base / "terminal-observer"
                            output.mkdir(mode=0o777)
                            output.chmod(0o777)
                            command = ["runuser", "-u", pwd.getpwuid(1000).pw_name, "--", "dbus-run-session", "--",
                                       sys.executable, Path(__file__).with_name("reboot_terminal_observer.py"),
                                       "--notifier", self.worker.with_name("flufflinux-update-notifier"),
                                       "--controller", self.controller, "--output", output]
                            if os.environ.get("FLU_REBOOT_VISUAL") == "1":
                                command.append("--visual")
                            run(command)
                finally:
                    if process:
                        process.terminate(); process.wait()
            if terminal:
                marker.write_text(json.dumps({"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "blocked": True, "recommended": True}))
                self.pacman("-U", "--noconfirm", package(self.base / "repo", "flu-test-terminal-unrestricted", "1-1"))
                assert json.loads(marker.read_text())["blocked"]
                # A failing pre-hook must not veto the transaction.
                hook = Path("/usr/share/libalpm/hooks/00-flufflinux-update-reboot.hook")
                hook.write_text(hook.read_text().replace("/usr/lib/flufflinux-update/flufflinux-update-worker --reboot-before", "/usr/bin/false"))
                self.pacman("-U", "--noconfirm", package(self.base / "repo", "flu-test-terminal-unrestricted", "2-1"))
            return {"terminal": terminal, "active_kernel": True, "inactive_kernel_ignored": True,
                    "nvidia_and_zfs_only_when_loaded": True, "other_modules_and_kwin_advisory": True, "mixed_owned_and_unowned_module_batches": True}
        finally:
            marker.unlink(missing_ok=True)
            for path in ["/usr/bin/modinfo", "/proc/modules", "/usr/bin/uname", "/usr/lib/modules"]:
                run(["umount", path])
            if terminal:
                config.write_text(original_config)
                run(["umount", "-l", "/usr"])

    def reboot_hook_lifecycle(self):
        marker = self.base / "etc/flufflinux-update-reboot.json"
        pending = self.base / "etc/flufflinux-update-reboot-before.json"
        name = "flu-test-hook-lifecycle"
        old = package(self.base / "repo", name, "1-1")
        new = package(self.base / "repo", name, "2-1")
        # Keep an installed base package when removing the watched component.
        # Pacman -Q returns failure for a completely empty synthetic database.
        anchor = package(self.base / "repo", "flu-test-hook-base", "1-1")
        self.pacman("-U", "--noconfirm", anchor, old)

        def before(critical=True):
            run([self.worker, "--reboot-before"])
            snapshot = json.loads(pending.read_text())
            # Hardware/ownership detection is covered separately. Use a
            # disposable package to exercise snapshot consumption and retention.
            snapshot["watched"] = {name: critical}
            pending.write_text(json.dumps(snapshot))
            return snapshot

        def after():
            run([self.worker, "--reboot-after"])
            assert not pending.exists(), "post-hook did not consume its snapshot"

        try:
            marker.unlink(missing_ok=True)
            before()
            after()
            assert not marker.exists(), "unchanged package triggered a restart"
            before()
            self.pacman("-U", "--noconfirm", new)
            after()
            saved = marker.read_bytes()
            assert json.loads(saved)["blocked"]
            after()
            assert marker.read_bytes() == saved, "repeated post-hook changed the marker"
            before(critical=False)
            self.pacman("-U", "--noconfirm", package(self.base / "repo", name, "3-1"))
            after()
            assert json.loads(marker.read_text())["blocked"], "advisory update downgraded a block"
            marker.unlink()
            before()
            self.pacman("-R", "--noconfirm", name)
            after()
            assert json.loads(marker.read_text())["blocked"], "removal of an active component was missed"
            marker.unlink()
            self.pacman("-U", "--noconfirm", old)
            snapshot = before()
            failed = self.pacman("-U", "--noconfirm", self.base / "missing-package.pkg.tar.gz", expected=None)
            assert failed.returncode != 0
            after()
            assert not marker.exists(), "failed transaction triggered a restart"
            for field, value in [("transaction", "another-pacman"), ("boot_id", "previous-boot")]:
                snapshot = before()
                snapshot["versions"][name] = "outdated"
                snapshot[field] = value
                pending.write_text(json.dumps(snapshot))
                after()
                assert not marker.exists(), field
            pending.write_text("invalid json")
            after()
            assert not marker.exists()
            snapshot = before()
            snapshot["versions"] = []
            pending.write_text(json.dumps(snapshot))
            after()
            assert not marker.exists()
            # Failed database reads must neither erase a valid requirement nor
            # turn a missing version list into a false package-removal warning.
            snapshot = before()
            marker.write_text(json.dumps({"boot_id": snapshot["boot_id"], "blocked": True, "recommended": True}))
            saved = marker.read_bytes()
            failing = self.base / "pacman-reboot-failure"
            failing.write_text("#!/bin/sh\nexit 1\n")
            failing.chmod(0o755)
            run(["mount", "--bind", failing, "/usr/bin/pacman"])
            try:
                after()
                assert marker.read_bytes() == saved
                pending.write_text(json.dumps(snapshot))
                run([self.worker, "--reboot-before"])
                assert not pending.exists()
                assert marker.read_bytes() == saved
            finally:
                run(["umount", "/usr/bin/pacman"])
            return {"unchanged_and_failed_transactions_ignored": True,
                    "active_component_removal_detected": True,
                    "stale_boot_parent_and_malformed_snapshots_ignored": True,
                    "post_hook_idempotent": True, "critical_marker_never_downgraded": True,
                    "query_errors_nonblocking_and_preserve_marker": True}
        finally:
            marker.unlink(missing_ok=True)
            pending.unlink(missing_ok=True)

    def reboot_gate(self):
        marker = self.base / "etc/flufflinux-update-reboot.json"
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        try:
            marker.write_text(json.dumps({"boot_id": boot, "recommended": True, "blocked": True}))
            rejected = run([self.helper, "--install", "0", "0", "false", "W10="], expected=25)
            assert "REBOOT_REQUIRED" in rejected.stdout
            run([self.worker])
            assert self.state_value()["error"] == "REBOOT_REQUIRED"
            # Checking remains available even when installations are blocked.
            self.refresh(package(self.base / "repo", "flu-test-reboot", "1-1"))
            assert "REBOOT_REQUIRED" not in self.plan().stdout
        finally:
            marker.unlink(missing_ok=True)
        return {"helper_blocks": True, "worker_blocks": True, "checking_allowed": True}

    def installer_target(self):
        # Build a disposable chroot with a copy-on-write view of system tools.
        # All mounts are private to this fixture's mount namespace.
        run(["pacman-key", "--init"])
        repo = self.base / "repo"
        old = package(repo, "flu-test-target", "1-1")
        new = package(repo, "flu-test-target", "2-1")
        self.pacman("-U", "--noconfirm", old)
        self.refresh(new)
        root = self.base / "root"
        upper = self.base / "target-usr"
        (root / "usr").rename(upper)
        (root / "usr").mkdir()
        work = self.base / "overlay-work"
        work.mkdir()
        run(["mount", "--bind", root, root])
        run(["mount", "-t", "overlay", "overlay", "-o", f"lowerdir=/usr,upperdir={upper},workdir={work}", root / "usr"])
        for name in ("bin", "sbin", "lib", "lib64"):
            (root / name).symlink_to("usr/" + ("bin" if name in ("bin", "sbin") else "lib"))
        for name in ("etc", "dev", "proc", "sys", "run", "tmp", "root", "var/log", "var/lib/pacman", "var/cache/pacman/pkg", "etc/pacman.d"):
            (root / name).mkdir(parents=True, exist_ok=True)
        for source, target in [(self.base / "db", "var/lib/pacman"), (self.base / "cache", "var/cache/pacman/pkg"), (self.base / "etc", "etc/pacman.d")]:
            run(["mount", "--bind", source, root / target])
        (root / "etc/pacman.conf").write_text((self.base / "pacman.conf").read_text().replace(f"RootDir = {root}", "RootDir = /").replace(f"HookDir = {self.base}/hooks", "HookDir = /etc/pacman.d/hooks"))
        (root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/bash\n")
        (root / "etc/group").write_text("root:x:0:\n")
        (root / "etc/mtab").symlink_to("/proc/self/mounts")
        (root / "usr/lib/flufflinux-update").mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copy2(self.worker, root / "usr/lib/flufflinux-update/flufflinux-update-worker")
        for hook in (Path(__file__).resolve().parents[1] / "src/hooks").glob("*.hook"):
            shutil.copy2(hook, root / "usr/share/libalpm/hooks" / hook.name)
        protocol = root / "usr/share/flufflinux-update"
        protocol.mkdir(parents=True, exist_ok=True)
        (protocol / "installer-protocol-version").write_text("1\n")
        runner = self.worker
        result = run([runner, "--installer", "--target-root", root], expected=None)
        assert result.returncode == 0, result.stdout
        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        assert events[-1]["code"] == 0, events
        assert (root / "usr/share/flu-test/flu-test-target").read_text() == "2-1"
        assert not Path("/usr/share/flu-test/flu-test-target").exists()
        missing = run([runner, "--installer"], expected=1)
        assert "Usage:" in missing.stdout
        invalid = run([runner, "--installer", "--target-root", "/"], expected=1)
        assert "running system" in invalid.stdout
        return {"real_arch_chroot": True, "target_only_updated": True, "host_root_rejected": True}

    def installer_mode(self):
        run(["pacman-key", "--init"])
        repo = self.base / "repo"
        old = package(repo, "flu-test-installer", "1-1")
        blocker = package(repo, "flu-test-installer-blocker", "1-1")
        new = package(repo, "flu-test-installer", "2-1", metadata=["conflict = flu-test-installer-blocker"])
        self.pacman("-U", "--noconfirm", old, blocker)
        self.refresh(new)
        self.policy.write_text(json.dumps({"protected": ["flu-test-installer-blocker"], "warning": []}))
        result = run([self.worker, "--installer-in-target"])
        events = [json.loads(line) for line in result.stdout.splitlines()]
        assert events[-1]["event"] == "finished" and events[-1]["code"] == 0, events
        assert all(e["protocol"] == 1 for e in events)
        assert self.installed("flu-test-installer") == "flu-test-installer 2-1"
        assert not self.installed("flu-test-installer-blocker")
        # A second invocation must succeed without packages to upgrade.
        repeat = run([self.worker, "--installer-in-target"])
        assert json.loads(repeat.stdout.splitlines()[-1])["code"] == 0
        assert (self.base / "etc/lastupdate.json").exists()
        # Missing database signatures must still fail, even in installer mode.
        config = self.base / "pacman.conf"
        original = config.read_text()
        config.write_text(original.replace("SigLevel = Never", "SigLevel = Required TrustedOnly"))
        try:
            failed = run([self.worker, "--installer-in-target"], expected=1)
            final = json.loads(failed.stdout.splitlines()[-1])
            assert final["code"] == 1 and final["state"]["phase"] == "failed", final
        finally:
            config.write_text(original)
        assert self.installed("flu-test-installer") == "flu-test-installer 2-1"
        newer = package(repo, "flu-test-installer", "3-1")
        self.refresh(newer)
        Server.unavailable.add(newer.name)
        try:
            failed = run([self.worker, "--installer-in-target"], expected=1)
            final = json.loads(failed.stdout.splitlines()[-1])
            assert final["code"] == 1 and final["state"]["failed_phase"] == "downloading", final
            assert self.installed("flu-test-installer") == "flu-test-installer 2-1"
        finally:
            Server.unavailable.discard(newer.name)
        return {"protected_conflict_approved": True, "no_updates_exit_zero": True,
                "signature_failure_exit_one": True, "download_failure_exit_one": True,
                "json_protocol": True}

    def guards(self):
        invalid = run([self.helper, "/tmp/flufflinux-checkupdates-9999"], expected=2,
                      env={**os.environ, "PKEXEC_UID": "1000"})
        assert "invalid database path" in invalid.stdout
        self.policy.write_text("invalid JSON")
        repo = self.base / "repo"
        library = package(repo, "flu-test-guard", "1-1")
        newer = package(repo, "flu-test-guard", "2-1")
        blocker = package(repo, "flu-test-guard-blocker", "1-1", metadata=["depend = flu-test-guard=1-1"])
        self.pacman("-U", "--noconfirm", library, blocker)
        self.refresh(newer)
        result = self.plan(expected=20)
        assert "FLU_PROTECTED_REMOVAL:flu-test-guard-blocker" in result.stdout
        assert self.installed("flu-test-guard-blocker")
        return {"wrong_uid_database_rejected": True, "invalid_policy_fails_closed": True}


def child(args):
    # Private propagation is set before the first bind, including /tmp.
    run(["mount", "--make-rprivate", "/"])
    base = Path(tempfile.mkdtemp(prefix="flu-pacman-workflows-", dir=args.parent))
    tests = Workflows(base, args.helper, args.worker, args.controller)
    tests.selected_test = args.only
    success = False
    try:
        tests.test("reject invalid installation preview", tests.invalid_preview)
        if args.controller:
            for extra in (0, 640):
                tests.test(f"shared replacements with {extra} ordinary upgrades",
                           lambda n=extra: tests.shared_replacements(n))
        tests.test("update, install, replacement, download and progress", tests.replacement_and_update)
        for architecture in ("x86_64", "aarch64"):
            for installer in (False, True):
                tests.test(f"provider menus: {architecture}, installer={installer}",
                           lambda a=architecture, i=installer: tests.provider_menus(a, i))
                for swapped in (False, True):
                    tests.test(f"architecture replacements: {architecture}, installer={installer}, swapped={swapped}",
                        lambda a=architecture, i=installer, s=swapped: tests.architecture_replacements(a, i, swapped=s))
            tests.test(f"architecture replacements: {architecture}, no ordinary upgrades",
                lambda a=architecture: tests.architecture_replacements(a, False, only_replacements=True))
            tests.test(f"architecture replacements: {architecture}, nothing eligible",
                lambda a=architecture: tests.no_eligible_replacement(a))
            tests.test(f"architecture replacements: {architecture}, foreign only",
                lambda a=architecture: tests.architecture_replacements(a, False, foreign_only=True))
            tests.test(f"architecture replacements: {architecture}, stress 32 replacements",
                lambda a=architecture: tests.architecture_replacements(a, False, count=32))
        tests.test("provider menus: missing or incompatible", tests.unavailable_providers)
        tests.test("architecture guard: incompatible ordinary upgrade", tests.incompatible_ordinary_upgrade)
        for kind in ("protected", "warning", "autoremove"):
            tests.test(f"dependency conflict: {kind}", lambda kind=kind: tests.dependency_policy(kind))
        for kind in ("protected", "warning", "autoremove"):
            tests.test(f"direct package conflict: {kind}", lambda kind=kind: tests.direct_conflict_policy(kind))
        tests.test("mixed dependency safety priority", tests.mixed_dependency_policy)
        tests.test("signature-verified vendor package conflicts", tests.verified_vendor_conflicts)
        tests.test("unmanaged file conflict and preservation", tests.file_conflict)
        for kind in ("automatic", "warning", "protected"):
            tests.test(f"package-owned file conflict: {kind}", lambda kind=kind: tests.owned_file_conflict(kind))
        tests.test("file conflict recovery guards", tests.file_recovery_guards)
        tests.test("download cancellation and resume", tests.cancellation)
        tests.test("download connection failure", tests.failed_download)
        for kind in ("network", "signature", "storage", "storage-install", "database", "archive", "filesystem"):
            tests.test(f"operational failure: {kind}", lambda kind=kind: tests.operational_failure(kind))
        tests.test("operational failures never authorize removal", tests.operational_removal_guards)
        tests.test("mirror fallback remains successful", tests.mirror_fallback)
        tests.test("native sleep inhibition lifetime", tests.sleep_inhibition)
        tests.test("unavailable sleep inhibitor fails closed", tests.sleep_inhibitor_failure)
        tests.test("planner path and policy guards", tests.guards)
        tests.test("initial update timestamp", tests.record_current_update)
        tests.test("reboot active component detection", tests.reboot_detection)
        tests.test("reboot installation gate", tests.reboot_gate)
        tests.test("reboot hook lifecycle", tests.reboot_hook_lifecycle)
        tests.test("reboot terminal pacman hooks", lambda: tests.reboot_detection(terminal=True))
        tests.test("installer mode", tests.installer_mode)
        tests.test("installer target chroot", tests.installer_target)
        if args.controller:
            tests.test("complete desktop controller workflow", tests.desktop_controller)
            tests.test("overdue trustdb with one authorization", tests.overdue_trustdb)
        success = True
    finally:
        report = {"passed": success, "fixture": str(base), "tests": tests.results}
        Path(args.output).write_text(json.dumps(report, indent=2) + "\n")
        tests.server.shutdown()
        tests.reap()
    return 0 if success else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helper", type=Path, required=True)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--controller", type=Path)
    parser.add_argument("--only", help="Run scenarios containing this text")
    parser.add_argument("--parent", type=Path, default=Path.cwd())
    parser.add_argument("--namespace-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.helper, args.worker = args.helper.resolve(strict=True), args.worker.resolve(strict=True)
    if args.controller:
        args.controller = args.controller.resolve(strict=True)
    args.output, args.parent = args.output.resolve(), args.parent.resolve(strict=True)
    if os.geteuid() != 0:
        parser.error("run with sudo on a disposable Linux development machine")
    if args.namespace_child:
        return child(args)
    env = {**os.environ, "FLU_HOST_MOUNT_NS": os.readlink("/proc/self/ns/mnt")}
    command = ["unshare", "--mount", "--pid", "--fork", "--kill-child", "--mount-proc",
               sys.executable, str(Path(__file__).resolve()), *sys.argv[1:], "--namespace-child"]
    return subprocess.call(command, env=env)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
