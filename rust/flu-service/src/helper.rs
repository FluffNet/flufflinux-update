//! Polkit entry point. All privileged decisions and operations are Rust.
use base64::{
    Engine,
    engine::general_purpose::{URL_SAFE, URL_SAFE_NO_PAD},
};
use flu_core::{
    conflict, operational_error,
    package_policy::{Policy, Removal, valid_name},
    replacement,
    runtime::{
        LAST_UPDATE, LAST_UPDATE_KEY, LOCK, MAX_OUTPUT, PACMAN, Process, STATE, arguments,
        current_update_date, pacman_running, process_alive, read_json, recover_key,
        recover_sync_key, run, write_json,
    },
    signing_key::{self, RecoveryResult},
};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    fs,
    io::{self, Read, Write},
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::Path,
    process::ExitCode,
    time::{Duration, Instant},
};

const DATABASE_PREFIX: &str = "/tmp/flufflinux-checkupdates-";

fn decode(value: &str) -> Vec<u8> {
    URL_SAFE
        .decode(value)
        .or_else(|_| URL_SAFE_NO_PAD.decode(value))
        .unwrap_or_default()
}
fn print_output(bytes: &[u8]) {
    let mut out = io::stdout().lock();
    let _ = out.write_all(bytes);
    let _ = out.flush();
}
fn command(args: &[&str], seconds: u64) -> flu_core::signing_key::CommandResult {
    run(PACMAN, &arguments(args), Duration::from_secs(seconds), &[])
}
fn successful(result: &flu_core::signing_key::CommandResult) -> bool {
    result.started && result.finished && result.exit_code == 0
}
fn failure_marker(result: &RecoveryResult, status: i32) {
    println!(
        "FLU_SIGNING_KEY_FAILURE:{}|{}|{}|{}|{}|{status}",
        result.repository,
        result.category,
        result.expected_fingerprint,
        result.received_fingerprint,
        result.requested_fingerprint
    );
}
fn recover_for_check(encoded: &str) -> i32 {
    let decoded = decode(encoded);
    if decoded.is_empty() || decoded.len() > 1024 * 1024 {
        println!("FLU_SIGNING_KEY_FAILURE:|check-output-invalid||||1");
        return 24;
    }
    let result = recover_key(&String::from_utf8_lossy(&decoded));
    if result.recovered {
        0
    } else {
        failure_marker(&result, 1);
        24
    }
}

fn remove_package(package: &str) -> i32 {
    if !valid_name(package) {
        eprintln!("INVALID_PACKAGE");
        return 2;
    }
    if pacman_running() {
        eprintln!("PACMAN_RUNNING");
        return 3;
    }
    let _ = fs::remove_file(LOCK);
    let result = command(&["-Rdd", "--noconfirm", package], u64::MAX / 4);
    if !result.started || !result.finished {
        eprintln!("PACKAGE_REMOVAL_FAILED");
        return 1;
    }
    print_output(&result.output);
    if result.exit_code < 0 {
        1
    } else {
        result.exit_code
    }
}

fn installed_version(package: &str) -> String {
    let result = command(&["-Q", package], 5);
    if !successful(&result) {
        return String::new();
    }
    String::from_utf8_lossy(&result.output)
        .split_whitespace()
        .last()
        .unwrap_or("")
        .into()
}
fn sync_version(database: &str, package: &str) -> String {
    let result = command(&["--dbpath", database, "-Si", package], 5);
    if !successful(&result) {
        return String::new();
    }
    let regex = Regex::new(r"(?:^|\n)Version\s*:\s*(\S+)").unwrap();
    regex
        .captures(&String::from_utf8_lossy(&result.output))
        .map(|m| m[1].into())
        .unwrap_or_default()
}
fn planned_packages(
    database: &str,
    declined: &BTreeSet<String>,
) -> Option<Vec<(String, String, u64)>> {
    let result = replacement::print_upgrade(database, false, "%n|%v|%s", declined);
    if !successful(&result) {
        return None;
    }
    Some(
        String::from_utf8_lossy(&result.output)
            .lines()
            .filter_map(|line| {
                let mut fields = line.trim().split('|');
                let name = fields.next()?;
                let version = fields.next()?;
                let size = fields.next()?.parse::<u64>().ok()?;
                if fields.next().is_some() {
                    return None;
                }
                (valid_name(name)
                    && !version.is_empty()
                    && !version.chars().any(char::is_whitespace))
                .then(|| (name.into(), version.into(), size))
            })
            .collect(),
    )
}

fn stop_planner(process: &mut Process, lock: &Path) {
    process.stop();
    let _ = fs::remove_file(lock);
}
fn abort_planner(process: &mut Process, lock: &Path, output: &mut Vec<u8>, reason: &str) -> i32 {
    stop_planner(process, lock);
    let until = Instant::now() + Duration::from_millis(100);
    while !process.finished() && Instant::now() < until {
        let chunk = process.receive(Duration::from_millis(5));
        output
            .extend_from_slice(&chunk[..chunk.len().min(MAX_OUTPUT.saturating_sub(output.len()))]);
    }
    print_output(output);
    println!("\nFLU_TRANSACTION_SUMMARY_ABORT:{reason}");
    25
}
fn removal_result(policy: &Policy, package: &str, dependency: bool, output: &[u8]) -> i32 {
    match policy.classify(package) {
        Removal::Protected => {
            print_output(output);
            println!("\nFLU_PROTECTED_REMOVAL:{package}");
            20
        }
        Removal::Warning => {
            print_output(output);
            println!(
                "\nFLU_WARNING_{}:{package}",
                if dependency { "DEPENDENCY" } else { "REMOVAL" }
            );
            21
        }
        Removal::Automatic => {
            if remove_package(package) != 0 {
                print_output(output);
                println!("\nFLU_AUTOREMOVE_FAILED:{package}");
                22
            } else {
                println!("FLU_AUTOREMOVED:{package}");
                23
            }
        }
    }
}

fn transaction_summary(database: &str, signing_retry: bool) -> i32 {
    let uid = std::env::var("PKEXEC_UID").unwrap_or_default();
    if uid.parse::<u32>().is_err() {
        eprintln!("flufflinux-update-helper: missing invoking user");
        return 2;
    }
    if database != format!("{DATABASE_PREFIX}{uid}") {
        eprintln!("flufflinux-update-helper: invalid database path");
        return 2;
    }
    plan_transaction(database, signing_retry)
}

fn plan_transaction(database: &str, signing_retry: bool) -> i32 {
    if pacman_running() {
        eprintln!("PACMAN_RUNNING");
        return 3;
    }
    let temporary_lock = Path::new(database).join("db.lck");
    let _ = fs::remove_file(&temporary_lock);
    let deadline = Instant::now() + Duration::from_secs(120);
    let Ok(mut process) =
        Process::interactive_pacman(&["--dbpath", database, "-Su", "--color", "never"])
    else {
        eprintln!("flufflinux-update-helper: could not start pacman");
        let _ = fs::remove_file(temporary_lock);
        return 1;
    };
    let policy = Policy::read();
    let removal = Regex::new(r"(?i)Remove\s+([A-Za-z0-9@._+:-]+)\?\s*\[y/N\]").unwrap();
    let mut output = Vec::new();
    let mut parsed = 0;
    let mut final_answered = false;
    let mut replacements = Vec::new();
    let mut declined = BTreeSet::new();
    while !process.finished() {
        if Instant::now() >= deadline {
            return abort_planner(&mut process, &temporary_lock, &mut output, "timeout");
        }
        let data = process.receive(Duration::from_millis(100));
        if data.is_empty() {
            continue;
        }
        if data.len() > MAX_OUTPUT.saturating_sub(output.len()) {
            return abort_planner(&mut process, &temporary_lock, &mut output, "output-limit");
        }
        output.extend(data);
        let text = String::from_utf8_lossy(&output);
        let unparsed = &text[parsed.min(text.len())..];
        let prompt_end = signing_key::signing_key_import_prompt_end(unparsed);
        if prompt_end >= 0 {
            if !process.answer(b"n\n", true, deadline) {
                return abort_planner(
                    &mut process,
                    &temporary_lock,
                    &mut output,
                    "prompt-write-failed",
                );
            }
            // The shared parser returns QString-compatible UTF-16 positions.
            let mut units = 0;
            let byte_end = unparsed
                .char_indices()
                .find_map(|(index, character)| {
                    units += character.len_utf16() as i64;
                    (units == prompt_end).then_some(index + character.len_utf8())
                })
                .unwrap_or(unparsed.len());
            parsed += byte_end;
            continue;
        }
        if let Some(candidate) = replacement::parse(unparsed) {
            let approved = replacement::approve(database, &candidate);
            if approved {
                replacements.push((candidate.removed, candidate.incoming));
            } else {
                declined.insert(candidate.incoming);
            }
            if !process.answer(if approved { b"y\n" } else { b"n\n" }, false, deadline) {
                return abort_planner(
                    &mut process,
                    &temporary_lock,
                    &mut output,
                    "prompt-write-failed",
                );
            }
            parsed += candidate.end;
            continue;
        }
        if let Some(found) = removal.captures(unparsed) {
            if operational_error::classify(&text).is_some() {
                return abort_planner(
                    &mut process,
                    &temporary_lock,
                    &mut output,
                    "operational-error",
                );
            }
            if let Some(candidate) = conflict::package_conflict(unparsed) {
                if conflict::verified_fluffnet(
                    database,
                    &candidate.incoming,
                    candidate.version.as_deref(),
                ) {
                    // Let Pacman remove the blocker only in the final install
                    // transaction. Checking for updates must not remove it.
                    if !process.answer(b"y\n", false, deadline) {
                        return abort_planner(
                            &mut process,
                            &temporary_lock,
                            &mut output,
                            "prompt-write-failed",
                        );
                    }
                    parsed += candidate.end;
                    continue;
                }
            }
            let package = found[1].to_string();
            stop_planner(&mut process, &temporary_lock);
            return removal_result(&policy, &package, false, &output);
        }
        match replacement::selection(database, unparsed) {
            Ok(Some(answer)) => {
                if !process.answer(answer.as_bytes(), false, deadline) {
                    return abort_planner(
                        &mut process,
                        &temporary_lock,
                        &mut output,
                        "prompt-write-failed",
                    );
                }
                parsed = text.len();
                continue;
            }
            Err(reason) => {
                eprintln!("[provider selection] {reason}");
                return abort_planner(
                    &mut process,
                    &temporary_lock,
                    &mut output,
                    "provider-selection",
                );
            }
            Ok(None) => {}
        }
        if !final_answered && unparsed.contains("Proceed with installation?") {
            if !process.answer(b"n\n", true, deadline) {
                return abort_planner(
                    &mut process,
                    &temporary_lock,
                    &mut output,
                    "prompt-write-failed",
                );
            }
            final_answered = true;
        } else if !final_answered && flu_core::runtime::yes_no_prompt(unparsed) {
            // A skip request is not permission to remove the package whose
            // dependency is missing. Stop before interpreting dependency errors.
            return abort_planner(
                &mut process,
                &temporary_lock,
                &mut output,
                "unexpected-question",
            );
        }
    }
    let text = String::from_utf8_lossy(&output);
    let status = if operational_error::database_unusable(&text) {
        1
    } else {
        process.exit_code()
    };
    if status != 0 && operational_error::may_recover_key(&text) {
        let repository = signing_key::repository_name(&text);
        let result = if signing_retry && repository == "fluffnet" {
            RecoveryResult {
                repository,
                category: "recovery-retry-failed".into(),
                requested_fingerprint: signing_key::requested_fingerprint(&text),
                ..Default::default()
            }
        } else {
            recover_key(&text)
        };
        if result.recovered {
            let _ = fs::remove_file(temporary_lock);
            return plan_transaction(database, true);
        }
        failure_marker(&result, status);
        return 24;
    }
    if status != 0 && operational_error::classify(&text).is_some() {
        print_output(&output);
        return if status < 0 { 1 } else { status };
    }
    for (old, new) in replacements {
        let old_version = installed_version(&old);
        let new_version = sync_version(database, &new);
        if !old_version.is_empty() && !new_version.is_empty() {
            println!("FLU_REPLACEMENT:{old}|{old_version}|{new}|{new_version}");
        }
    }
    let packages = planned_packages(database, &declined);
    if final_answered && packages.is_none() {
        print_output(&output);
        println!("\nFLU_TRANSACTION_SUMMARY_ABORT:unresolved-preview");
        return 25;
    }
    for (package, version, size) in packages.unwrap_or_default() {
        println!("FLU_PLANNED_PACKAGE:{package}|{version}");
        println!("FLU_PACKAGE_DOWNLOAD_SIZE:{package}|{size}");
    }
    if status != 0 {
        let required = Regex::new(r"(?m)^.*(?:breaks dependency|unable to satisfy dependency)[^\n]*\brequired by\s+([A-Za-z0-9@._+:-]+)").unwrap();
        let blockers: BTreeSet<_> = required
            .captures_iter(&text)
            .map(|m| m[1].to_string())
            .collect();
        // Check protected/warning blockers before performing any automatic
        // removal. Hash iteration must never decide which safety class wins.
        if let Some(package) = blockers.iter().min_by_key(|p| policy.classify(p)) {
            return removal_result(&policy, package, true, &output);
        }
    }
    print_output(&output);
    if status < 0 { 1 } else { status }
}

fn start_installation(download: &str, storage: &str, freed: bool, updates: impl Read) -> i32 {
    // The preview is display data only. Pacman resolves the actual transaction.
    let mut data = Vec::new();
    if updates
        .take(MAX_OUTPUT as u64 + 1)
        .read_to_end(&mut data)
        .is_err()
        || data.len() > MAX_OUTPUT
    {
        eprintln!("flufflinux-update-helper: unreadable or oversized update preview");
        return 2;
    }
    let Ok(packages) = serde_json::from_slice::<Vec<Value>>(&data) else {
        eprintln!("flufflinux-update-helper: invalid update preview");
        return 2;
    };
    if flu_core::reboot::blocked() {
        eprintln!("REBOOT_REQUIRED");
        return 25;
    }
    let previous = read_json(STATE);
    let phase = previous["phase"].as_str().unwrap_or("");
    if (matches!(phase, "starting" | "downloading" | "installing")
        && process_alive(previous["worker_pid"].as_i64().unwrap_or(0)))
        || pacman_running()
    {
        eprintln!("PACMAN_RUNNING");
        return 3;
    }
    let _ = fs::remove_file(LOCK);
    // Persist a new operation identity before launching the service so the UI
    // and notifier can distinguish even a very fast update from an old result.
    let operation_id = format!(
        "{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos()
    );
    let mut state = json!({
        "phase": "starting",
        "progress": 0,
        "completed_packages": 0,
        "total_packages": 0,
        "operation_id": operation_id,
        "speed": "",
        "download_size": download.chars().take(128).collect::<String>(),
        "storage_change": storage.chars().take(128).collect::<String>(),
        "storage_freed": freed,
        "updates": packages,
        "error": ""
    });
    if !write_json(STATE, &state) {
        eprintln!("STATE_WRITE_FAILED");
        return 1;
    }
    let result = run(
        "/usr/bin/systemctl",
        &arguments(&["start", "flufflinux-update.service"]),
        Duration::from_secs(30),
        &[],
    );
    if !successful(&result) {
        state["phase"] = json!("failed");
        state["error"] = json!("WORKER_START_FAILED");
        write_json(STATE, &state);
        eprintln!("WORKER_START_FAILED");
        return 1;
    }
    0
}
fn cancel_installation() -> i32 {
    let mut state = read_json(STATE);
    if state["phase"] != "downloading" {
        eprintln!("CANCEL_NOT_ALLOWED");
        return 4;
    }
    let result = run(
        "/usr/bin/systemctl",
        &arguments(&["stop", "flufflinux-update.service"]),
        Duration::from_secs(5),
        &[],
    );
    if !successful(&result) {
        eprintln!("CANCEL_FAILED");
        return 1;
    }
    if pacman_running() {
        eprintln!("PACMAN_RUNNING");
        return 3;
    }
    if Path::new(LOCK).exists() && fs::remove_file(LOCK).is_err() {
        eprintln!("CANCEL_FAILED");
        return 1;
    }
    state["phase"] = json!("cancelled");
    state["progress"] = json!(0);
    state["speed"] = json!("");
    state["error"] = json!("");
    write_json(STATE, &state);
    0
}
fn record_update() -> i32 {
    let mut state = read_json(LAST_UPDATE);
    state[LAST_UPDATE_KEY] = json!(current_update_date());
    if write_json(LAST_UPDATE, &state) {
        0
    } else {
        eprintln!("LAST_UPDATE_WRITE_FAILED");
        1
    }
}
fn private_database(database: &str) -> bool {
    let path = Path::new(database);
    path.parent() == Some(Path::new("/run"))
        && path
            .file_name()
            .is_some_and(|name| name.to_string_lossy().starts_with("flu-check-"))
        && fs::symlink_metadata(path).is_ok_and(|metadata| {
            metadata.is_dir() && metadata.uid() == 0 && metadata.mode() & 0o077 == 0
        })
}

/// One Polkit session covers local trust maintenance, sync and planning.
/// No keys are fetched or trusted by --updatedb; GnuPG only recalculates
/// existing trust when due. All signature requirements remain in force.
fn check_updates() -> i32 {
    if unsafe { libc::geteuid() } != 0
        || std::env::var("PKEXEC_UID")
            .ok()
            .and_then(|s| s.parse::<u32>().ok())
            .is_none()
    {
        eprintln!("flufflinux-update-helper: missing authorization context");
        return 2;
    }
    if pacman_running() {
        eprintln!("PACMAN_RUNNING");
        return 3;
    }
    let trust = run(
        "/usr/bin/pacman-key",
        &arguments(&["--updatedb"]),
        Duration::from_secs(60),
        &[],
    );
    if !successful(&trust) {
        print_output(&trust.output);
        eprintln!("FLU_TRUSTDB_REFRESH_FAILED");
        return 26;
    }
    let Ok(directory) = tempfile::Builder::new()
        .prefix("flu-check-")
        .permissions(fs::Permissions::from_mode(0o700))
        .tempdir_in("/run")
    else {
        eprintln!("FLU_CHECK_DATABASE_FAILED");
        return 1;
    };
    if std::os::unix::fs::symlink("/var/lib/pacman/local", directory.path().join("local")).is_err()
    {
        return 1;
    }
    let database = directory.path().to_string_lossy().into_owned();
    let mut recovered = false;
    loop {
        let sync = command(
            &[
                "--dbpath",
                &database,
                "-Sy",
                "--noconfirm",
                "--color",
                "never",
                "--logfile",
                "/dev/null",
            ],
            120,
        );
        if successful(&sync) {
            break;
        }
        let output = String::from_utf8_lossy(&sync.output);
        if !recovered && operational_error::may_recover_key(&output) {
            recovered = true;
            let result = recover_sync_key(&output, Some(directory.path()));
            if result.recovered {
                println!("FLU_SIGNING_KEY_VERIFIED");
                continue;
            }
            failure_marker(&result, sync.exit_code);
            return 24;
        }
        print_output(&sync.output);
        return 1;
    }
    // Automatic blockers are resolved within this same authorization. Capture
    // each planner's diagnostics so failed attempts cannot taint a later result.
    for _ in 0..128 {
        let query = command(&["--dbpath", &database, "-Qu", "--color", "never"], 30);
        let output = String::from_utf8_lossy(&query.output);
        if !query.started
            || !query.finished
            || !matches!(query.exit_code, 0 | 1)
            || operational_error::classify(&output).is_some()
            || output.lines().any(|line| line.starts_with("error:"))
        {
            print_output(&query.output);
            return 1;
        }
        let packages = output
            .lines()
            .filter(|line| !line.contains("[ignored]"))
            .collect::<Vec<_>>()
            .join("\n");
        let Ok(executable) = std::env::current_exe() else {
            return 1;
        };
        let plan = run(
            &executable.to_string_lossy(),
            &arguments(&["--plan-private", &database]),
            Duration::from_secs(150),
            &[],
        );
        if !plan.started || !plan.finished {
            print_output(&plan.output);
            return 1;
        }
        if plan.exit_code == 23 {
            for line in String::from_utf8_lossy(&plan.output)
                .lines()
                .filter(|line| line.starts_with("FLU_AUTOREMOVED:"))
            {
                println!("{line}");
            }
            continue;
        }
        // -Qu only reports version upgrades of installed package names. A
        // replaces-only migration can be the entire available transaction.
        if plan.exit_code == 0
            && flu_core::desktop::parse_packages(&packages).is_empty()
            && !String::from_utf8_lossy(&plan.output)
                .lines()
                .any(|line| line.starts_with("FLU_PLANNED_PACKAGE:"))
        {
            if !Path::new(LAST_UPDATE).exists() && record_update() != 0 {
                return 1;
            }
            println!("FLU_NO_UPDATES");
            return 0;
        }
        println!("{packages}");
        print_output(&plan.output);
        return if plan.exit_code < 0 {
            1
        } else {
            plan.exit_code
        };
    }
    eprintln!("FLU_CHECK_RETRY_LIMIT");
    1
}

fn execute(args: &[String]) -> i32 {
    match args {
        [operation] if operation == "--check" => check_updates(),
        [operation, database] if operation == "--plan-private" && private_database(database) => {
            plan_transaction(database, false)
        }
        [operation, output] if operation == "--recover-signing-key" => recover_for_check(output),
        [database] | [database, _] if database.starts_with(DATABASE_PREFIX) => {
            transaction_summary(database, false)
        }
        [operation, download, storage, freed] if operation == "--install" => {
            start_installation(download, storage, freed == "true", io::stdin().lock())
        }
        // A System Settings window opened before the upgrade may still run FLU 1.8.
        [operation, download, storage, freed, updates] if operation == "--install" => {
            start_installation(
                download,
                storage,
                freed == "true",
                decode(updates).as_slice(),
            )
        }
        [operation] if operation == "--cancel" => cancel_installation(),
        [operation, package] if operation == "--remove-package" => remove_package(package),
        [operation] if operation == "--record-current-update" => record_update(),
        _ => {
            eprintln!("flufflinux-update-helper: invalid arguments");
            2
        }
    }
}
fn main() -> ExitCode {
    ExitCode::from(execute(&std::env::args().skip(1).collect::<Vec<_>>()) as u8)
}
