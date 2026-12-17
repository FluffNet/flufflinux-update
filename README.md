# Fluff Linux Update

Fluff Linux Update is the native KDE Plasma 6 update experience for Fluff
Linux. It lives in System Settings, can also be opened from the application
menu, and keeps manual system updates clear and approachable.

![Fluff Linux Update showing available system updates](docs/screenshots/02-updates-available.png)

## What it can do

- Check for system updates using a private temporary repository database.
- Refresh overdue local keyring trust checks, synchronize repositories, and
  prepare the update preview within one Polkit authorization. Trust maintenance
  uses `pacman-key --updatedb` and preserves all signature requirements.
- Show the total download size and expected storage change.
- Preview every package and its old and new version before installation.
- Install updates through Polkit and Pacman.
- Accept replacements only when their package architecture is supported by the
  system, including architecture-independent `any` packages. Apply the same
  decision to update previews, downloads, installations, and installer mode.
- When several packages provide a dependency, prefer Pacman's default if it
  supports the configured architecture. Otherwise use the first compatible
  provider. Stop the update if no provider is usable.
- Show live download size, speed, estimated remaining time, installation progress,
  and completion.
- Continue an update in the background if the panel is closed.
- Prevent normal system sleep/hibernation throughout downloading and installing
  updates, even with the panel closed; release the protection when the worker ends.
- Show native Plasma download/install progress, completion and errors when the FLU
  panel is closed or another System Settings module is selected; hide it when
  FLU is reopened. Downloads include speed and an estimated remaining time.
- Reconnect to an update already in progress when the panel is opened again.
- Detect another running pacman process and handle a stale database lock.
- Protect important packages when an update proposes removing them, ask before
  removing warning-class packages, and automatically clear approved obsolete
  blockers.
- Preserve every unmanaged file reported by a failed transaction as a
  `.preupdateNNNNN` backup, then retry installation once for that batch. Check
  ownership for the entire batch under Pacman's database lock; never overwrite
  backups or move package-owned files. Log any reason recovery cannot continue.
- Resolve package-owned file conflicts using the same removal lists: automatically
  remove unlisted owners through Pacman, ask before removing warning-list owners,
  and block protected owners. Check every owner before removing any package or
  preserving any unmanaged file. Never overwrite package-owned files directly.
- Allow downloads to be cancelled while protecting the installation phase.
- Warn when a system battery or UPS is low and discharging; ignore accessory batteries.
- Read the last successful update time from
  `/etc/pacman.d/lastupdate.json`.
- Follow the Plasma theme, scale with the window, and support RTL layouts.

The interface covers 96 language/script choices using English source text and
97 translated catalogs, including Brazilian Portuguese and Swiss German
regional wording. The inventory in `po/languages.json` records 172 regional
locales; regions without separate wording share their language's catalog.
Chinese, Serbian, and Punjabi script choices have separate catalogs.
Translations include recovery dialogs, notifications, authorization prompts,
and launcher/settings metadata. The catalogs remain editable translation drafts;
automated completeness checks do not imply native-speaker validation.

## A quick look

| Preview updates | Download updates |
| --- | --- |
| ![Package and version preview](docs/screenshots/03-update-list.png) | ![Download progress](docs/screenshots/04-downloading-updates.png) |

| Install updates | Finished |
| --- | --- |
| ![Installation progress](docs/screenshots/05-installing-updates.png) | ![Successful update](docs/screenshots/06-update-complete.png) |

## Build on Fluff Linux or Arch Linux

Install the build requirements:

```sh
sudo pacman -S --needed base-devel rust cmake git gettext extra-cmake-modules \
    qt6-declarative kcmutils ki18n kcoreaddons kirigami \
    coreutils pacman-contrib polkit upower
```

Build and stage the package in one command (run as your normal user):

```sh
make fakeroot
```

This configures a Release build in `build/`, compiles the Rust backend and KDE
plugin, and creates a fresh `fakeroot/` containing the complete package filesystem
and **`fakeroot/.PKGINFO`**. No `sudo` or separate `fakeroot` utility is needed.
It does not install FLU onto the build machine or create a package archive.

To choose a build directory or increase parallel compilation:

```sh
make fakeroot BUILD_DIR=build-package JOBS=4
```

The default is two parallel build jobs. `make` (or `make build`) compiles without
staging. Keep the build directory outside `fakeroot/`.
The build directory does not need to exist. Preflight validation is read-only
and checks existing parent directories for unsafe symlinks before configuring.

The project uses Rust 2024 (Rust 1.85 or newer), CMake 3.24 or
newer, and CXX-Qt 0.10.0. The first build requires network access to fetch
locked Cargo dependencies and the pinned CXX-Qt CMake integration. CMake builds
the Rust desktop backend, privileged helper, background worker and user-session
notifier automatically; no separate Cargo build is needed for packaging.

Application logic lives in `rust/flu-core`, the Qt-facing Rust backend in
`rust/flu-bridge`, and the helper, worker and notifier in `rust/flu-service`.
The interface is QML under `src/ui/`, with small C++ adapters for KDE and Qt
integration in `src/flufflinuxupdate.*` and `src/nativeqt.*`.

For manual configuration and compilation instead:

```sh
cmake -S . -B build \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX=/usr \
    -DCMAKE_INSTALL_LIBDIR=lib
cmake --build build
```

The QML interface is embedded in the compiled KCM. Always rebuild after changing
QML. If reusing a build directory from an older release or different CMake
generator causes configuration problems, select a fresh `BUILD_DIR`.

## Stage for packaging

Fluff Linux packages are assembled from a fakeroot instead of being installed
directly onto the build machine.

Use `make fakeroot` above to compile and stage everything together. The directory
can then be passed to the Fluff Linux packaging tools. The maintained `.PKGINFO`
at the project root supplies the package version, architecture and dependencies.
Staging copies it and refreshes `builddate` and `size` from the new build, without
modifying the source template. `SOURCE_DATE_EPOCH`, when set, supplies the build
timestamp for reproducible packaging.

Everything that belongs in the package is under `fakeroot/`, including the
hidden `.PKGINFO` file and `fakeroot/usr/`. The package-removal policy is staged at
`fakeroot/etc/pacman.d/flufflinux-update-package-protection.json`. This
directory is only a packaging workspace; it is not a
privileged chroot and staging into it does not modify the host system.

Each successful run replaces the previous `fakeroot/`, so obsolete files cannot
remain in the new package. A failed configure, compile or install leaves the
previous staging tree intact. Keep personal files outside this generated folder.

The lower-level `DESTDIR="$PWD/fakeroot" cmake --install build` command still
works, but it neither refreshes `.PKGINFO` nor cleans old staging files; prefer
`make fakeroot` for packaging.

## Test locally

On a disposable development system, the staged build can instead be installed
directly:

```sh
sudo cmake --install build
sudo systemctl daemon-reload
kcmshell6 kcm_fluffupdates
```

The panel appears as **System Updates** near the top of the **System** category.
The application launcher also provides **Check for system updates**.

Repository replacements intentionally have no dialog. Automatic removals show
a temporary informational note naming the removed package.

## Languages

Translations are stored in `po/<language>/kcm_fluffupdates.po` and installed
automatically during the packaging step. The translator-friendly string guide
is available in [`po/README.md`](po/README.md).

To verify the staged translation catalogs:

```sh
find "$PWD/fakeroot/usr/share/locale" \
    -path '*/LC_MESSAGES/kcm_fluffupdates.mo' -print
```

The corresponding system locale must also be generated on the installed
system. Fluff Linux Update includes its translation catalogs but does not
change the operating system's locale configuration.

## Project branches

- `main` contains release-ready code used to build the Fluff Linux package.
- `staging` contains tested pre-release changes and is the normal target for
  community pull requests.

Development changes are tested locally before they are added to `staging`.

## Installer integration (protocol 1)

FLU 1.7 adds installer mode to the existing update worker.
An already privileged installer invokes it with explicit arguments:

```sh
/usr/lib/flufflinux-update/flufflinux-update-worker --installer --target-root /mnt
```

The target must be mounted, configured, and contain FLU 1.7 with installer
protocol 1. The live environment needs `arch-install-scripts` and working
logind sleep inhibition. Mount the target's boot partitions before running.
FLU validates the target, refuses the live root, holds a live-system sleep
inhibitor, and runs the target's worker through `arch-chroot`. It never invokes
Polkit in this mode and does not require a target systemd or desktop session.
The caller must retain exclusive ownership of the mount and configuration
until the process exits.

Installer mode automatically checks, downloads, and installs. It approves
package replacements and explicit package-conflict removals regardless of the
protected/warning lists or vendor identity. Pacman's configured signature
requirements remain active. Unresolvable dependencies, key failures and other
operational errors still fail; this mode does not use `--nodeps` or blanket
file overwrites. Desktop behavior is unchanged.

Standard output is newline-delimited JSON with `protocol: 1`. Drain stdout and
stderr concurrently. Each `event: "progress"` includes `state` (phase, progress,
package counts, byte counts, speed, and error code) and `display` (formatted
sizes, remaining time, and a translatable English error message). The final
`event: "finished"` includes `code` and `state`. `failed_phase` identifies the
phase that failed. Stderr contains diagnostics, not protocol messages.
Startup failures can produce only a failed final event, with a diagnostic
`detail` string. Show the installer's failure UI in that case.

Exit 0 means the update succeeded, including when no updates were needed.
Exit 1 means an unrecovered failure. Treat any signal, unexpected exit, or
missing successful final event as failure. Wait for process exit before
advancing, unmounting or rebooting, even after receiving the final event.
Disable the installer's process-killing cancellation path during this step.
A failed installation can leave partially applied changes; failure does not
promise rollback.

Embed `src/installer/InstallerPage.qml` (installed under
`/usr/share/flufflinux-update/installer/`) in the live GUI. Give it each decoded
progress object through its `event` property. It has no buttons or process
launching logic. Supply KDE's `i18nd` QML context and FLU's `kcm_fluffupdates`
translation catalogs in the live system. Handle the final event and process
exit in the host Rust backend; keep the last progress object visible instead
of replacing it with the final event, which has no `display` fields. The GUI
stays unprivileged. The target retains its own keyring, package state, logs and
successful-update timestamp.

## State and logs

Fluff Linux Update uses files under `/etc/pacman.d/`:

- `lastupdate.json` records the last successful system update.
- `flufflinux-update-state.json` lets the panel reconnect to an active update.
- `flufflinux-update.log` contains the latest pacman update log.
- `flufflinux-update-package-protection.json` defines the protected and warning
  lists. Packages absent from both lists use the default autoremove policy.

For explicit package conflicts, a signature-verified incoming package from
`fluffnet` can replace even a protected or warning-classified blocker if its
name starts with `flufflinux-` or its signed Packager field is exactly
`FluffNet LLC`. FLU independently verifies the repository database and package
with required trusted signatures and matches the candidate's name, version and
SHA-256 digest. Failed verification leaves the normal protection policy in
place. This exception does not apply to dependency failures or file conflicts.
The blocker stays installed during checking and is removed by Pacman as part
of the installation transaction, not by a separate forced removal. KRDP is
unlisted and therefore uses the normal autoremove policy.

Repository signing-key recovery is fail-closed. If pacman reports a complete
unknown signing-key fingerprint that pacman conclusively attributes to the
`fluffnet` repository, FLU downloads FluffNet's public certificate and expected
primary fingerprint directly from `fluffnet.org`. It parses the certificate in
an isolated disposable GnuPG home, rejects private-key material, verifies the
primary fingerprint, key usability, self-signatures, and any signing-subkey
binding, and only then merges the verified certificate into Pacman's keyring
so rotated signing subkeys are refreshed. It re-inspects the exact requested
key in Pacman's configured live GnuPG home before locally trusting the primary
key through the existing privileged helper, then retries Pacman exactly once.
That Pacman retry is the definitive check that the refreshed signing material
can verify the repository metadata. It never contacts a third-party keyserver,
changes global GnuPG configuration, or accepts pacman's key prompt. Failures
from other or unidentified repositories do not trigger any FluffNet request or
keyring change. Recovery currently accepts only the full 40-character OpenPGP
v4 fingerprint format used by FluffNet's signing certificate; short key IDs do
not authorize a recovery.

If a machine missed a `flufflinux-hooks` update, a FluffNet database sync
can also report an expired signing subkey. Pacman may ask for the primary
fingerprint or omit the prompt. FLU identifies the signer from the database
signature and checks that the primary is trusted locally and matches the
published fingerprint. It verifies the same database and detached signature
again in the disposable keyring. Only the exact locally expired signing
subkey can qualify for renewal. The refreshed certificate must make that
signature valid under the same primary. FLU preserves the existing trust,
rechecks the imported key and retries the sync once. An expired package
signature alone cannot trigger this path.

Before switching signers, publish the updated public certificate and matching
primary fingerprint. Sign the repository database and the packages offered to
returning clients with usable keys. Clients must have renewal support installed
before they go offline.

The published certificate may contain multiple signing subkeys. FLU accepts
the exact requested usable subkey when it is validly certified by the currently
published primary, rather than hard-coding one subkey fingerprint. A singular
primary-key cutover is also supported within this HTTPS recovery model: if the
same stable endpoints publish a new primary fingerprint and matching
certificate, FLU can add and locally trust that new primary even when the
machine only has an obsolete or expired old primary. The old primary is
retained, and one Pacman retry remains the definitive verification. Only one
published primary generation is authoritative at a time; this is not an
overlapping or cross-certified multi-primary rotation protocol. Long-offline
recovery still requires working HTTPS, compatible GnuPG/Pacman tooling, an
initialized Pacman keyring, and the current 40-character OpenPGP v4 fingerprint
format.

The regression suite exercises signing-key recovery through the production
Rust bridge using disposable OpenPGP keys and mocked HTTPS/Pacman-key
operations. It also checks Rust-backed Qt state, the unchanged QML scrolling
calculations, and AppStream metadata. The four Qt integration suites use
C++/Qt Test alongside Rust core tests and Python packaging/workflow harnesses.
Test adapters and fixtures are not linked into or installed with FLU.

Run the regression tests with:

```sh
cmake -S . -B build-tests -DBUILD_TESTING=ON
cmake --build build-tests
ctest --test-dir build-tests --output-on-failure
cargo fmt --all --check
cargo test --locked -p flu-core -p flu-service
cargo clippy --locked --workspace --all-targets -- -D warnings
```

For a headless test session, prefix the `ctest` command with
`QT_QPA_PLATFORM=offscreen`. The packaging tests exercise fresh builds, paths
with spaces, symlinks, metadata, repeat staging and failure preservation; they
also reject CMake developer warnings. They can run without Qt or KDE installed:

```sh
python3 tests/fakeroot_packaging.py --source .
```

`flu-service` has three binaries sharing one dependency list, so a crate used
by the worker can be unused by the helper without being an unused dependency.
The Qt regression adapter also retains runtime linkage imports required by
the generated CXX-Qt initializer. Audit these across their consumers before
removing them; the lockfile also includes dependencies needed by other crates.

The real Pacman workflow tests are separate because they require root and Linux
mount/PID namespaces. Run them only on a disposable development VM with Python
3, util-linux, pacman, `repo-add`, and a running systemd-logind/system bus available:

```sh
cargo build --locked --release -p flu-core --example controller-regression
sudo python3 tests/pacman_workflows.py \
    --helper "$PWD/build-tests/bin/flufflinux-update-helper" \
    --worker "$PWD/build-tests/bin/flufflinux-update-worker" \
    --controller "$PWD/target/release/examples/controller-regression" \
    --parent "$PWD" --output "$PWD/pacman-workflows-results.json"
```

To test a missed hooks release with both a renewed subkey and a new subkey,
run the following on the disposable VM with OpenSSL and iproute2 installed.
The test uses private network, mount and PID namespaces, a local HTTPS origin,
and synthetic signed packages. It also checks rejection of stale certificates
and mismatched primary fingerprints.

```sh
cargo build --locked -p flu-core -p flu-service --bins --example controller-regression
sudo python3 tests/signing_rollover.py target/debug
```

Both runners bind fresh databases, cache, configuration and state directories
inside private namespaces. Their repositories contain only synthetic packages.
The compiled production helper and worker are unchanged.
`systemctl` is substituted inside that namespace to start and stop the real
worker, and the already-root controller test uses a namespace-local polkit
launcher. Nothing from this fixture is installed into the FLU package.
Sleep-inhibitor checks query the VM's real logind and temporarily inhibit sleep
while the isolated worker is running. Do not run another FLU update concurrently.

To compare restart-hook performance, keep a copy of the previous release worker
and run both binaries against the same VM. This benchmark runs five paired
measurements of both the pre-transaction and post-transaction hooks in a private
mount namespace. It verifies identical package/restart-policy snapshots and
checks that the post-hook consumes its snapshot without changing a restart
marker when no package changed. It does not change the live restart marker.

```sh
sudo python3 tests/reboot_hook_benchmark.py \
    --baseline /path/to/previous/flufflinux-update-worker \
    --candidate "$PWD/build/bin/flufflinux-update-worker" \
    --output "$PWD/reboot-hook-benchmark.json"
```

The existing `lastupdate` hook provides this field:

```json
{
  "last_successful_system_update": "2026-07-20 14:30:00 IDT +0300"
}
```

## Planned next steps

- A detailed failure dialog.
- Reboot recommendations after kernel or hardware-driver updates.
- Optional update notifications.

## License

Fluff Linux Update is available under the [MIT License](LICENSE).

### Restart recommendations

FLU records changes to components that are in use during an update. Updating
the running kernel, loaded NVIDIA driver or loaded ZFS requires a restart before
FLU will install another batch. Other kernels do not trigger the restriction.
Changes to running Plasma/KWin or other loaded modules recommend a restart
without blocking FLU. Checking for updates remains available.

The same Rust detection runs through Pacman pre/post-transaction hooks, including
terminal updates. These hooks are observational: they never block Pacman, even
when FLU has a restart requirement. Installer chroots are excluded. The hooks
compare a root-owned snapshot with the installed package versions after a
successful transaction. Pacman does not run post-transaction hooks for an
incomplete transaction; FLU also records partial changes on its own failure path.

The banner and FLU installation restriction are tied to the current boot ID in
`/etc/pacman.d/flufflinux-update-reboot.json`. A new boot clears them logically.
The session notifier starts at login and uses the installed translation catalogs,
so it can notify after a terminal update without first opening FLU. The restart
notification has no timeout and is dismissed by Close or Restart. Dismissing it
never clears the banner or installation restriction, and reopening the panel or
restarting the notifier does not repeat it during the same boot.
