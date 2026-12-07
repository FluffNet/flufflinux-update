//! Shared package removal policy for planning and file ownership conflicts.
use crate::runtime::POLICY;
use serde_json::Value;
use std::{collections::BTreeSet, fs};

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Removal {
    Protected,
    Warning,
    Automatic,
}

pub struct Policy {
    protected: BTreeSet<String>,
    warning: BTreeSet<String>,
    valid: bool,
}
impl Policy {
    pub fn read() -> Self {
        let document = fs::read(POLICY)
            .ok()
            .and_then(|data| serde_json::from_slice::<Value>(&data).ok());
        let names = |key: &str| {
            document
                .as_ref()
                .and_then(|d| d[key].as_array())
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .collect()
        };
        Self {
            protected: names("protected"),
            warning: names("warning"),
            valid: document.is_some_and(|d| d.is_object()),
        }
    }
    pub fn classify(&self, package: &str) -> Removal {
        if !self.valid || self.protected.contains(package) {
            Removal::Protected
        } else if self.warning.contains(package) {
            Removal::Warning
        } else {
            Removal::Automatic
        }
    }
}

pub fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"@._+:-".contains(&c))
}

pub const PROTECTED_ERROR: &str = "PROTECTED_FILE_OWNER";
pub const WARNING_ERROR: &str = "WARNING_FILE_OWNER";

pub fn action(error: &str) -> Option<&'static str> {
    match error {
        PROTECTED_ERROR => Some("protected"),
        WARNING_ERROR => Some("warning"),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn priority_and_default_match_existing_policy() {
        let mut policy = Policy {
            protected: BTreeSet::from(["protected".into(), "both".into()]),
            warning: BTreeSet::from(["warning".into(), "both".into()]),
            valid: true,
        };
        assert!(policy.classify("other") == Removal::Automatic);
        assert!(policy.classify("warning") == Removal::Warning);
        assert!(policy.classify("both") == Removal::Protected);
        policy.valid = false;
        assert!(policy.classify("other") == Removal::Protected);
    }
}
