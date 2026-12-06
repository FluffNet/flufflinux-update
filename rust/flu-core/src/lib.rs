//! Update decisions independent of Qt and the privileged process runner.

mod battery;
pub mod conflict;
pub mod desktop;
pub mod locale;
pub mod notifications;
pub mod operational_error;
pub mod package_policy;
pub mod replacement;
pub mod runtime;
pub mod signing_key;

pub mod reboot;
