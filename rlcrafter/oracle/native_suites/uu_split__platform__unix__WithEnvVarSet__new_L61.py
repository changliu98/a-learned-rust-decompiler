"""Supplemental cases for uu_split::platform::unix::WithEnvVarSet::new."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 1746
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::os::unix::ffi::OsStrExt;
use ::std::panic::{AssertUnwindSafe, catch_unwind};

const KEY: &str = "RLCRAFTER_NATIVE_WITH_ENV_VAR_SET_NEW";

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

fn assert_fields(guard: &WithEnvVarSet, key: &str, previous: Option<&OsStr>, label: &str) {
    ::std::assert_eq!(guard.previous_var_key, key, "{label}: recorded key");
    ::std::assert_eq!(guard.previous_var_value.as_deref(), previous, "{label}: recorded previous value");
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
    'absent_variable_is_set_and_recorded_as_absent': r'''
    let _saved = unset(KEY);
    let before = environment();
    let guard = WithEnvVarSet::new(KEY, OsStr::new("first value"));
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("first value")), "variable after new");
    assert_fields(&guard, KEY, None, "absent before new");
    ::std::assert_eq!(environment(), replaced(&before, KEY, Some(OsStr::new("first value"))), "environment after new");
    ::std::mem::drop(guard);
    ::std::assert_eq!(::std::env::var_os(KEY), None, "variable after the guard is dropped");
    ::std::assert_eq!(environment(), before, "environment after the guard is dropped");
    ''',
    'present_variable_records_its_previous_value': r'''
    let _saved = set(KEY, "previous value");
    let before = environment();
    let guard = WithEnvVarSet::new(KEY, OsStr::new("replacement"));
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("replacement")), "variable after new");
    assert_fields(&guard, KEY, Some(OsStr::new("previous value")), "present before new");
    ::std::assert_eq!(environment(), replaced(&before, KEY, Some(OsStr::new("replacement"))), "environment after new");
    ::std::mem::drop(guard);
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("previous value")), "variable after the guard is dropped");
    ::std::assert_eq!(environment(), before, "environment after the guard is dropped");
    ''',
    'empty_values_are_present_not_absent': r'''
    let _saved = set(KEY, "");
    let guard = WithEnvVarSet::new(KEY, OsStr::new("not empty"));
    assert_fields(&guard, KEY, Some(OsStr::new("")), "empty before new");
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("not empty")), "variable after new over an empty value");
    ::std::mem::drop(guard);
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::new()), "empty variable after the guard is dropped");
    unsafe { ::std::env::remove_var(KEY) };
    let before = environment();
    let guard = WithEnvVarSet::new(KEY, OsStr::new(""));
    assert_fields(&guard, KEY, None, "absent before new with an empty value");
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::new()), "variable after new with an empty value");
    ::std::assert_eq!(environment(), replaced(&before, KEY, Some(OsStr::new(""))), "environment with the empty variable");
    ::std::mem::drop(guard);
    ::std::assert_eq!(::std::env::var_os(KEY), None, "variable after the guard is dropped");
    ''',
    'non_utf8_values_are_kept_byte_for_byte': r'''
    let previous = os(b"old-\xff\xfe-\x80");
    let value = os(b"new-\xc3\x28-\xed\xa0\x80-\xf8");
    let _saved = set(KEY, &previous);
    let guard = WithEnvVarSet::new(KEY, &value);
    assert_fields(&guard, KEY, Some(previous.as_os_str()), "non-UTF-8 previous value");
    ::std::assert_eq!(::std::env::var_os(KEY), Some(value.clone()), "non-UTF-8 value after new");
    ::std::assert!(::std::env::var(KEY).is_err(), "std::env::var reads the non-UTF-8 value as text");
    ::std::mem::drop(guard);
    ::std::assert_eq!(::std::env::var_os(KEY), Some(previous), "variable after the guard is dropped");
    ''',
    'values_with_separators_and_whitespace_are_exact': r'''
    let _saved = set(KEY, "x=y");
    let mut previous = OsString::from("x=y");
    for value in ["a=b=c", "=", "==leading", " leading and trailing ", "line one\nline two\n", "tab\tseparated",
                  "\u{e9}\u{4e16}\u{1f600}", "$HOME ${PATH} `cmd`", "'quoted' \"double\" \\back"] {
        let guard = WithEnvVarSet::new(KEY, OsStr::new(value));
        let label = ::std::format!("value {value:?}");
        assert_fields(&guard, KEY, Some(previous.as_os_str()), &label);
        ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from(value)), "{label}: variable after new");
        ::std::mem::forget(guard);
        previous = OsString::from(value);
    }
    ''',
    'keys_are_used_verbatim': r'''
    let _lower = set("rlcrafter_native_case_key", "lower before");
    let _upper = set("RLCRAFTER_NATIVE_CASE_KEY", "upper before");
    let _unicode = unset("RLCRAFTER_NATIVE_\u{e9}\u{4e16}_KEY");
    let _prefix = set("RLCRAFTER_NATIVE_CASE_KE", "prefix before");
    let before = environment();
    let guard = WithEnvVarSet::new("rlcrafter_native_case_key", OsStr::new("lower after"));
    assert_fields(&guard, "rlcrafter_native_case_key", Some(OsStr::new("lower before")), "lower-case key");
    ::std::assert_eq!(environment(),
        replaced(&before, "rlcrafter_native_case_key", Some(OsStr::new("lower after"))), "environment after the lower-case key");
    ::std::mem::drop(guard);
    let guard = WithEnvVarSet::new("RLCRAFTER_NATIVE_\u{e9}\u{4e16}_KEY", OsStr::new("unicode after"));
    assert_fields(&guard, "RLCRAFTER_NATIVE_\u{e9}\u{4e16}_KEY", None, "key with non-ASCII characters");
    ::std::assert_eq!(environment(),
        replaced(&before, "RLCRAFTER_NATIVE_\u{e9}\u{4e16}_KEY", Some(OsStr::new("unicode after"))),
        "environment after the key with non-ASCII characters");
    ::std::assert_eq!(::std::env::var_os(OsStr::from_bytes("RLCRAFTER_NATIVE_\u{e9}\u{4e16}_KEY".as_bytes())),
        Some(OsString::from("unicode after")), "key with non-ASCII characters read back by its bytes");
    ::std::mem::drop(guard);
    ::std::assert_eq!(environment(), before, "environment after both guards are dropped");
    ''',
    'nested_guards_record_each_intermediate_value': r'''
    let _saved = set(KEY, "outer");
    let first = WithEnvVarSet::new(KEY, OsStr::new("middle"));
    let second = WithEnvVarSet::new(KEY, OsStr::new("inner"));
    assert_fields(&first, KEY, Some(OsStr::new("outer")), "first guard");
    assert_fields(&second, KEY, Some(OsStr::new("middle")), "second guard");
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("inner")), "variable under both guards");
    ::std::mem::drop(second);
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("middle")), "variable after the second guard is dropped");
    ::std::mem::drop(first);
    ::std::assert_eq!(::std::env::var_os(KEY), Some(OsString::from("outer")), "variable after the first guard is dropped");
    ''',
    'long_values_are_exact': r'''
    let previous: OsString = (0..70000u32).map(|i| char::from(b'A' + (i % 26) as u8)).collect::<String>().into();
    let value: OsString = (0..131072u32).map(|i| char::from(b'a' + (i * 7 % 26) as u8)).collect::<String>().into();
    let _saved = set(KEY, &previous);
    let guard = WithEnvVarSet::new(KEY, &value);
    ::std::assert!(guard.previous_var_value.as_ref() == Some(&previous), "70000-byte previous value recorded");
    ::std::assert_eq!(guard.previous_var_key, KEY, "recorded key");
    ::std::assert!(::std::env::var_os(KEY).as_ref() == Some(&value), "131072-byte value after new");
    ::std::mem::drop(guard);
    ::std::assert!(::std::env::var_os(KEY).as_ref() == Some(&previous), "70000-byte value after the guard is dropped");
    ''',
    'invalid_keys_and_values_panic_with_the_std_message': r'''
    let _saved = set(KEY, "unchanged");
    let before = environment();
    for (key, value, message) in [
        ("", &b"value"[..], "failed to set environment variable `\"\"` to `\"value\"`: Invalid argument (os error 22)"),
        ("RLCRAFTER_NATIVE=KEY", &b"value"[..],
         "failed to set environment variable `\"RLCRAFTER_NATIVE=KEY\"` to `\"value\"`: Invalid argument (os error 22)"),
        ("=", &b""[..], "failed to set environment variable `\"=\"` to `\"\"`: Invalid argument (os error 22)"),
        ("RLCRAFTER_NATIVE\0KEY", &b"value"[..],
         "failed to set environment variable `\"RLCRAFTER_NATIVE\\0KEY\"` to `\"value\"`: file name contained an unexpected NUL byte"),
        (KEY, &b"val\0ue"[..],
         "failed to set environment variable `\"RLCRAFTER_NATIVE_WITH_ENV_VAR_SET_NEW\"` to `\"val\\0ue\"`: file name contained an unexpected NUL byte"),
    ] {
        let label = ::std::format!("key {key:?}, value {:?}", OsStr::from_bytes(value));
        let outcome = catch_unwind(AssertUnwindSafe(|| WithEnvVarSet::new(key, OsStr::from_bytes(value))));
        let text = match outcome {
            Ok(guard) => {
                ::std::mem::forget(guard);
                String::from("<returned a guard>")
            }
            Err(payload) => payload_text(payload),
        };
        ::std::assert_eq!(text, message, "{label}: panic message");
        ::std::assert_eq!(environment(), before, "{label}: environment after the panic");
    }
    ''',
}
