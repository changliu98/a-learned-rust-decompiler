"""Supplemental cases for uu_split::platform::unix::WithEnvVarSet::drop."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 2230
# Uses and helpers every case shares, emitted once at the top of the test module.
# A case never holds two WithEnvVarSet values at once.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::os::unix::ffi::OsStrExt;
use ::std::panic::{AssertUnwindSafe, catch_unwind};

const KEY: &str = "RLCRAFTER_NATIVE_WITH_ENV_VAR_SET_DROP";

/// Holds a variable's value from before the case and puts it back when dropped.
struct Saved {
    key: &'static str,
    value: Option<OsString>,
}

impl Drop for Saved {
    fn drop(&mut self) {
        match self.value.take() {
            Some(value) => unsafe { ::std::env::set_var(self.key, value) },
            None => unsafe { ::std::env::remove_var(self.key) },
        }
    }
}

/// Sets `key` to `value` for the rest of the case.
fn set(key: &'static str, value: impl AsRef<OsStr>) -> Saved {
    let saved = Saved { key, value: ::std::env::var_os(key) };
    unsafe { ::std::env::set_var(key, value) };
    saved
}

/// Removes `key` for the rest of the case.
fn unset(key: &'static str) -> Saved {
    let saved = Saved { key, value: ::std::env::var_os(key) };
    unsafe { ::std::env::remove_var(key) };
    saved
}

/// A guard holding `key` and the value it restores (`None`: the variable was absent).
fn guard(key: &str, recorded: Option<&OsStr>) -> WithEnvVarSet {
    WithEnvVarSet { previous_var_key: String::from(key), previous_var_value: recorded.map(OsStr::to_os_string) }
}

fn os(bytes: &[u8]) -> OsString {
    OsStr::from_bytes(bytes).to_os_string()
}

fn environment() -> Vec<(OsString, OsString)> {
    let mut pairs: Vec<(OsString, OsString)> = ::std::env::vars_os().collect();
    pairs.sort();
    pairs
}

/// `pairs` with `key` removed, then given `value` when there is one.
fn replaced(pairs: &[(OsString, OsString)], key: &str, value: Option<&OsStr>) -> Vec<(OsString, OsString)> {
    let mut pairs: Vec<(OsString, OsString)> = pairs.iter().filter(|(name, _)| name != key).cloned().collect();
    pairs.extend(value.map(|value| (OsString::from(key), value.to_os_string())));
    pairs.sort();
    pairs
}

fn payload_text(payload: Box<dyn ::std::any::Any + Send>) -> String {
    match payload.downcast::<String>() {
        Ok(text) => *text,
        Err(payload) => match payload.downcast::<&'static str>() {
            Ok(text) => (*text).to_string(),
            Err(_) => String::from("<panic payload that is not text>"),
        },
    }
}
'''
CASES = {
    'recorded_value_replaces_the_current_value': r'''
    let _saved = set(KEY, "current");
    let before = environment();
    ::std::mem::drop(guard(KEY, Some(OsStr::new("recorded"))));
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("recorded")), "variable after drop");
    ::std::assert_eq!(environment(), replaced(&before, KEY, Some(OsStr::new("recorded"))), "environment after drop");
    ''',
    'recorded_value_is_set_when_the_variable_is_absent': r'''
    let _saved = unset(KEY);
    let before = environment();
    ::std::mem::drop(guard(KEY, Some(OsStr::new("recorded"))));
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("recorded")), "variable after drop");
    ::std::assert_eq!(environment(), replaced(&before, KEY, Some(OsStr::new("recorded"))), "environment after drop");
    ''',
    'absent_record_removes_the_current_value': r'''
    let _saved = set(KEY, "current");
    let before = environment();
    ::std::mem::drop(guard(KEY, None));
    ::std::assert_eq!(::std::env::var_os(KEY), None, "variable after drop");
    ::std::assert_eq!(environment(), replaced(&before, KEY, None), "environment after drop");
    unsafe { ::std::env::set_var(KEY, "") };
    ::std::mem::drop(guard(KEY, None));
    ::std::assert_eq!(::std::env::var_os(KEY), None, "variable that was empty, after drop");
    ::std::assert_eq!(environment(), replaced(&before, KEY, None), "environment after the second drop");
    ''',
    'absent_record_keeps_an_absent_variable_absent': r'''
    let _saved = unset(KEY);
    let before = environment();
    ::std::mem::drop(guard(KEY, None));
    ::std::assert_eq!(::std::env::var_os(KEY), None, "variable after drop");
    ::std::assert_eq!(environment(), before, "environment after drop");
    ''',
    'empty_recorded_value_sets_an_empty_variable': r'''
    let _saved = set(KEY, "current");
    let before = environment();
    ::std::mem::drop(guard(KEY, Some(OsStr::new(""))));
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::new()), "variable after drop over a value");
    ::std::assert_eq!(environment(), replaced(&before, KEY, Some(OsStr::new(""))), "environment after drop over a value");
    unsafe { ::std::env::remove_var(KEY) };
    ::std::mem::drop(guard(KEY, Some(OsStr::new(""))));
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::new()), "variable after drop over an absent variable");
    ::std::assert_eq!(environment(), replaced(&before, KEY, Some(OsStr::new(""))), "environment after drop over an absent variable");
    ''',
    'non_utf8_recorded_value_is_written_byte_for_byte': r'''
    let recorded = os(b"rec-\xff\xfe-\x80-\xc3\x28");
    let _saved = set(KEY, "current");
    ::std::mem::drop(guard(KEY, Some(&recorded)));
    ::std::assert_eq!(::std::env::var_os(KEY), Some(recorded), "variable after drop");
    ::std::assert!(::std::env::var(KEY).is_err(), "std::env::var reads the non-UTF-8 value as text");
    ''',
    'recorded_values_with_separators_and_whitespace_are_exact': r'''
    let _saved = set(KEY, "current");
    for value in ["a=b=c", "=", "==leading", " leading and trailing ", "line one\nline two\n", "tab\tseparated",
                  "\u{e9}\u{4e16}\u{1f600}", "$HOME ${PATH} `cmd`", "'quoted' \"double\" \\back", "current"] {
        unsafe { ::std::env::set_var(KEY, "current") };
        ::std::mem::drop(guard(KEY, Some(OsStr::new(value))));
        ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from(value)), "variable after drop of {value:?}");
    }
    ''',
    'long_recorded_values_are_exact': r'''
    let recorded: OsString = (0..131072u32).map(|i| char::from(b'a' + (i * 7 % 26) as u8)).collect::<String>().into();
    let _saved = set(KEY, "current");
    ::std::mem::drop(guard(KEY, Some(&recorded)));
    ::std::assert!(::std::env::var_os(KEY).as_ref() == Some(&recorded), "131072-byte value after drop");
    ''',
    'keys_are_used_verbatim': r'''
    let _lower = set("rlcrafter_native_drop_case", "lower current");
    let _upper = set("RLCRAFTER_NATIVE_DROP_CASE", "upper current");
    let _prefix = set("RLCRAFTER_NATIVE_DROP_CAS", "prefix current");
    let _longer = set("RLCRAFTER_NATIVE_DROP_CASE_", "longer current");
    let _unicode = set("RLCRAFTER_NATIVE_DROP_\u{e9}\u{4e16}", "unicode current");
    let before = environment();
    ::std::mem::drop(guard("rlcrafter_native_drop_case", Some(OsStr::new("lower recorded"))));
    let expected = replaced(&before, "rlcrafter_native_drop_case", Some(OsStr::new("lower recorded")));
    ::std::assert_eq!(environment(), expected, "environment after drop of the lower-case key");
    ::std::mem::drop(guard("RLCRAFTER_NATIVE_DROP_CASE", None));
    let expected = replaced(&expected, "RLCRAFTER_NATIVE_DROP_CASE", None);
    ::std::assert_eq!(environment(), expected, "environment after drop of the upper-case key without a value");
    ::std::mem::drop(guard("RLCRAFTER_NATIVE_DROP_\u{e9}\u{4e16}", Some(OsStr::new("unicode recorded"))));
    let expected = replaced(&expected, "RLCRAFTER_NATIVE_DROP_\u{e9}\u{4e16}", Some(OsStr::new("unicode recorded")));
    ::std::assert_eq!(environment(), expected, "environment after drop of the key with non-ASCII characters");
    ::std::assert_eq!(::std::env::var_os(OsStr::from_bytes("RLCRAFTER_NATIVE_DROP_\u{e9}\u{4e16}".as_bytes())),
        Some(OsString::from("unicode recorded")), "key with non-ASCII characters read back by its bytes");
    ''',
    'drop_after_new_restores_the_value_from_before_new_over_later_changes': r'''
    let _saved = set(KEY, "before new");
    let scoped = WithEnvVarSet::new(KEY, OsStr::new("set by new"));
    unsafe { ::std::env::set_var(KEY, "changed after new") };
    ::std::mem::drop(scoped);
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("before new")), "variable changed after new, after drop");
    let scoped = WithEnvVarSet::new(KEY, OsStr::new("set by new"));
    unsafe { ::std::env::remove_var(KEY) };
    ::std::mem::drop(scoped);
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("before new")), "variable removed after new, after drop");
    unsafe { ::std::env::remove_var(KEY) };
    let scoped = WithEnvVarSet::new(KEY, OsStr::new("set by new"));
    unsafe { ::std::env::set_var(KEY, "changed after new") };
    ::std::mem::drop(scoped);
    ::std::assert_eq!(::std::env::var_os(KEY), None, "variable absent before new and changed after new, after drop");
    ''',
    'invalid_recorded_keys_and_values_panic_with_the_std_message': r'''
    let _saved = set(KEY, "unchanged");
    let before = environment();
    for (key, recorded, message) in [
        ("", None, "failed to remove environment variable `\"\"`: Invalid argument (os error 22)"),
        ("", Some(&b"value"[..]), "failed to set environment variable `\"\"` to `\"value\"`: Invalid argument (os error 22)"),
        ("RLCRAFTER_NATIVE=KEY", None,
         "failed to remove environment variable `\"RLCRAFTER_NATIVE=KEY\"`: Invalid argument (os error 22)"),
        ("RLCRAFTER_NATIVE=KEY", Some(&b"value"[..]),
         "failed to set environment variable `\"RLCRAFTER_NATIVE=KEY\"` to `\"value\"`: Invalid argument (os error 22)"),
        ("RLCRAFTER_NATIVE\0KEY", None,
         "failed to remove environment variable `\"RLCRAFTER_NATIVE\\0KEY\"`: file name contained an unexpected NUL byte"),
        (KEY, Some(&b"val\0ue"[..]),
         "failed to set environment variable `\"RLCRAFTER_NATIVE_WITH_ENV_VAR_SET_DROP\"` to `\"val\\0ue\"`: file name contained an unexpected NUL byte"),
    ] {
        let label = ::std::format!("key {key:?}, recorded {:?}", recorded.map(OsStr::from_bytes));
        let value = guard(key, recorded.map(OsStr::from_bytes));
        let outcome = catch_unwind(AssertUnwindSafe(move || ::std::mem::drop(value)));
        let text = match outcome {
            Ok(()) => String::from("<drop returned>"),
            Err(payload) => payload_text(payload),
        };
        ::std::assert_eq!(text, message, "{label}: panic message");
        ::std::assert_eq!(environment(), before, "{label}: environment after the panic");
    }
    ''',
}
