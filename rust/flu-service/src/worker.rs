//! Persistent update worker. It survives closing System Settings and publishes
//! the same atomic state/log contract consumed by the QML application.
mod file_recovery;
mod installer;
mod power;

use flu_core::{
    conflict, operational_error,
    package_policy::{self, Policy, Removal},
    replacement,
    runtime::{
        LOCK, MAX_OUTPUT, PACMAN, Process, STATE, archive_name, arguments, pacman_running,
        read_json, recover_sync_key, run, write_json,
    },
    signing_key::{self, RecoveryResult},
};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
    fs::{self, OpenOptions},
    io::{Read, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

const LOG: &str = "/etc/pacman.d/flufflinux-update.log";
const PACMAN_LOG: &str = "/var/log/pacman.log";
const CACHE: &str = "/var/cache/pacman/pkg";

fn append_log(text: &str) {
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(LOG) {
        let _ = file.write_all(text.as_bytes());
    }
}
fn human_speed(bytes: i64) -> String {
    if bytes >= 1024 * 1024 {
        format!("{:.1} MiB/s", bytes as f64 / (1024.0 * 1024.0))
    } else if bytes >= 1024 {
        format!("{:.1} KiB/s", bytes as f64 / 1024.0)
    } else {
        format!("{bytes} B/s")
    }
}

struct DownloadRate {
    last_bytes: i64,
    last_sample: Instant,
    samples: VecDeque<(u64, Duration)>,
}

impl DownloadRate {
    fn new(bytes: i64, now: Instant) -> Self {
        Self {
            last_bytes: bytes,
            last_sample: now,
            samples: VecDeque::new(),
        }
    }

    fn sample(&mut self, bytes: i64, now: Instant) -> i64 {
        if let Some(elapsed) = now
            .checked_duration_since(self.last_sample)
            .filter(|elapsed| !elapsed.is_zero())
        {
            let delta = bytes.saturating_sub(self.last_bytes).max(0) as u64;
            self.samples.push_back((delta, elapsed));
            self.last_bytes = bytes;
            self.last_sample = now;
            if self.samples.len() > 3 {
                self.samples.pop_front();
            }
        }

        // Weight the last three samples by their real duration. A delayed
        // polling tick must not count several seconds of bytes as one second.
        let bytes: u128 = self
            .samples
            .iter()
            .map(|(bytes, _)| u128::from(*bytes))
            .sum();
        let nanos: u128 = self
            .samples
            .iter()
            .map(|(_, elapsed)| elapsed.as_nanos())
            .sum();
        let rate = (bytes * 1_000_000_000).checked_div(nanos).unwrap_or(0);
        rate.min(i64::MAX as u128) as i64
    }
}

fn database_unusable_after_refresh(output: &str) -> bool {
    if !operational_error::database_unusable(output) {
        return false;
    }
    // A refresh can complain about the old database before successfully
    // replacing it. Validate the current data without refreshing again.
    let result = run(
        PACMAN,
        &arguments(&["-Qu", "--noconfirm", "--color", "never"]),
        Duration::from_secs(30),
        &[],
    );
    let current = String::from_utf8_lossy(&result.output);
    append_log(&format!("[database validation after refresh]\n{current}\n"));
    !result.started
        || !result.finished
        || !matches!(result.exit_code, 0 | 1)
        || operational_error::classify(&current).is_some()
        || current
            .lines()
            .any(|line| line.trim_start().starts_with("error:"))
}
fn integer(state: &Value, key: &str) -> i64 {
    state[key].as_i64().unwrap_or(0)
}

struct Worker {
    state: Value,
    installer: bool,
    reboot: Option<flu_core::reboot::Snapshot>,
    packages: BTreeMap<String, i64>,
    total_bytes: i64,
    attempted_keys: BTreeSet<String>,
    log_offset: u64,
    log_buffer: String,
    log_completed: i64,
    output_completed: i64,
    recovered_files: BTreeSet<PathBuf>,
    removed_owners: BTreeSet<String>,
}
impl Worker {
    fn new() -> Self {
        let mut state = read_json(STATE);
        state["worker_pid"] = json!(std::process::id());
        let _ = fs::write(
            LOG,
            format!(
                "Fluff Linux Update diagnostic log\n{}\n\n",
                chrono::Local::now().format("%Y-%m-%dT%H:%M:%S%:z")
            ),
        );
        Self {
            state,
            installer: false,
            reboot: None,
            packages: BTreeMap::new(),
            total_bytes: 0,
            attempted_keys: BTreeSet::new(),
            log_offset: 0,
            log_buffer: String::new(),
            log_completed: 0,
            output_completed: 0,
            recovered_files: BTreeSet::new(),
            removed_owners: BTreeSet::new(),
        }
    }
    fn publish(&self) {
        write_json(STATE, &self.state);
        if self.installer {
            // A disconnected frontend must not panic and interrupt Pacman.
            let event = json!({"protocol": 1, "event": "progress", "state": self.state,
            "display": {
                "errorMessage": operational_error::message(self.state["error"].as_str().unwrap_or("")),
                "downloadedSize": flu_core::desktop::human_size(integer(&self.state, "downloaded_bytes")),
                "totalDownloadSize": flu_core::desktop::human_size(integer(&self.state, "total_download_bytes")),
                "downloadTimeRemaining": flu_core::desktop::download_time_remaining(&self.state).unwrap_or_default()
            }});
            let mut out = std::io::stdout().lock();
            let _ = writeln!(out, "{event}");
            let _ = out.flush();
        }
    }
    fn record_reboot(&self) {
        if let Some(snapshot) = &self.reboot {
            if !snapshot.record() {
                append_log("[failed to persist reboot requirement]\n");
            }
        }
    }
    fn phase(&mut self, phase: &str) {
        if phase == "complete" {
            self.record_reboot();
        }
        self.state["phase"] = json!(phase);
        self.publish();
    }
    fn fail(&mut self, error: &str) {
        self.record_reboot();
        if self.installer {
            self.state["failed_phase"] = self.state["phase"].clone();
        }
        self.state["error"] = json!(error);
        self.state["speed"] = json!("");
        self.phase("failed");
    }
    fn fail_key(&mut self, result: &RecoveryResult, status: i32) {
        for (key, value, maximum) in [
            ("security_repository", &result.repository, 64),
            ("security_failure_category", &result.category, 128),
            (
                "security_expected_fingerprint",
                &result.expected_fingerprint,
                40,
            ),
            (
                "security_received_fingerprint",
                &result.received_fingerprint,
                40,
            ),
            (
                "security_requested_fingerprint",
                &result.requested_fingerprint,
                40,
            ),
        ] {
            self.state[key] = json!(value.chars().take(maximum).collect::<String>());
        }
        self.state["security_pacman_exit_status"] = json!(status);
        self.fail("SIGNING_KEY_VERIFICATION_FAILED");
    }
    /// Some(true): retry; Some(false): terminal security failure; None: not a key error.
    fn recover_signing_key(&mut self, output: &str, status: i32) -> Option<bool> {
        if !operational_error::may_recover_key(output) {
            return None;
        }
        let repository = signing_key::repository_name(output);
        let requested = signing_key::requested_fingerprint(output);
        // A sync can report the same expiry with or without an import prompt.
        let attempt = if signing_key::reports_expired_fluffnet_key(output) {
            "fluffnet-expired"
        } else {
            &requested
        };
        let category = if repository != "fluffnet" {
            if repository.is_empty() {
                "repository-unidentified"
            } else {
                "repository-not-fluffnet"
            }
        } else if attempt.is_empty() {
            "requested-fingerprint-invalid"
        } else if !self.attempted_keys.insert(attempt.to_owned()) {
            "recovery-retry-failed"
        } else {
            ""
        };
        let result = if category.is_empty() {
            recover_sync_key(output, Some(Path::new("/var/lib/pacman")))
        } else {
            RecoveryResult {
                repository,
                requested_fingerprint: requested,
                category: category.into(),
                ..Default::default()
            }
        };
        if !result.recovered {
            self.fail_key(&result, status);
            return Some(false);
        }
        append_log(&format!(
            "\n[verified repository signing key imported] {}\n",
            result.received_fingerprint
        ));
        self.state["security_repository"] = json!(result.repository);
        for key in [
            "security_failure_category",
            "security_expected_fingerprint",
            "security_received_fingerprint",
            "security_requested_fingerprint",
            "security_pacman_exit_status",
        ] {
            self.state.as_object_mut().unwrap().remove(key);
        }
        self.state["recovery_notice_type"] = json!("signing-key-verified");
        self.state["recovery_notice_id"] = json!(chrono::Utc::now().timestamp_millis());
        self.publish();
        std::thread::sleep(Duration::from_millis(300));
        Some(true)
    }
    fn prepare(&mut self) -> bool {
        loop {
            self.phase("starting");
            let result = replacement::print_upgrade(
                "/var/lib/pacman",
                true,
                "%l|FLUFF|%s",
                &BTreeSet::new(),
            );
            let output = String::from_utf8_lossy(&result.output);
            append_log(&format!("[transaction preparation]\n{output}\n"));
            if !result.started
                || !result.finished
                || result.exit_code != 0
                || database_unusable_after_refresh(&output)
            {
                match self.recover_signing_key(&output, result.exit_code) {
                    Some(true) => continue,
                    Some(false) => return false,
                    None => {
                        self.fail(
                            operational_error::classify(&output)
                                .map_or("TRANSACTION_PREPARE_FAILED", |failure| failure.code()),
                        );
                        return false;
                    }
                }
            }
            for line in output.lines() {
                let Some((location, size)) = line.rsplit_once("|FLUFF|") else {
                    continue;
                };
                let Some(name) = cache_archive_name(location.trim()) else {
                    continue;
                };
                if let Ok(size) = size.trim().parse::<i64>() {
                    if name.contains(".pkg.tar.") && !name.ends_with(".sig") && size >= 0 {
                        self.packages.insert(name, size);
                    }
                }
            }
            self.total_bytes = self.packages.values().sum();
            self.state["total_packages"] = json!(self.packages.len());
            self.state["total_download_bytes"] = json!(self.total_bytes);
            return true;
        }
    }
    fn cached_bytes(&self) -> i64 {
        self.packages
            .iter()
            .filter(|(_, size)| **size > 0)
            .map(|(name, expected)| {
                let complete = Path::new(CACHE).join(name);
                let partial = PathBuf::from(format!("{}.part", complete.display()));
                fs::metadata(complete)
                    .or_else(|_| fs::metadata(partial))
                    .map(|m| (m.len() as i64).min(*expected))
                    .unwrap_or(0)
            })
            .sum()
    }
    fn completed_downloads(&self) -> i64 {
        self.packages
            .keys()
            .filter(|name| Path::new(CACHE).join(name).exists())
            .count() as i64
    }
    fn download_progress(&self, bytes: i64) -> f64 {
        if self.total_bytes > 0 {
            (100.0 * bytes as f64 / self.total_bytes as f64).clamp(0.0, 100.0)
        } else if self.packages.is_empty() {
            100.0
        } else {
            100.0 * self.completed_downloads() as f64 / self.packages.len() as f64
        }
    }
    fn download_snapshot(&mut self, bytes: i64) {
        self.state["completed_packages"] = json!(self.completed_downloads());
        self.state["downloaded_bytes"] = json!(bytes);
        self.state["progress"] = json!(self.download_progress(bytes));
        self.publish();
    }
    fn download(&mut self) -> bool {
        loop {
            append_log("\n[download]\n");
            self.state["phase"] = json!("downloading");
            self.state["download_speed_bytes"] = json!(0);
            self.state["download_elapsed_ms"] = json!(0);
            self.state["speed"] = json!("");
            let initial_bytes = self.cached_bytes();
            let download_started = Instant::now();
            // Cached bytes are progress, not new traffic. Each retry starts
            // a fresh rate window so idle recovery time is not carried over.
            let mut rate = DownloadRate::new(initial_bytes, download_started);
            self.download_snapshot(initial_bytes);
            let Ok(mut process) =
                Process::interactive_pacman(&["-Syu", "--downloadonly", "--color", "never"])
            else {
                self.fail("DOWNLOAD_FAILED");
                return false;
            };
            let mut output = String::new();
            let mut prompts = String::new();
            while !process.finished() {
                let chunk = process.receive(Duration::from_millis(20));
                let chunk = String::from_utf8_lossy(&chunk);
                append_log(&chunk);
                append_bounded(&mut output, &chunk);
                if !answer_prompts(&mut process, &mut prompts, &chunk, self.installer, true) {
                    process.stop();
                    self.fail("DOWNLOAD_FAILED");
                    return false;
                }
                if rate.last_sample.elapsed() >= Duration::from_secs(1) {
                    let bytes = self.cached_bytes();
                    let sampled_at = Instant::now();
                    let average = rate.sample(bytes, sampled_at);
                    self.state["speed"] = json!(human_speed(average));
                    self.state["download_speed_bytes"] = json!(average);
                    self.state["download_elapsed_ms"] =
                        json!(sampled_at.duration_since(download_started).as_millis() as u64);
                    self.download_snapshot(bytes);
                }
            }
            if process.exit_code() == 0 && !database_unusable_after_refresh(&output) {
                return true;
            }
            append_log(&format!("[Pacman failed] exit={}\n", process.exit_code()));
            match self.recover_signing_key(&output, process.exit_code()) {
                Some(true) => continue,
                Some(false) => return false,
                None => {
                    self.fail(
                        operational_error::classify_download(&output, Path::new(CACHE))
                            .map_or("DOWNLOAD_FAILED", |failure| failure.code()),
                    );
                    return false;
                }
            }
        }
    }
    fn install_progress(&mut self, completed: i64, reported_total: i64) {
        if reported_total > 0 {
            self.state["total_packages"] = json!(reported_total);
        }
        let total = integer(&self.state, "total_packages");
        let visible = integer(&self.state, "completed_packages").max(completed);
        self.state["completed_packages"] = json!(if total > 0 {
            visible.min(total)
        } else {
            visible
        });
        if total > 0 {
            self.state["progress"] = json!(100.0 * visible.min(total) as f64 / total as f64);
        }
        self.publish();
    }
    fn read_install_log(&mut self) {
        let Ok(mut log) = fs::File::open(PACMAN_LOG) else {
            return;
        };
        if log
            .metadata()
            .map(|m| m.len() < self.log_offset)
            .unwrap_or(false)
        {
            self.log_offset = 0;
        }
        if log.seek(SeekFrom::Start(self.log_offset)).is_err() {
            return;
        }
        let mut data = Vec::new();
        if log.read_to_end(&mut data).is_err() {
            return;
        }
        self.log_offset += data.len() as u64;
        self.log_buffer.push_str(&String::from_utf8_lossy(&data));
        let operation =
            Regex::new(r"\[ALPM\]\s+(?:upgraded|installed|downgraded|reinstalled|removed)\s+")
                .unwrap();
        let mut completed = 0;
        while let Some(newline) = self.log_buffer.find('\n') {
            if operation.is_match(&self.log_buffer[..newline]) {
                completed += 1;
            }
            self.log_buffer.drain(..=newline);
        }
        if completed > 0 {
            self.log_completed += completed;
            self.install_progress(self.log_completed, 0);
        }
    }
    fn process_install_output(&mut self, pending: &mut String, chunk: &str) {
        pending.push_str(&chunk.replace('\r', "\n"));
        let operation = Regex::new(r"\(\s*(\d+)\s*/\s*(\d+)\s*\)\s+(?:upgrading|downgrading|installing|reinstalling|removing)").unwrap();
        while let Some(newline) = pending.find('\n') {
            if let Some(found) = operation.captures(&pending[..newline]) {
                let completed = found[1].parse::<i64>().unwrap_or(0);
                let total = found[2].parse::<i64>().unwrap_or(0);
                if total > 0 {
                    self.output_completed = self.output_completed.max(completed);
                    self.install_progress(self.output_completed, total);
                }
            }
            pending.drain(..=newline);
        }
    }
    fn file_conflict(&mut self, output: &str) -> bool {
        match file_recovery::recover(output, &mut self.recovered_files) {
            Ok(file_recovery::Recovery::Preserved(backups)) if !backups.is_empty() => {
                let (original, preserved) = backups.last().unwrap();
                self.state["recovery_original_file"] = json!(original.to_string_lossy());
                self.state["recovery_preserved_file"] = json!(preserved.to_string_lossy());
                self.state["recovery_notice_type"] = json!("file-conflict");
                self.state["recovery_notice_id"] = json!(chrono::Utc::now().timestamp_millis());
                self.publish();
                append_log(&format!(
                    "[file recovery batch complete] {} files preserved; retrying installation\n",
                    backups.len()
                ));
                true
            }
            Ok(file_recovery::Recovery::Owners(owners)) => self.remove_file_owners(owners),
            Ok(_) => false,
            Err(reason) => {
                append_log(&format!("\n[file recovery stopped] {reason}\n"));
                false
            }
        }
    }
    fn remove_file_owners(&mut self, owners: BTreeSet<String>) -> bool {
        // Decide for the whole batch first. Never remove an automatic owner
        // before discovering that another owner is protected or needs consent.
        let policy = Policy::read();
        let blocker = owners
            .iter()
            .map(|name| (policy.classify(name), name))
            .min();
        if !self.installer {
            if let Some((kind, package)) = blocker.filter(|(kind, _)| *kind != Removal::Automatic) {
                self.state["recovery_package"] = json!(package);
                append_log(&format!("[file owner requires action] {package}\n"));
                self.fail(if kind == Removal::Protected {
                    package_policy::PROTECTED_ERROR
                } else {
                    package_policy::WARNING_ERROR
                });
                return false;
            }
        }
        if owners.iter().any(|name| self.removed_owners.contains(name)) {
            append_log("[file recovery stopped] a removed owner returned; refusing a retry loop\n");
            return false;
        }
        let mut args = arguments(&["-Rdd", "--noconfirm", "--"]);
        args.extend(owners.iter().cloned());
        append_log(&format!(
            "[file owner removal] {}\n",
            owners.iter().cloned().collect::<Vec<_>>().join(", ")
        ));
        // Let Pacman acquire its own lock. Never delete a lock held by another
        // transaction, and remove packages through Pacman, not by overwriting files.
        let result = run(PACMAN, &args, Duration::from_secs(u64::MAX / 4), &[]);
        append_log(&String::from_utf8_lossy(&result.output));
        if !result.started || !result.finished || result.exit_code != 0 {
            if let Some(failure) =
                operational_error::classify(&String::from_utf8_lossy(&result.output))
            {
                self.fail(failure.code());
            }
            return false;
        }
        self.removed_owners.extend(owners);
        self.state["recovery_removed_packages"] = json!(self.removed_owners);
        self.state["recovery_notice_type"] = json!("packages-removed");
        self.state["recovery_notice_id"] = json!(chrono::Utc::now().timestamp_millis());
        self.publish();
        true
    }
    fn install(&mut self) {
        loop {
            append_log("\n[installation]\n");
            self.state["phase"] = json!("installing");
            self.state["completed_packages"] = json!(0);
            self.state["progress"] = json!(0);
            self.state["speed"] = json!("");
            self.publish();
            self.log_offset = fs::metadata(PACMAN_LOG).map(|m| m.len()).unwrap_or(0);
            let Ok(mut process) = Process::interactive_pacman(&["-Syu", "--color", "never"]) else {
                append_log("[installation spawn failed] could not start Pacman\n");
                self.fail("INSTALL_FAILED");
                return;
            };
            let mut output = String::new();
            let mut pending = String::new();
            let mut prompts = String::new();
            let mut tick = Instant::now();
            while !process.finished() {
                let data = process.receive(Duration::from_millis(10));
                let chunk = String::from_utf8_lossy(&data);
                append_log(&chunk);
                append_bounded(&mut output, &chunk);
                if !answer_prompts(&mut process, &mut prompts, &chunk, self.installer, false) {
                    process.stop();
                    self.fail("INSTALL_FAILED");
                    return;
                }
                self.process_install_output(&mut pending, &chunk);
                if tick.elapsed() >= Duration::from_millis(250) {
                    tick = Instant::now();
                    self.read_install_log();
                }
            }
            self.process_install_output(&mut pending, "\n");
            self.read_install_log();
            if process.exit_code() == 0 && !database_unusable_after_refresh(&output) {
                self.state["progress"] = json!(100);
                self.state["completed_packages"] = self.state["total_packages"].clone();
                self.state["error"] = json!("");
                self.phase("complete");
                return;
            }
            append_log(&format!("[Pacman failed] exit={}\n", process.exit_code()));
            match self.recover_signing_key(&output, process.exit_code()) {
                Some(true) => continue,
                Some(false) => return,
                None => {
                    if let Some(failure) = operational_error::classify(&output) {
                        self.fail(failure.code());
                        return;
                    }
                    if self.file_conflict(&output) {
                        continue;
                    }
                    if self.state["phase"] == "failed" {
                        return;
                    }
                }
            }
            self.fail("INSTALL_FAILED");
            return;
        }
    }
}
fn installer_answer(text: &str) -> Option<(usize, &'static [u8])> {
    if let Some(end) = text.find("Proceed with download? [Y/n]") {
        return Some((end + "Proceed with download? [Y/n]".len(), b"y\n"));
    }
    if let Some(candidate) = conflict::package_conflict(text) {
        return Some((candidate.end, b"y\n"));
    }
    // All other questions retain the desktop defaults, including rejecting
    // unknown key imports and arbitrary file deletion prompts.
    installation_answer(text)
}

fn download_answer(text: &str, installer: bool) -> Option<(usize, &'static [u8])> {
    if installer {
        return installer_answer(text);
    }
    if let Some(candidate) = replacement::parse(text) {
        let approved = replacement::approve("/var/lib/pacman", &candidate);
        return Some((candidate.end, if approved { b"y\n" } else { b"n\n" }));
    }
    // Preserve Pacman's download and keyring defaults without approving an
    // unrelated question just because the default is yes.
    let line = text
        .trim_end()
        .lines()
        .last()?
        .trim()
        .trim_start_matches(":: ");
    let approved = line == "Proceed with download? [Y/n]"
        || (line.starts_with("Import PGP key ") && line.ends_with("? [Y/n]"))
        || line == "Do you want to delete it? [Y/n]";
    flu_core::runtime::yes_no_prompt(line)
        .then_some((text.len(), if approved { b"y\n" } else { b"n\n" }))
}

fn answer_prompts(
    process: &mut Process,
    pending: &mut String,
    chunk: &str,
    installer: bool,
    downloading: bool,
) -> bool {
    if chunk.is_empty() {
        return true;
    }
    append_bounded(pending, chunk);
    let answer = match replacement::selection("/var/lib/pacman", pending) {
        Ok(answer) => answer,
        Err(reason) => {
            append_log(&format!("[provider selection] {reason}\n"));
            return false;
        }
    };
    let response = if let Some(selection) = &answer {
        Some((pending.len(), selection.as_bytes()))
    } else if downloading {
        download_answer(pending, installer)
    } else if installer {
        installer_answer(pending)
    } else {
        installation_answer(pending)
    };
    if let Some((end, answer)) = response {
        if !process.answer(answer, false, Instant::now() + Duration::from_secs(5)) {
            append_log("[prompt answer failed] Pacman input closed or timed out\n");
            return false;
        }
        pending.drain(..end);
    }
    true
}

fn installer_main() -> u8 {
    if unsafe { libc::geteuid() } != 0 {
        eprintln!("Installer mode requires an already privileged caller");
        return 1;
    }
    let mut worker = Worker::new();
    worker.installer = true;
    worker.state =
        json!({"phase":"starting", "progress":0, "error":"", "worker_pid":std::process::id()});
    worker.publish();
    if pacman_running() || Path::new(LOCK).exists() {
        worker.fail("DATABASE_LOCKED");
    } else {
        let trust = run(
            "/usr/bin/pacman-key",
            &arguments(&["--updatedb"]),
            Duration::from_secs(60),
            &[],
        );
        if !trust.started || !trust.finished || trust.exit_code != 0 {
            append_log(&String::from_utf8_lossy(&trust.output));
            worker.fail("SIGNATURE_INVALID");
        } else if worker.prepare() && worker.download() {
            worker.install();
        }
    }
    let code = if worker.state["phase"] == "complete" {
        0
    } else {
        1
    };
    if code == 0 {
        let stamp =
            json!({flu_core::runtime::LAST_UPDATE_KEY: flu_core::runtime::current_update_date()});
        if !write_json(flu_core::runtime::LAST_UPDATE, &stamp) {
            worker.fail("FILESYSTEM_ERROR");
        }
    }
    let code = if worker.state["phase"] == "complete" {
        0
    } else {
        1
    };
    let mut out = std::io::stdout().lock();
    let _ = writeln!(
        out,
        "{}",
        json!({"protocol":1,"event":"finished","code":code,"state":worker.state})
    );
    let _ = out.flush();
    code
}

fn installation_answer(text: &str) -> Option<(usize, &'static [u8])> {
    if let Some(candidate) = replacement::parse(text) {
        let approved = replacement::approve("/var/lib/pacman", &candidate);
        return Some((candidate.end, if approved { b"y\n" } else { b"n\n" }));
    }
    if let Some(candidate) = conflict::package_conflict(text) {
        let approved = conflict::verified_fluffnet(
            "/var/lib/pacman",
            &candidate.incoming,
            candidate.version.as_deref(),
        );
        append_log(&format!(
            "\n[package conflict {}] {} -> {}\n",
            if approved { "verified" } else { "declined" },
            candidate.removed,
            candidate.incoming
        ));
        return Some((candidate.end, if approved { b"y\n" } else { b"n\n" }));
    }
    // Preserve normal installation confirmations. Never
    // approve an unrecognized removal, key import, or destructive prompt.
    let question = Regex::new(r"(?m)([^\n]*\?(?:\s*\[[Yy]/[Nn]\]))").unwrap();
    let found = question.captures(text)?;
    let prompt = found[1].trim().trim_start_matches(":: ");
    let approved = prompt.starts_with("Proceed with installation?");
    Some((
        found.get(0).unwrap().end(),
        if approved { b"y\n" } else { b"n\n" },
    ))
}
fn append_bounded(output: &mut String, chunk: &str) {
    output.push_str(chunk);
    if output.len() > MAX_OUTPUT {
        let mut offset = output.len() - MAX_OUTPUT;
        while !output.is_char_boundary(offset) {
            offset += 1;
        }
        output.drain(..offset);
    }
}
fn cache_archive_name(location: &str) -> Option<String> {
    // Pacman prints archive URLs. Decode the filename, but never let encoded
    // separators or parent components escape the package cache directory.
    archive_name(location).filter(|name| !name.contains('/') && name != "..")
}

fn main() -> std::process::ExitCode {
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args == ["--reboot-before"] || args == ["--reboot-after"] {
        if !flu_core::reboot::pacman_hook(args[0] == "--reboot-before") {
            eprintln!("FLU: could not record restart information for this transaction.");
        }
        // Restart tracking must never prevent or fail a Pacman transaction.
        return std::process::ExitCode::SUCCESS;
    }

    if args.first().is_some_and(|arg| arg == "--installer") {
        return installer::launch(&args);
    }
    if args == ["--installer-in-target"] {
        return std::process::ExitCode::from(installer_main());
    }
    if !args.is_empty() {
        return std::process::ExitCode::FAILURE;
    }
    desktop_main();
    std::process::ExitCode::SUCCESS
}

fn desktop_main() {
    let mut worker = Worker::new();
    if flu_core::reboot::blocked() {
        worker.fail("REBOOT_REQUIRED");
        return;
    }
    worker.reboot = Some(flu_core::reboot::Snapshot::capture());
    // Acquire before any Pacman operation, and keep the descriptor alive across
    // preparation, download, installation, package hooks and recovery retries.
    // Closing the application does not affect this system-service-owned lock.
    let inhibitor = match power::SleepInhibitor::acquire() {
        Ok(inhibitor) => inhibitor,
        Err(error) => {
            append_log(&format!("[sleep inhibition failed] {error}\n"));
            worker.fail("SLEEP_INHIBITOR_FAILED");
            return;
        }
    };
    append_log("[sleep inhibition acquired]\n");
    if worker.prepare() && worker.download() {
        worker.install();
    }
    drop(inhibitor);
    append_log("[sleep inhibition released]\n");
}

#[cfg(test)]
mod tests {
    #[test]
    fn downloads_do_not_accept_arbitrary_default_yes_questions() {
        for prompt in [
            ":: Proceed with download? [Y/n]",
            ":: Import PGP key ABC, \"Test Maintainer\"? [Y/n]",
            ":: Do you want to delete it? [Y/n]",
        ] {
            assert_eq!(super::download_answer(prompt, false).unwrap().1, b"y\n");
        }
        for prompt in [
            ":: Import PGP key ABC? [y/N]",
            ":: Replace broken prompt? [Y/n]",
            ":: foo and bar are in conflict. Remove bar? [y/N]",
            ":: Remove base? [Y/n]",
            ":: Do you want to skip the above package for this upgrade? [y/N]",
            ":: Install anyway? [Y/n]",
        ] {
            assert_eq!(super::download_answer(prompt, false).unwrap().1, b"n\n");
        }
        assert!(super::download_answer(":: Proceed with download? [Y/", false).is_none());
    }

    #[test]
    fn installer_only_approves_package_conflicts() {
        assert_eq!(
            super::installer_answer(
                ":: ordinary-2-1 and base-1-1 are in conflict. Remove base? [y/N]"
            )
            .unwrap()
            .1,
            b"y\n"
        );
        for prompt in [
            ":: Import PGP key ABC? [Y/n]",
            ":: Delete file? [Y/n]",
            ":: Remove base? [y/N]",
        ] {
            assert_eq!(super::installer_answer(prompt).unwrap().1, b"n\n");
        }
    }
    #[test]
    fn installation_prompts_preserve_safe_defaults() {
        assert_eq!(
            super::installation_answer(":: Proceed with installation? [Y/n]")
                .unwrap()
                .1,
            b"y\n"
        );
        for prompt in [
            ":: Remove base? [y/N]",
            ":: Import PGP key ABC? [Y/n]",
            ":: Delete file? [Y/n]",
        ] {
            assert_eq!(super::installation_answer(prompt).unwrap().1, b"n\n");
        }
        assert!(super::installation_answer(":: Proceed with installation? [Y/").is_none());
    }
    use super::{DownloadRate, cache_archive_name};
    use flu_core::{
        desktop::download_time_remaining,
        notifications::{Strings, progress_properties},
    };
    use serde_json::json;
    use std::time::{Duration, Instant};

    #[test]
    fn rate_preserves_three_sample_smoothing_at_one_second_intervals() {
        let start = Instant::now();
        let mut rate = DownloadRate::new(0, start);
        for (second, bytes, expected) in [
            (1, 100, 100),
            (2, 300, 150),
            (3, 600, 200),
            (4, 1200, 1100 / 3),
        ] {
            assert_eq!(
                rate.sample(bytes, start + Duration::from_secs(second)),
                expected
            );
            assert!(rate.samples.len() <= 3);
        }
    }

    #[test]
    fn rate_normalizes_delayed_and_fractional_ticks() {
        let start = Instant::now();
        let mut rate = DownloadRate::new(0, start);
        for (millis, bytes) in [(500, 50), (2500, 250), (3750, 375), (8750, 875)] {
            assert_eq!(
                rate.sample(bytes, start + Duration::from_millis(millis)),
                100
            );
        }
    }

    #[test]
    fn rate_weights_samples_by_duration_not_sample_count() {
        let start = Instant::now();
        let mut rate = DownloadRate::new(0, start);
        assert_eq!(rate.sample(100, start + Duration::from_secs(1)), 100);
        // The next interval transfers 900 bytes in three seconds. Together
        // these intervals average 1000 / 4, not (100 + 300) / 2.
        assert_eq!(rate.sample(1000, start + Duration::from_secs(4)), 250);
    }

    #[test]
    fn rate_excludes_cached_bytes_and_resets_on_retry() {
        let start = Instant::now();
        let mut rate = DownloadRate::new(5000, start);
        assert_eq!(rate.sample(5200, start + Duration::from_secs(2)), 100);
        let mut retry = DownloadRate::new(5200, start + Duration::from_secs(30));
        assert_eq!(retry.sample(5600, start + Duration::from_secs(31)), 400);
    }

    #[test]
    fn rate_ignores_zero_or_backwards_time_without_losing_bytes() {
        let start = Instant::now();
        let mut rate = DownloadRate::new(0, start);
        assert_eq!(rate.sample(10, start), 0);
        assert_eq!(rate.sample(20, start - Duration::from_secs(1)), 0);
        assert_eq!(rate.sample(100, start + Duration::from_secs(1)), 100);
        assert_eq!(rate.sample(200, start + Duration::from_secs(1)), 100);
        assert_eq!(rate.sample(300, start + Duration::from_secs(2)), 150);
    }

    #[test]
    fn rate_decays_during_stalls_and_handles_cache_restarts() {
        let start = Instant::now();
        let mut rate = DownloadRate::new(0, start);
        for (second, bytes, expected) in [
            (1, 300, 300),
            (2, 300, 150),
            (3, 300, 100),
            (4, 300, 0),
            (5, 0, 0),
            (6, 300, 100),
        ] {
            assert_eq!(
                rate.sample(bytes, start + Duration::from_secs(second)),
                expected
            );
        }
    }

    #[test]
    fn rate_uses_wide_arithmetic_and_bounds_extreme_results() {
        let start = Instant::now();
        let mut rate = DownloadRate::new(0, start);
        assert_eq!(
            rate.sample(i64::MAX, start + Duration::from_nanos(1)),
            i64::MAX
        );
        let mut rate = DownloadRate::new(0, start);
        assert_eq!(
            rate.sample(i64::MAX, start + Duration::from_secs(2)),
            i64::MAX / 2
        );
    }

    #[test]
    fn elapsed_time_rate_drives_shared_panel_and_notification_estimate() {
        let start = Instant::now();
        let mut rate = DownloadRate::new(5000, start);
        let speed = rate.sample(5200, start + Duration::from_secs(2));
        let mut state = json!({
            "phase": "downloading",
            "total_download_bytes": 14800,
            "downloaded_bytes": 5200,
            "download_speed_bytes": speed,
        });
        assert_eq!(download_time_remaining(&state).as_deref(), Some("1:36"));
        let properties = progress_properties(&state, &Strings::new());
        assert_eq!(u64::try_from(&properties["speed"]).unwrap(), 100);
        assert!(
            <&str>::try_from(&properties["infoMessage"])
                .unwrap()
                .contains("1:36")
        );
        for second in 3..=5 {
            state["download_speed_bytes"] =
                json!(rate.sample(5200, start + Duration::from_secs(second)));
        }
        assert_eq!(download_time_remaining(&state), None);
        let properties = progress_properties(&state, &Strings::new());
        assert!(
            !<&str>::try_from(&properties["infoMessage"])
                .unwrap()
                .contains("Estimated time:")
        );
    }

    #[test]
    fn cache_names_decode_unicode_and_ignore_url_query() {
        assert_eq!(
            cache_archive_name("https://example.org/repo/caf%C3%A9-1-1.pkg.tar.zst?download=1"),
            Some("café-1-1.pkg.tar.zst".into())
        );
    }

    #[test]
    fn cache_names_cannot_escape_through_encoded_path_components() {
        for location in [
            "not a URL",
            "https://example.org/repo/%2Fetc%2Fpasswd",
            "https://example.org/repo/..%2F..%2Fetc%2Fpasswd",
        ] {
            assert_eq!(cache_archive_name(location), None, "{location}");
        }
    }
}
