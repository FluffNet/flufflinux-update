//! Architecture-aware replacements using the same sync database as the transaction.
use crate::{
    operational_error,
    package_policy::valid_name,
    runtime::{PACMAN, arguments, run},
    signing_key::CommandResult,
};
use regex::Regex;
use std::{collections::BTreeSet, time::Duration};

pub struct Replacement {
    pub removed: String,
    pub repository: Option<String>,
    pub incoming: String,
    pub end: usize,
}

pub fn parse(text: &str) -> Option<Replacement> {
    let pattern = Regex::new(r"(?m)(?:^|\n)(?::: )?Replace ([A-Za-z0-9@._+:-]+) with (?:([A-Za-z0-9@._+:-]+)/)?([A-Za-z0-9@._+:-]+)\? \[Y/n\]").unwrap();
    let found = pattern.captures(text)?;
    Some(Replacement {
        removed: found[1].into(),
        repository: found.get(2).map(|m| m.as_str().into()),
        incoming: found[3].into(),
        end: found.get(0)?.end(),
    })
}

fn query(program: &str, args: &[&str]) -> Result<String, String> {
    let result = run(program, &arguments(args), Duration::from_secs(10), &[]);
    if result.started && result.finished && result.exit_code == 0 {
        Ok(String::from_utf8_lossy(&result.output).into_owned())
    } else {
        Err(format!(
            "metadata query failed: {program}, exit {}",
            result.exit_code
        ))
    }
}

fn package_architecture<'a>(
    text: &'a str,
    repository: Option<&str>,
    package: &str,
) -> Option<&'a str> {
    let field = |name: &str| {
        let mut values = text.lines().filter_map(|line| {
            let (key, value) = line.split_once(':')?;
            (key.trim() == name).then_some(value.trim())
        });
        let first = values.next()?;
        values.next().is_none().then_some(first)
    };
    let repo = field("Repository")?;
    let arch = field("Architecture")?;
    (field("Name")? == package
        && repository.is_none_or(|expected| expected == repo)
        && valid_name(repo)
        && valid_name(arch))
    .then_some(arch)
}

fn matches_architecture(arch: &str, allowed: &str) -> bool {
    arch == "any" || allowed.split_whitespace().any(|value| value == arch)
}

fn compatible(database: &str, repository: Option<&str>, package: &str) -> Result<bool, String> {
    if !valid_name(package) || repository.is_some_and(|repo| !valid_name(repo)) {
        return Err("invalid replacement identity".into());
    }
    let target = repository.map_or_else(|| package.into(), |repo| format!("{repo}/{package}"));
    // -Si reads metadata without preparing a transaction, so it can inspect a
    // foreign-architecture candidate that -Sp would reject before printing.
    let info = query(PACMAN, &["--dbpath", database, "-Si", "--", &target])?;
    let arch = package_architecture(&info, repository, package)
        .ok_or("missing or ambiguous package architecture")?;
    if arch == "any" {
        return Ok(true);
    }
    // pacman-conf expands Includes and Architecture=auto. In installer mode
    // this runs inside the target, using its configuration rather than the host's.
    let mut allowed = query("/usr/bin/pacman-conf", &["Architecture"])?;
    if allowed.trim().is_empty() {
        allowed = query("/usr/bin/uname", &["-m"])?;
    }
    Ok(matches_architecture(arch, &allowed))
}

pub fn approve(database: &str, candidate: &Replacement) -> bool {
    match compatible(
        database,
        candidate.repository.as_deref(),
        &candidate.incoming,
    ) {
        Ok(allowed) => {
            eprintln!(
                "[replacement architecture {}] {}",
                if allowed { "accepted" } else { "declined" },
                candidate.incoming
            );
            allowed
        }
        Err(reason) => {
            eprintln!(
                "[replacement architecture declined] {}: {reason}",
                candidate.incoming
            );
            false
        }
    }
}

fn invalid_architecture_packages(output: &str) -> BTreeSet<String> {
    output
        .lines()
        .filter_map(|line| {
            let label = line
                .strip_prefix(":: package ")?
                .strip_suffix(" does not have a valid architecture")?;
            // Pacman reports name-version-release-architecture. Names may contain
            // hyphens; versions and releases may not.
            let parts: Vec<_> = label.rsplitn(4, '-').collect();
            (parts.len() == 4 && parts.iter().all(|part| !part.is_empty()) && valid_name(parts[3]))
                .then(|| parts[3].to_owned())
        })
        .collect()
}

fn uninstalled_replacer(database: &str, package: &str) -> bool {
    // An incompatible ordinary upgrade must still fail. Exclude only new
    // replacement candidates, never silently hold back an installed package.
    let local = run(
        PACMAN,
        &arguments(&["--dbpath", database, "-Qq", "--", package]),
        Duration::from_secs(10),
        &[],
    );
    if !local.started
        || !local.finished
        || local.exit_code != 1
        || String::from_utf8_lossy(&local.output).trim()
            != format!("error: package '{package}' was not found")
    {
        return false;
    }
    query(PACMAN, &["--dbpath", database, "-Si", "--", package]).is_ok_and(|info| {
        info.lines()
            .filter_map(|line| line.split_once(':'))
            .any(|(key, value)| {
                key.trim() == "Replaces" && !value.trim().is_empty() && value.trim() != "None"
            })
    })
}

/// Pacman's --print silently accepts replacements without invoking prompts.
/// Retry only confirmed architecture failures with transaction-local exclusions.
/// Keep Pacman's architecture and signature validation enabled throughout.
pub fn print_upgrade(
    database: &str,
    refresh: bool,
    format: &str,
    declined: &BTreeSet<String>,
) -> CommandResult {
    let mut ignored = declined.clone();
    let mut diagnostics = String::new();
    for attempt in 0..128 {
        let mut args = arguments(&[
            "--dbpath",
            database,
            if refresh && attempt == 0 {
                "-Syup"
            } else {
                "-Sup"
            },
            "--noconfirm",
            "--print-format",
            format,
        ]);
        if !ignored.is_empty() {
            args.extend([
                "--ignore".into(),
                ignored.iter().cloned().collect::<Vec<_>>().join(","),
            ]);
        }
        let mut result = run(PACMAN, &args, Duration::from_secs(120), &[]);
        let output = String::from_utf8_lossy(&result.output);
        let invalid = invalid_architecture_packages(&output);
        if result.started
            && result.finished
            && result.exit_code != 0
            && !invalid.is_empty()
            && operational_error::classify(&output).is_none()
            && invalid.iter().all(|name| {
                !ignored.contains(name)
                    && uninstalled_replacer(database, name)
                    && compatible(database, None, name) == Ok(false)
            })
        {
            for name in &invalid {
                diagnostics.push_str(&format!(
                    "[replacement architecture skipped in preview] {name}\n"
                ));
            }
            ignored.extend(invalid);
            if attempt < 127 {
                continue;
            }
        }
        result.output.splice(..0, diagnostics.bytes());
        return result;
    }
    unreachable!()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn parses_exact_replacement_and_waits_for_complete_prompt() {
        let text = ":: Starting full system upgrade...\n:: Replace remmina with fluffnet/fnrdp-aarch64? [Y/n]";
        let candidate = parse(text).unwrap();
        assert_eq!(candidate.removed, "remmina");
        assert_eq!(candidate.repository.as_deref(), Some("fluffnet"));
        assert_eq!(candidate.incoming, "fnrdp-aarch64");
        assert_eq!(candidate.end, text.len());
        assert!(parse(":: Replace remmina with fluffnet/fnrdp? [Y/").is_none());
        assert!(parse(":: Delete remmina? [Y/n]").is_none());
    }
    #[test]
    fn metadata_identity_and_architecture_are_required() {
        let info = "Repository : fluffnet\nName : fnrdp\nArchitecture : aarch64\n";
        assert_eq!(
            package_architecture(info, Some("fluffnet"), "fnrdp"),
            Some("aarch64")
        );
        assert!(package_architecture(info, Some("other"), "fnrdp").is_none());
        assert!(package_architecture(info, None, "fnrdp-aarch64").is_none());
        assert!(
            package_architecture(
                &(info.to_owned() + "Architecture : x86_64\n"),
                None,
                "fnrdp"
            )
            .is_none()
        );
        assert!(matches_architecture("any", "aarch64"));
        assert!(matches_architecture("any", "x86_64"));
        assert!(matches_architecture("x86_64", "x86_64\ni686\n"));
        assert!(!matches_architecture("aarch64", "x86_64"));
        assert!(!matches_architecture("x86_64", "aarch64"));
    }
    #[test]
    fn print_failures_extract_names_without_confusing_hyphens_or_epochs() {
        assert_eq!(
            invalid_architecture_packages(
                "error: failed to prepare transaction (package architecture is not valid)\n:: package fnrdp-aarch64-1:2026.11-3-aarch64 does not have a valid architecture\n"
            ),
            BTreeSet::from(["fnrdp-aarch64".into()])
        );
        assert!(
            invalid_architecture_packages(":: package fnrdp does not have a valid architecture")
                .is_empty()
        );
    }
}
