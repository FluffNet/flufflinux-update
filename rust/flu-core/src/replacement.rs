//! Architecture-aware replacements and providers from the transaction's sync database.
use crate::{
    operational_error,
    package_policy::valid_name,
    runtime::{PACMAN, arguments, run},
    signing_key::CommandResult,
};
use regex::Regex;
use std::{collections::BTreeSet, sync::LazyLock, time::Duration};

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
    Ok(matches_architecture(arch, &architectures()?))
}

fn architectures() -> Result<String, String> {
    // pacman-conf expands Includes and Architecture=auto. In installer mode
    // this runs inside the target, using its configuration rather than the host's.
    let mut allowed = query("/usr/bin/pacman-conf", &["Architecture"])?;
    if allowed.trim().is_empty() {
        allowed = query("/usr/bin/uname", &["-m"])?;
    }
    Ok(allowed)
}

/// Only answer a complete menu at the end of the current prompt buffer.
/// Never send an empty response to a provider prompt without checking the default.
pub fn selection(database: &str, text: &str) -> Result<Option<String>, String> {
    selection_with(text, |repo, name| compatible(database, Some(repo), name))
}

fn selection_with(
    text: &str,
    mut allowed: impl FnMut(&str, &str) -> Result<bool, String>,
) -> Result<Option<String>, String> {
    let text = text.trim_end();
    if text.ends_with("Enter a selection (default=all):") {
        return Ok(Some("\n".into()));
    }
    if !text.ends_with("):") {
        return Ok(None);
    }
    static MENU: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?m)^:: There are ([0-9]+) providers available for [^\n]+:$").unwrap()
    });
    static NUMBER: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?m)^Enter a number \(default=([0-9]+)\):\z").unwrap());
    let Some(prompt) = NUMBER.captures(text) else {
        return Ok(None);
    };
    let invalid = "incomplete provider menu";
    let menu = MENU.captures_iter(text).last().ok_or(invalid)?;
    let count = menu[1].parse::<usize>().map_err(|_| invalid)?;
    let default = prompt[1].parse::<usize>().map_err(|_| invalid)?;
    let mut choices = Vec::new();
    let mut repo = None;
    for line in text[menu.get(0).unwrap().end()..prompt.get(0).unwrap().start()].lines() {
        if let Some(name) = line.strip_prefix(":: Repository ") {
            repo = Some(name.trim());
            continue;
        }
        let mut words = line.split_whitespace();
        while let Some(index) = words.next() {
            let name = words.next().ok_or(invalid)?;
            if index.strip_suffix(')').and_then(|s| s.parse().ok()) != Some(choices.len() + 1)
                || !valid_name(name)
            {
                return Err(invalid.into());
            }
            choices.push((repo.ok_or(invalid)?, name));
        }
    }
    if count != choices.len() || !(1..=count).contains(&default) {
        return Err(invalid.into());
    }
    for index in std::iter::once(default).chain((1..=count).filter(|i| *i != default)) {
        let (repo, name) = choices[index - 1];
        if allowed(repo, name)? {
            return Ok(Some(format!("{index}\n")));
        }
    }
    Err("no compatible provider".into())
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

fn uninstalled(database: &str, package: &str) -> bool {
    // Never silently hold back an installed package.
    let local = run(
        PACMAN,
        &arguments(&["--dbpath", database, "-Qq", "--", package]),
        Duration::from_secs(10),
        &[],
    );
    local.started
        && local.finished
        && local.exit_code == 1
        && String::from_utf8_lossy(&local.output).trim()
            == format!("error: package '{package}' was not found")
}

fn uninstalled_replacer(database: &str, package: &str) -> bool {
    uninstalled(database, package)
        && query(PACMAN, &["--dbpath", database, "-Si", "--", package]).is_ok_and(|info| {
            info.lines()
                .filter_map(|line| line.split_once(':'))
                .any(|(key, value)| {
                    key.trim() == "Replaces" && !value.trim().is_empty() && value.trim() != "None"
                })
        })
}

/// Pacman's --print silently accepts replacements and the first provider.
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
    let format = format!("FLU_ARCH|%a|%n|{format}");
    let allowed = architectures();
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
            &format,
        ]);
        if !ignored.is_empty() {
            args.extend([
                "--ignore".into(),
                ignored.iter().cloned().collect::<Vec<_>>().join(","),
            ]);
        }
        let mut result = run(PACMAN, &args, Duration::from_secs(120), &[]);
        let output = String::from_utf8_lossy(&result.output);
        // libalpm can return success even for foreign dependencies it added
        // during dependency resolution. Retry the preview without those names.
        if result.started && result.finished && result.exit_code == 0 {
            let mut clean = String::new();
            let mut retry = false;
            for line in output.lines() {
                if let Some(row) = line.strip_prefix("FLU_ARCH|") {
                    let Some((arch, rest)) = row.split_once('|') else {
                        continue;
                    };
                    let Some((name, payload)) = rest.split_once('|') else {
                        continue;
                    };
                    if !allowed
                        .as_ref()
                        .is_ok_and(|list| matches_architecture(arch, list))
                    {
                        if allowed.is_err()
                            || !valid_name(name)
                            || !uninstalled(database, name)
                            || !ignored.insert(name.into())
                            || attempt == 127
                        {
                            result.exit_code = 1;
                            diagnostics.push_str("[cannot resolve package architecture]\n");
                            break;
                        }
                        diagnostics
                            .push_str(&format!("[foreign dependency skipped in preview] {name}\n"));
                        retry = true;
                    }
                    clean.push_str(payload);
                } else {
                    clean.push_str(line);
                }
                clean.push('\n');
            }
            if retry && result.exit_code == 0 {
                continue;
            }
            result.output = [diagnostics.as_bytes(), clean.as_bytes()].concat();
            return result;
        }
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
    fn provider_selection_respects_repository_order_and_default() {
        let menu = ":: There are 3 providers available for renderer>=1:\n\
                    :: Repository first\n1) a  2) b\n:: Repository second\n3) c\n\n\
                    Enter a number (default=2): ";
        for (repo, name, expected) in [
            ("first", "a", "1\n"),
            ("first", "b", "2\n"),
            ("second", "c", "3\n"),
        ] {
            let answer = selection_with(menu, |r, n| Ok(r == repo && n == name)).unwrap();
            assert_eq!(answer.as_deref(), Some(expected));
        }
        assert_eq!(
            selection_with(menu, |_, _| Ok(true)).unwrap().as_deref(),
            Some("2\n")
        );
        assert!(selection_with(menu, |_, _| Ok(false)).is_err());
        assert!(selection_with(menu, |_, _| Err("metadata unavailable".into())).is_err());
    }

    #[test]
    fn incomplete_and_unrelated_prompts_never_select_a_provider() {
        let menu = ":: There are 2 providers available for v:\n:: Repository r\n1) a  2) b\n\nEnter a number (default=1):";
        for end in 0..menu.len() {
            assert!(
                selection_with(&menu[..end], |_, _| panic!())
                    .unwrap()
                    .is_none()
            );
        }
        for bad in [
            menu.replace("2) b", ""),
            menu.replace("1) a", "3) a"),
            menu.replace("default=1", "default=0"),
            "Enter a number (default=1):".into(),
        ] {
            assert!(selection_with(&bad, |_, _| panic!()).is_err());
        }
        assert_eq!(
            selection_with("Enter a selection (default=all): ", |_, _| panic!())
                .unwrap()
                .as_deref(),
            Some("\n")
        );
    }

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
