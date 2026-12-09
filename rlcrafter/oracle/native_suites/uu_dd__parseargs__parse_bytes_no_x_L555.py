"""Supplemental cases for uu_dd::parseargs::parse_bytes_no_x."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 18729
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::os::fd::AsRawFd;

const TOO_LARGE: &str = "Value too large for defined data type";

fn invalid(full: &str) -> Result<u64, ParseError> {
    Err(ParseError::InvalidNumber(full.to_string()))
}

fn too_large(full: &str) -> Result<u64, ParseError> {
    Err(ParseError::InvalidNumberWithErrMsg(full.to_string(), TOO_LARGE.to_string()))
}

fn parse_failure(text: &str) -> Result<u64, ParseError> {
    Err(ParseError::MultiplierStringParseFailure(text.to_string()))
}

fn overflow(full: &str) -> Result<u64, ParseError> {
    Err(ParseError::MultiplierStringOverflow(full.to_string()))
}

fn check(full: &str, s: &str, expected: Result<u64, ParseError>) {
    ::std::assert_eq!(parse_bytes_no_x(full, s), expected, "parse_bytes_no_x({full:?}, {s:?})");
}

/// `check` with `s` as its own full operand.
fn same(s: &str, expected: Result<u64, ParseError>) {
    check(s, s, expected);
}

/// Descriptor 2 on another file until dropped.
struct StderrGuard(i32);

impl StderrGuard {
    fn set(file: &::std::fs::File) -> Self {
        let saved = unsafe { ::libc::dup(2) };
        ::std::assert!(saved >= 0, "dup(2)");
        let status = unsafe { ::libc::dup2(file.as_raw_fd(), 2) };
        ::std::assert!(status == 2, "dup2 onto descriptor 2");
        Self(saved)
    }
}

impl Drop for StderrGuard {
    fn drop(&mut self) {
        unsafe {
            ::libc::dup2(self.0, 2);
            ::libc::close(self.0);
        }
    }
}

/// The value of `call` and the bytes written to descriptor 2 while it ran.
fn with_stderr<T>(call: impl FnOnce() -> T) -> (T, Vec<u8>) {
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("descriptor-2");
    let file = ::std::fs::File::create(&path).unwrap();
    let value = {
        let _guard = StderrGuard::set(&file);
        call()
    };
    (value, ::std::fs::read(&path).unwrap())
}
'''
CASES = {
    'plain_values_follow_decimal_octal_and_hexadecimal_notation': r'''
    same("5", Ok(5));
    same("0777", Ok(511));
    same("010", Ok(8));
    same("0017", Ok(15));
    same("00", Ok(0));
    same("000", Ok(0));
    same("0x1F", Ok(31));
    same("0xff", Ok(255));
    same("0x1E", Ok(30));
    same("0xFFFFFFFFFFFFFFFF", Ok(u64::MAX));
    same("01777777777777777777777", Ok(u64::MAX));
    same("18446744073709551615", Ok(u64::MAX));
    ''',
    'units_scale_by_powers_of_1024_or_1000': r'''
    same("1K", Ok(1024));
    same("1kiB", Ok(1024));
    same("1KD", Ok(1000));
    same("1kD", Ok(1000));
    same("7m", Ok(7 << 20));
    same("1MD", Ok(1_000_000));
    same("3g", Ok(3 << 30));
    same("1t", Ok(1 << 40));
    same("1p", Ok(1 << 50));
    same("15E", Ok(15 << 60));
    same("18EB", Ok(18_000_000_000_000_000_000));
    same("5B", Ok(5));
    same("0B", Ok(0));
    same("010K", Ok(8192));
    same("0x10K", Ok(16384));
    ''',
    'values_beyond_u64_report_too_large_with_the_full_operand': r'''
    check("FULL", "16E", too_large("FULL"));
    same("19EB", too_large("19EB"));
    same("1Z", too_large("1Z"));
    same("1Q", too_large("1Q"));
    same("1000000000000Q", too_large("1000000000000Q"));
    same("0x10000000000000000", too_large("0x10000000000000000"));
    same("02000000000000000000000", too_large("02000000000000000000000"));
    let digits = "9".repeat(45);
    same(&digits, too_large(&digits));
    same("18446744073709551616B", too_large("18446744073709551616B"));
    ''',
    'malformed_values_report_invalid_number_with_the_full_operand': r'''
    same("", invalid(""));
    check("3xK", "K", invalid("3xK"));
    same("kB", invalid("kB"));
    same("B", invalid("B"));
    same("+5", invalid("+5"));
    same("-5", invalid("-5"));
    same(" 5", invalid(" 5"));
    same("5 ", invalid("5 "));
    same("5X", invalid("5X"));
    same("5C", invalid("5C"));
    same("5W", invalid("5W"));
    same("1.5K", invalid("1.5K"));
    same("5KIB", invalid("5KIB"));
    same("5Ki", invalid("5Ki"));
    same("0x", invalid("0x"));
    same("08", invalid("08"));
    same("09K", invalid("09K"));
    same("0X10", invalid("0X10"));
    same("%", invalid("%"));
    same("\u{ff15}", invalid("\u{ff15}"));
    ''',
    'first_c_ends_the_number': r'''
    same("5cc", Ok(5));
    same("5c7", Ok(5));
    same("12c34c", Ok(12));
    same("5cK", Ok(5));
    same("+5c", Ok(5));
    same("0005c", Ok(5));
    same("010c", Ok(10));
    same("18446744073709551615c", Ok(u64::MAX));
    check("FULL", "c5", parse_failure("c5"));
    check("FULL", "0x10c", parse_failure("0x10c"));
    check("FULL", "18446744073709551616c", parse_failure("18446744073709551616c"));
    check("FULL", "5Kc", parse_failure("5Kc"));
    ''',
    'last_w_ends_the_number_and_doubles_it': r'''
    same("4w", Ok(8));
    same("0w", Ok(0));
    same("4wzz", Ok(8));
    same("+3w", Ok(6));
    same("9223372036854775807w", Ok(u64::MAX - 1));
    check("FULL", "9223372036854775808w", overflow("FULL"));
    check("FULL", "4w4w", parse_failure("4w4w"));
    check("FULL", "3ww", parse_failure("3ww"));
    check("FULL", "w", parse_failure("w"));
    check("FULL", "18446744073709551616w", parse_failure("18446744073709551616w"));
    ''',
    'last_b_ends_the_number_and_multiplies_it_by_512': r'''
    same("1b", Ok(512));
    same("0b", Ok(0));
    same("0b101", Ok(0));
    same("2b3", Ok(1024));
    same("36028797018963967b", Ok(18446744073709551104));
    check("FULL", "36028797018963968b", overflow("FULL"));
    check("FULL", "2bb", parse_failure("2bb"));
    check("FULL", "b", parse_failure("b"));
    check("FULL", "0xab", parse_failure("0xab"));
    ''',
    'two_different_suffix_letters_report_the_full_operand': r'''
    check("FULL", "1cw", parse_failure("FULL"));
    for s in ["1wc", "1bc", "1cb", "1wb", "1bw", "cwb", "1c2w3b", "wc", "5cB5w"] {
        check("FULL", s, parse_failure("FULL"));
    }
    same("5wb", parse_failure("5wb"));
    ''',
    'capital_b_is_a_unit_and_never_a_suffix_letter': r'''
    same("5KB", Ok(5000));
    same("5cB", Ok(5));
    same("5wB", Ok(10));
    same("5bB", Ok(2560));
    same("5BB", invalid("5BB"));
    same("5Bc", parse_failure("5Bc"));
    ''',
    'full_operand_only_appears_in_errors': r'''
    check("ignored", "7", Ok(7));
    check("", "7", Ok(7));
    check("garbage", "3w", Ok(6));
    check("x", "2b", Ok(1024));
    check("anything", "4c", Ok(4));
    check("other", "", invalid("other"));
    check("other", "9223372036854775808w", overflow("other"));
    check("other", "1Z", too_large("other"));
    ''',
    'zero_values_write_nothing_to_descriptor_2': r'''
    let (results, written) = with_stderr(|| [
        parse_bytes_no_x("0x5", "0"),
        parse_bytes_no_x("0x0", "0"),
        parse_bytes_no_x("00x5", "00"),
        parse_bytes_no_x("0cx5", "0c"),
        parse_bytes_no_x("0x", "0x"),
    ]);
    ::std::assert_eq!(results, [Ok(0), Ok(0), Ok(0), Ok(0), invalid("0x")], "results");
    ::std::assert_eq!(String::from_utf8_lossy(&written), "", "bytes written to descriptor 2");
    ''',
    'error_text_of_each_variant': r'''
    let texts = [
        parse_bytes_no_x("2x16E", "16E"),
        parse_bytes_no_x("2xK", "K"),
        parse_bytes_no_x("2x1cw", "1cw"),
        parse_bytes_no_x("2x9223372036854775808w", "9223372036854775808w"),
    ].map(|result| result.map_err(|error| error.to_string()));
    ::std::assert_eq!(texts, [
        Err(::std::format!("invalid number: '2x16E': {TOO_LARGE}")),
        Err("dd-error-invalid-number".to_string()),
        Err("dd-error-multiplier-parse-failure".to_string()),
        Err("dd-error-multiplier-overflow".to_string()),
    ], "error texts");
    ''',
}
