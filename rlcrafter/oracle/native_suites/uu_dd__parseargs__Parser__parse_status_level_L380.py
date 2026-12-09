"""Supplemental cases for uu_dd::parseargs::Parser::parse_status_level."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 13058
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const NOT_RECOGNIZED: &str = "dd-error-status-not-recognized";

/// The level names the original accepts, with the level each one selects.
const LEVELS: [(&str, StatusLevel); 3] = [
    ("none", StatusLevel::None),
    ("noxfer", StatusLevel::Noxfer),
    ("progress", StatusLevel::Progress),
];

/// Characters for one-character edits: ASCII letters, digits, punctuation, blanks, a NUL
/// byte, and two-, three- and four-byte UTF-8 characters.
const EDIT_CHARACTERS: &str =
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-=,.; \t\n\r\0\u{e9}\u{3bf}\u{ff4e}\u{1f600}";

/// `text`, or its length with its first and last 32 characters when it is longer than 160 bytes.
fn brief(text: String) -> String {
    if text.len() <= 160 {
        return text;
    }
    let head: String = text.chars().take(32).collect();
    let mut tail: Vec<char> = text.chars().rev().take(32).collect();
    tail.reverse();
    let tail: String = tail.into_iter().collect();
    ::std::format!("<{} bytes: {head}...{tail}>", text.len())
}

/// The original's result for `value`: the level of an accepted name, else the rejection of the whole value.
fn expected(value: &str) -> Result<StatusLevel, ParseError> {
    match LEVELS.iter().find(|(name, _)| *name == value) {
        Some(&(_, level)) => Ok(level),
        None => Err(ParseError::StatusLevelNotRecognized(value.to_string())),
    }
}

fn compare(value: &str, result: Result<StatusLevel, ParseError>, wanted: Result<StatusLevel, ParseError>, label: &str) {
    ::std::assert!(result == wanted, "{label}: parse_status_level({}) returned {}; expected {}",
        brief(::std::format!("{value:?}")), brief(::std::format!("{result:?}")), brief(::std::format!("{wanted:?}")));
}

/// Calls parse_status_level(value) and compares its result with the original's.
fn check(value: &str, label: &str) {
    let result = Parser::parse_status_level(value);
    compare(value, result, expected(value), label);
}

/// Calls parse_status_level(value) and requires the rejection that carries the whole value.
fn rejected(value: &str, label: &str) {
    let result = Parser::parse_status_level(value);
    compare(value, result, Err(ParseError::StatusLevelNotRecognized(value.to_string())), label);
}

/// Every string one deletion, substitution, insertion or adjacent transposition away from `word`.
fn one_edit_away(word: &str) -> ::std::collections::BTreeSet<String> {
    let letters: Vec<char> = word.chars().collect();
    let mut found = ::std::collections::BTreeSet::new();
    for index in 0..letters.len() {
        let mut deleted = letters.clone();
        deleted.remove(index);
        found.insert(deleted.into_iter().collect::<String>());
        for character in EDIT_CHARACTERS.chars() {
            let mut replaced = letters.clone();
            replaced[index] = character;
            found.insert(replaced.into_iter().collect());
        }
    }
    for index in 1..letters.len() {
        let mut swapped = letters.clone();
        swapped.swap(index - 1, index);
        found.insert(swapped.into_iter().collect());
    }
    for index in 0..=letters.len() {
        for character in EDIT_CHARACTERS.chars() {
            let mut inserted = letters.clone();
            inserted.insert(index, character);
            found.insert(inserted.into_iter().collect());
        }
    }
    found.remove(word);
    found
}

/// Sets LANG until dropped, then restores its previous value or absence.
struct LangGuard(Option<::std::ffi::OsString>);

impl LangGuard {
    fn set(value: &str) -> Self {
        let previous = ::std::env::var_os("LANG");
        unsafe { ::std::env::set_var("LANG", value) };
        Self(previous)
    }
}

impl Drop for LangGuard {
    fn drop(&mut self) {
        match self.0.take() {
            Some(value) => unsafe { ::std::env::set_var("LANG", value) },
            None => unsafe { ::std::env::remove_var("LANG") },
        }
    }
}
'''
CASES = {
    'only_the_lowercase_spelling_of_a_level_name_is_accepted': r'''
    let mut variants = 0;
    for (name, level) in LEVELS {
        let letters = name.as_bytes();
        for mask in 0u32..(1 << letters.len()) {
            let variant: String = letters.iter().enumerate()
                .map(|(index, &letter)| char::from(letter ^ ((((mask >> index) & 1) as u8) << 5)))
                .collect();
            let result = Parser::parse_status_level(&variant);
            let wanted = if mask == 0 { Ok(level) } else { Err(ParseError::StatusLevelNotRecognized(variant.clone())) };
            compare(&variant, result, wanted, "letter-case variant");
            variants += 1;
        }
    }
    ::std::assert_eq!(variants, 16 + 64 + 256, "letter-case variants checked");
    ''',
    'surrounding_blanks_and_control_characters_are_not_trimmed': r'''
    for (name, _) in LEVELS {
        for value in [
            ::std::format!(" {name}"), ::std::format!("{name} "), ::std::format!(" {name} "),
            ::std::format!("  {name}"), ::std::format!("\t{name}"), ::std::format!("{name}\t"),
            ::std::format!("\n{name}"), ::std::format!("{name}\n"), ::std::format!("{name}\r\n"),
            ::std::format!("\0{name}"), ::std::format!("{name}\0"), ::std::format!("{name}\u{a0}"),
            ::std::format!("\u{feff}{name}"), ::std::format!("{name}\u{200b}"), ::std::format!("\u{3000}{name}"),
        ] {
            rejected(&value, "blank or control character around a level name");
        }
    }
    for value in [" ", "  ", "\t", "\n", "\r\n", "\0", "\u{a0}", "\u{3000}"] {
        rejected(value, "blank value");
    }
    ''',
    'prefixes_suffixes_and_extensions_of_level_names_are_rejected': r'''
    for (name, _) in LEVELS {
        for length in 1..name.len() {
            rejected(&name[..length], "proper prefix of a level name");
            rejected(&name[length..], "proper suffix of a level name");
        }
        for extra in EDIT_CHARACTERS.chars() {
            rejected(&::std::format!("{name}{extra}"), "level name with one character appended");
            rejected(&::std::format!("{extra}{name}"), "level name with one character prepended");
        }
    }
    for (first, _) in LEVELS {
        for (second, _) in LEVELS {
            rejected(&::std::format!("{first}{second}"), "two level names joined");
        }
    }
    ''',
    'one_character_edits_of_level_names_are_rejected': r'''
    for (name, _) in LEVELS {
        for variant in one_edit_away(name) {
            check(&variant, &::std::format!("one edit away from {name:?}"));
        }
    }
    ''',
    'comma_lists_and_operand_forms_are_rejected_whole': r'''
    for value in [
        "none,progress", "progress,none", "noxfer,noxfer", "none,none", "none,", ",none", ",", ",,",
        "none,,progress", "progress,noxfer,none", "status=none", "status=progress", "none=", "=none",
        "noxfer=1", "=", "none;progress", "none progress", "none|noxfer", "none/progress", "none:noxfer",
    ] {
        rejected(value, "list or operand form");
    }
    ''',
    'words_that_are_not_status_levels_are_rejected': r'''
    for value in [
        "default", "full", "all", "quiet", "silent", "verbose", "xfer", "transfer", "noprogress",
        "no-xfer", "no_xfer", "nox", "nonexfer", "1", "0", "-1", "2", "-", "--", "--status=none",
        "true", "false", "null", "nil", "off", "on", "noerror", "sync", "fullblock", "nocache",
        "noatime", "notrunc", "count_bytes", "status", "level",
    ] {
        rejected(value, "word that is not a status level");
    }
    ''',
    'non_ascii_spellings_are_rejected_with_their_exact_text': r'''
    for value in [
        "n\u{f6}n", "\u{e9}\u{e9}", "noxf\u{e9}", "progre\u{df}", "progr\u{e8}s",
        "n\u{43e}ne", "n\u{3bf}n\u{3b5}", "\u{ff4e}\u{ff4f}\u{ff4e}\u{ff45}", "n\u{f6}ne",
        "noxfer\u{301}", "no\u{200d}xfer", "pr\u{f8}gress", "\u{1f600}", "progress\u{1f600}",
        "\u{1f600}none", "\u{10ffff}",
    ] {
        rejected(value, "non-ASCII spelling");
    }
    ''',
    'long_values_are_rejected_with_their_exact_text': r'''
    let repeated = "none".repeat(25_000);
    let long_suffix = ::std::format!("progress{}", "s".repeat(1 << 20));
    let long_prefix = ::std::format!("{}noxfer", " ".repeat(65_536));
    let letters = "x".repeat(4096);
    for value in [&repeated, &long_suffix, &long_prefix, &letters] {
        rejected(value, "long value");
    }
    ''',
    'rejections_report_their_message_code_and_usage': r'''
    let first = Parser::parse_status_level("fast");
    let error = first.expect_err("parse_status_level(\"fast\") returned Ok");
    ::std::assert_eq!(error, ParseError::StatusLevelNotRecognized(String::from("fast")), "error value");
    ::std::assert_eq!(error.to_string(), NOT_RECOGNIZED, "error text without a loaded catalog");
    ::std::assert_eq!(error.code(), 1, "error code");
    ::std::assert!(error.usage(), "error usage flag");
    for value in ["", "NONE", "progress\n", "none,noxfer"] {
        let error = Parser::parse_status_level(value).expect_err("parse_status_level returned Ok");
        ::std::assert_eq!(error, ParseError::StatusLevelNotRecognized(value.to_string()), "{value:?}: error value");
        ::std::assert_eq!(error.to_string(), NOT_RECOGNIZED, "{value:?}: error text without a loaded catalog");
        ::std::assert_eq!(error.code(), 1, "{value:?}: error code");
        ::std::assert!(error.usage(), "{value:?}: error usage flag");
    }
    ''',
    'localized_rejection_names_the_whole_value': r'''
    let _lang = LangGuard::set("C.UTF-8");
    let localized = ::uucore::locale::setup_localization("dd").is_ok();
    let values = ["fast", "NONE", "no xfer", "", "none,progress"];
    let results = values.map(Parser::parse_status_level);
    ::std::assert!(localized, "setup_localization(\"dd\") failed");
    for (value, result) in values.into_iter().zip(results) {
        let error = result.expect_err("parse_status_level returned Ok");
        ::std::assert_eq!(error, ParseError::StatusLevelNotRecognized(value.to_string()), "{value:?}: error value");
        ::std::assert_eq!(error.to_string(), ::std::format!("invalid status level: '{value}'"), "{value:?}: localized error text");
    }
    ''',
}
