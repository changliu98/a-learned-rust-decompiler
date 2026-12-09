"""Supplemental cases for uu_split::handle_extract_obs_lines."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 5411
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// The kept argument and `obs_lines` after one call that starts with `obs_lines` set to `before`.
fn extract(slice: &str, before: Option<&str>) -> (Option<OsString>, Option<String>) {
    let mut obs_lines = before.map(String::from);
    let kept = handle_extract_obs_lines(slice, &mut obs_lines);
    (kept, obs_lines)
}

/// Each row is (slice, obs_lines before, kept argument, obs_lines after).
fn expect_rows(rows: &[(&str, Option<&str>, Option<&str>, Option<&str>)]) {
    let results: Vec<(Option<OsString>, Option<String>)> =
        rows.iter().map(|(slice, before, _, _)| extract(slice, *before)).collect();
    for ((slice, before, kept, after), result) in rows.iter().zip(&results) {
        let expected = (kept.map(OsString::from), after.map(String::from));
        ::std::assert_eq!(*result, expected, "slice {slice:?} with obs_lines {before:?}: (kept argument, obs_lines)");
    }
}
'''
CASES = {
    'counts_keep_leading_zeros_and_any_length': r'''
    let long = "9".repeat(1000);
    let long_slice = ::std::format!("-{long}");
    expect_rows(&[
        ("-0", None, None, Some("0")),
        ("-007", None, None, Some("007")),
        ("-0000", Some("5"), None, Some("0000")),
        ("-18446744073709551616", None, None, Some("18446744073709551616")),
        ("-0123456789", None, None, Some("0123456789")),
        (&long_slice, None, None, Some(&long)),
    ]);
    ''',
    'short_options_before_the_count_are_kept_in_order': r'''
    expect_rows(&[
        ("-de100", None, Some("-de"), Some("100")),
        ("-xd100", None, Some("-xd"), Some("100")),
        ("-e5", None, Some("-e"), Some("5")),
        ("-dex1", None, Some("-dex"), Some("1")),
        ("--5", None, Some("--"), Some("5")),
        ("-\u{e9}5", None, Some("-\u{e9}"), Some("5")),
    ]);
    ''',
    'short_options_after_or_around_the_count_are_kept_in_order': r'''
    expect_rows(&[
        ("-2de", None, Some("-de"), Some("2")),
        ("-100de", None, Some("-de"), Some("100")),
        ("-22x", None, Some("-x"), Some("22")),
        ("-1ed", None, Some("-ed"), Some("1")),
        ("-7-", None, Some("--"), Some("7")),
        ("-0e", None, Some("-e"), Some("0")),
        ("-x300e", None, Some("-xe"), Some("300")),
        ("-ab12cd", None, Some("-abcd"), Some("12")),
    ]);
    ''',
    'digits_after_the_first_run_stay_in_the_argument': r'''
    expect_rows(&[
        ("-1a2b3", None, Some("-a2b3"), Some("1")),
        ("-12-34", None, Some("--34"), Some("12")),
        ("-x1y2", None, Some("-xy2"), Some("1")),
        ("-9 9", None, Some("- 9"), Some("9")),
        ("-1.5", None, Some("-.5"), Some("1")),
        ("-3\u{0}4", None, Some("-\u{0}4"), Some("3")),
        ("-5e5e5", None, Some("-e5e5"), Some("5")),
    ]);
    ''',
    'a_single_remaining_character_is_not_returned': r'''
    expect_rows(&[
        ("x5", None, None, Some("5")),
        ("5x", None, None, Some("5")),
        ("55", None, None, Some("55")),
        ("7", Some("3"), None, Some("7")),
        ("\u{e9}3", None, None, Some("3")),
        ("3\u{e9}", None, None, Some("3")),
        ("ab5", None, Some("ab"), Some("5")),
        ("5ab", None, Some("ab"), Some("5")),
    ]);
    ''',
    'arguments_without_ascii_digits_keep_the_previous_count': r'''
    expect_rows(&[
        ("-d", Some("12"), Some("-d"), Some("12")),
        ("", Some("12"), Some(""), Some("12")),
        ("--verbose", Some("12"), Some("--verbose"), Some("12")),
        ("-x", Some("12"), Some("-x"), Some("12")),
        ("-\u{663}", Some("12"), Some("-\u{663}"), Some("12")),
        ("-\u{ff15}", Some("12"), Some("-\u{ff15}"), Some("12")),
        ("-\u{b2}", Some("12"), Some("-\u{b2}"), Some("12")),
        ("-\u{2167}", Some(""), Some("-\u{2167}"), Some("")),
        ("abc", None, Some("abc"), None),
    ]);
    ''',
    'a_new_count_replaces_the_previous_one': r'''
    expect_rows(&[
        ("-34", Some("12"), None, Some("34")),
        ("-x5", Some("12"), Some("-x"), Some("5")),
        ("-0", Some("999"), None, Some("0")),
        ("-5", Some(""), None, Some("5")),
        ("-12", Some("12"), None, Some("12")),
    ]);
    ''',
    'non_ascii_characters_are_kept_whole': r'''
    expect_rows(&[
        ("-\u{e9}5\u{fc}", None, Some("-\u{e9}\u{fc}"), Some("5")),
        ("-5\u{65e5}\u{672c}", None, Some("-\u{65e5}\u{672c}"), Some("5")),
        ("-\u{df}12", None, Some("-\u{df}"), Some("12")),
        ("-1\u{663}2", None, Some("-\u{663}2"), Some("1")),
        ("-\u{ff15}5", None, Some("-\u{ff15}"), Some("5")),
        ("-\u{10ffff}9", None, Some("-\u{10ffff}"), Some("9")),
    ]);
    ''',
    'every_ascii_character_alone_after_a_dash_and_before_a_digit': r'''
    let mut wrong = Vec::new();
    for byte in 0u8..128 {
        let c = char::from(byte);
        let got = (
            extract(&c.to_string(), Some("prior")),
            extract(&::std::format!("-{c}"), Some("prior")),
            extract(&::std::format!("-{c}7"), None),
        );
        let expected = if byte.is_ascii_digit() {
            ((None, Some(c.to_string())), (None, Some(c.to_string())), (None, Some(::std::format!("{c}7"))))
        } else {
            (
                (Some(OsString::from(c.to_string())), Some("prior".to_string())),
                (Some(OsString::from(::std::format!("-{c}"))), Some("prior".to_string())),
                (Some(OsString::from(::std::format!("-{c}"))), Some("7".to_string())),
            )
        };
        if got != expected {
            wrong.push(::std::format!("{c:?}: {got:?}"));
        }
    }
    ::std::assert!(wrong.is_empty(), "{} of 128 characters differ for c, -c and -c7: {}", wrong.len(),
        wrong.iter().take(12).cloned().collect::<Vec<String>>().join("; "));
    ''',
}
