"""Supplemental cases for uu_dd::parseargs::parse_bytes_only."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 18409
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

fn failure(s: &str) -> Result<u64, ParseError> {
    Err(ParseError::MultiplierStringParseFailure(s.to_string()))
}

fn check(s: &str, i: usize, expected: Result<u64, ParseError>) {
    ::std::assert_eq!(parse_bytes_only(s, i), expected, "parse_bytes_only({s:?}, {i})");
}

/// The text of a panic payload.
fn panic_text(payload: Box<dyn ::std::any::Any + Send>) -> String {
    match payload.downcast::<String>() {
        Ok(text) => *text,
        Err(payload) => match payload.downcast::<&'static str>() {
            Ok(text) => (*text).to_string(),
            Err(_) => String::from("<panic payload that is not text>"),
        },
    }
}

fn check_panic(s: &str, i: usize, expected: &str) {
    let outcome = ::std::panic::catch_unwind(move || parse_bytes_only(s, i));
    match outcome {
        Ok(value) => ::std::panic!("parse_bytes_only({s:?}, {i}) returned {value:?}"),
        Err(payload) => ::std::assert_eq!(panic_text(payload), expected, "parse_bytes_only({s:?}, {i}): panic message"),
    }
}
'''
CASES = {
    'digits_before_the_index_are_parsed_and_the_rest_is_ignored': r'''
    check("12345", 2, Ok(12));
    check("42wjunk", 2, Ok(42));
    check("7c", 1, Ok(7));
    check("9b9b9", 1, Ok(9));
    check("1x2", 1, Ok(1));
    check("12c34c", 2, Ok(12));
    check("5 trailing words", 1, Ok(5));
    check("31\u{e9}", 2, Ok(31));
    ''',
    'index_at_the_end_parses_the_whole_string': r'''
    check("987654321", 9, Ok(987654321));
    check("0", 1, Ok(0));
    check("18446744073709551615", 20, Ok(u64::MAX));
    check("0123", 4, Ok(123));
    check("010", 3, Ok(10));
    ''',
    'zero_padding_is_decimal_and_never_overflows': r'''
    let padded = ::std::format!("{}18446744073709551615w", "0".repeat(64));
    check(&padded, 84, Ok(u64::MAX));
    let zeros = ::std::format!("{}c", "0".repeat(100));
    check(&zeros, 100, Ok(0));
    let small = ::std::format!("{}42", "0".repeat(60));
    check(&small, small.len(), Ok(42));
    ''',
    'one_leading_plus_sign_is_accepted': r'''
    check("+5c", 2, Ok(5));
    check("+0w", 2, Ok(0));
    check("+18446744073709551615b", 21, Ok(u64::MAX));
    check("++5c", 3, failure("++5c"));
    check("+c", 1, failure("+c"));
    check("+", 1, failure("+"));
    ''',
    'minus_signs_and_whitespace_report_the_whole_string': r'''
    check("-5c", 2, failure("-5c"));
    check("-0w", 2, failure("-0w"));
    check(" 5c", 2, failure(" 5c"));
    check("5 c", 2, failure("5 c"));
    check("\t5b", 2, failure("\t5b"));
    check("5\n", 2, failure("5\n"));
    check("+-5", 3, failure("+-5"));
    ''',
    'empty_prefix_reports_the_whole_string': r'''
    check("", 0, failure(""));
    check("w", 0, failure("w"));
    check("123", 0, failure("123"));
    check("b512", 0, failure("b512"));
    ''',
    'non_decimal_prefixes_report_the_whole_string': r'''
    check("0x10c", 4, failure("0x10c"));
    check("1e3c", 3, failure("1e3c"));
    check("1_000w", 5, failure("1_000w"));
    check("12a4c", 4, failure("12a4c"));
    check("1.5b", 3, failure("1.5b"));
    check("\u{ff15}c", 3, failure("\u{ff15}c"));
    check("5Kc", 2, failure("5Kc"));
    ''',
    'values_around_u64_max': r'''
    check("18446744073709551614c", 20, Ok(u64::MAX - 1));
    check("18446744073709551615w", 20, Ok(u64::MAX));
    check("18446744073709551616w", 20, failure("18446744073709551616w"));
    check("18446744073709551620b", 20, failure("18446744073709551620b"));
    let nines = ::std::format!("{}c", "9".repeat(26));
    check(&nines, 26, failure(&nines));
    check("9223372036854775808c", 19, Ok(9223372036854775808));
    check("4294967296b", 10, Ok(4294967296));
    ''',
    'index_past_the_end_panics_with_the_slice_message': r'''
    check("abc", 3, failure("abc"));
    check_panic("abc", 4, "end byte index 4 is out of bounds for string of length 3");
    check_panic("", 1, "end byte index 1 is out of bounds for string of length 0");
    check_panic("12", usize::MAX, "end byte index 18446744073709551615 is out of bounds for string of length 2");
    ''',
    'index_inside_a_multibyte_character_panics': r'''
    check("\u{e9}5", 2, failure("\u{e9}5"));
    check_panic("\u{e9}5c", 1, "end byte index 1 is not a char boundary; it is inside '\u{e9}' (bytes 0..2 of string)");
    check_panic("5\u{e9}", 2, "end byte index 2 is not a char boundary; it is inside '\u{e9}' (bytes 1..3 of string)");
    ''',
}
