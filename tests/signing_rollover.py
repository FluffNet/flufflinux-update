#!/usr/bin/env python3
"""Test signed FluffNet rollover with the production controller, helper and worker."""

import http.server
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time

from pacman_workflows import Workflows, package, run


def serve_certificate(base, primary, certificate):
    # Only the private network and mount namespaces see this HTTPS origin.
    hosts = base / "hosts"
    hosts.write_text("127.0.0.1 localhost fluffnet.org\n")
    run(["mount", "--bind", hosts, "/etc/hosts"])
    ca, leaf = base / "ca.pem", base / "leaf.pem"
    ca_key, key = base / "ca.key", base / "leaf.key"
    request, extensions = base / "leaf.csr", base / "extensions"
    extensions.write_text("subjectAltName=DNS:fluffnet.org\nextendedKeyUsage=serverAuth\n")
    run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=FLU test CA", "-addext", "basicConstraints=critical,CA:TRUE",
         "-keyout", ca_key, "-out", ca])
    run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=fluffnet.org",
         "-keyout", key, "-out", request])
    run(["openssl", "x509", "-req", "-in", request, "-CA", ca, "-CAkey", ca_key,
         "-CAcreateserial", "-days", "1", "-extfile", extensions, "-out", leaf])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(leaf, key)
    os.environ["SSL_CERT_FILE"] = str(ca)
    prefix = "/flufflinux-fnrepo/packages/flufflinux-signing-key."
    files = {prefix + "fingerprint": (primary + "\n").encode(), prefix + "asc": certificate}
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path not in files:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(files[self.path])))
            self.end_headers()
            self.wfile.write(files[self.path])

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 443), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return requests, list(files)


def exercise(flow, scenario):
    worker_only = scenario.startswith("worker-")
    scenario = scenario.removeprefix("worker-")
    base = flow.base
    home = base / "signer"
    home.mkdir(mode=0o700)

    def gpg(*args, days=0):
        command = ["gpg", "--homedir", home, "--batch", "--pinentry-mode", "loopback",
                   "--passphrase", ""]
        if days:
            command.extend(["--faked-system-time", str(int(time.time()) - days * 86400)])
        return run([*command, *args]).stdout

    def fingerprints():
        listing = gpg("--with-colons", "--list-options", "show-unusable-subkeys", "--list-keys")
        return [line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:")]

    # The machine went offline before hooks could deliver the June certificate.
    gpg("--quick-gen-key", "FLU fixture <test@localhost.invalid>", "ed25519", "cert", "5y", days=140)
    primary = fingerprints()[0]
    gpg("--quick-add-key", primary, "ed25519", "sign", "90d", days=135)
    old = fingerprints()[1]
    stale = gpg("--armor", "--export", primary)
    (base / "may.asc").write_text(stale)
    with (base / "etc/gnupg/gpg.conf").open("a") as config:
        config.write("\nno-auto-key-retrieve\ndisable-dirmngr\n")
    run(["pacman-key", "--add", base / "may.asc"])
    run(["pacman-key", "--lsign-key", primary])
    if scenario == "rotated":
        gpg("--quick-add-key", primary, "ed25519", "sign", "1y", days=80)
        signer = fingerprints()[2]
    else:
        gpg("--quick-set-expire", primary, "1y", old, days=80)
        signer = old
    current = gpg("--armor", "--export", primary)
    published = stale if scenario == "stale" else current
    advertised = "A" * 40 if scenario == "mismatch" else primary
    requests, expected = serve_certificate(base, advertised, published.encode())
    repo = base / "repo"
    name = "flufflinux-hooks"
    flow.pacman("-U", "--noconfirm", package(repo, name, "5-1"))
    update = package(repo, name, "9-1")
    gpg("-u", signer + "!", "--detach-sign", update)
    run(["repo-add", repo / "fluffnet.db.tar.gz", update])
    gpg("-u", signer + "!", "--detach-sign", repo / "fluffnet.db")
    config = base / "pacman.conf"
    config.write_text(config.read_text().replace("[flu-test]", "[fluffnet]")
                      .replace("SigLevel = Never", "SigLevel = Required TrustedOnly"))
    before = flow.pacman("-Syy", "--noconfirm", expected=1).stdout
    diagnostic = "is unknown" if scenario == "rotated" else "is expired"
    assert diagnostic in before and "error: fluffnet:" in before, before
    print(scenario, before, flush=True)
    if worker_only:
        # The signer can change between the preview and the worker's sync.
        flow.start()
        state, _ = flow.finish()
        assert state["phase"] == "complete", (state, (base / "etc/flufflinux-update.log").read_text())
        assert requests == expected, requests
        assert flow.installed(name) == f"{name} 9-1"
        print("PASS worker", scenario)
        return
    check = json.loads(run([flow.controller, "check"]).stdout)
    output = (base / "helper-output").read_text()
    print(output[:500], flush=True)
    if scenario == "mismatch":
        expected = expected[:1]
    assert requests == expected, (requests, output)
    assert len((base / "polkit-requests").read_text().splitlines()) == 1
    assert (base / "db/local/flufflinux-hooks-5-1/desc").exists()
    if scenario in ("stale", "mismatch"):
        assert "FLU_SIGNING_KEY_FAILURE" in output and "FLU_SIGNING_KEY_VERIFIED" not in output
        assert ("primary-fingerprint-mismatch" if scenario == "mismatch"
                else "certificate-signature-invalid") in output
        assert diagnostic in flow.pacman("-Syy", "--noconfirm", expected=1).stdout
        print("PASS", scenario, "rejected")
        return
    assert "FLU_SIGNING_KEY_VERIFIED" in output and check["updatesAvailable"], (output, check)
    assert not check["checkError"], check
    model = json.loads(run([flow.controller, "install"]).stdout)
    assert model["installPhase"] == "complete" and model["installationSuccessNotice"], model
    assert flow.installed(name) == f"{name} 9-1"
    flow.pacman("-Syy", "--noconfirm")
    assert requests == expected, requests
    print("PASS", scenario, "signed check, download, install and subsequent Pacman sync")


def main():
    if os.geteuid() != 0 or len(sys.argv) not in (2, 4):
        sys.exit("Run with sudo on a disposable VM and supply the Cargo debug directory")
    target = Path(sys.argv[1]).resolve(strict=True)
    if len(sys.argv) == 2:
        env = {**os.environ, "FLU_HOST_MOUNT_NS": os.readlink("/proc/self/ns/mnt"),
               "FLU_HOST_NET_NS": os.readlink("/proc/self/ns/net")}
        for scenario in ("renewed", "rotated", "stale", "mismatch", "worker-renewed", "worker-rotated"):
            with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="flu-roll-") as base:
                subprocess.run(["unshare", "--mount", "--net", "--pid", "--fork", "--kill-child",
                                "--mount-proc", sys.executable, __file__, target, scenario, base],
                               check=True, env=env, stdin=subprocess.DEVNULL)
        return
    assert os.getpid() == 1
    assert os.readlink("/proc/self/ns/mnt") != os.environ["FLU_HOST_MOUNT_NS"]
    assert os.readlink("/proc/self/ns/net") != os.environ["FLU_HOST_NET_NS"]
    run(["mount", "--make-rprivate", "/"])
    run(["ip", "link", "set", "lo", "up"])
    flow = Workflows(Path(sys.argv[3]), target / "flufflinux-update-helper",
                     target / "flufflinux-update-worker", target / "examples/controller-regression")
    exercise(flow, sys.argv[2])


if __name__ == "__main__":
    main()
