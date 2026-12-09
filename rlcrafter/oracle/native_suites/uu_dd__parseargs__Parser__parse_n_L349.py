"""Supplemental cases for uu_dd::parseargs::Parser::parse_n."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 11949
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::os::fd::AsRawFd;

const TOO_LARGE: &str = "Value too large for defined data type";

fn invalid(s: &str) -> Result<Num, ParseError> {
    Err(ParseError::InvalidNumber(s.to_string()))
}

fn too_large(s: &str) -> Result<Num, ParseError> {
    Err(ParseError::InvalidNumberWithErrMsg(s.to_string(), TOO_LARGE.to_string()))
}

fn parse_failure(s: &str) -> Result<Num, ParseError> {
    Err(ParseError::MultiplierStringParseFailure(s.to_string()))
}

fn overflow(s: &str) -> Result<Num, ParseError> {
    Err(ParseError::MultiplierStringOverflow(s.to_string()))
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

/// Asserts the result for `input` and the number of zero-multiplier warnings written to descriptor 2.
fn assert_n(input: &str, expected: Result<Num, ParseError>, warnings: usize) {
    let (result, written) = with_stderr(|| Parser::parse_n(input));
    ::std::assert_eq!(result, expected, "{input:?}: result");
    let line = ::std::format!("{}: warning: dd-warning-zero-multiplier\n", ::uucore::util_name());
    ::std::assert_eq!(String::from_utf8_lossy(&written), line.repeat(warnings),
        "{input:?}: bytes written to descriptor 2");
}
'''
CASES = {
    'values_without_a_capital_b_are_blocks': r'''
    assert_n("5", Ok(Num::Blocks(5)), 0);
    assert_n("1K", Ok(Num::Blocks(1024)), 0);
    assert_n("2M", Ok(Num::Blocks(2 << 20)), 0);
    assert_n("017", Ok(Num::Blocks(15)), 0);
    assert_n("1w", Ok(Num::Blocks(2)), 0);
    assert_n("1b", Ok(Num::Blocks(512)), 0);
    assert_n("3x4", Ok(Num::Blocks(12)), 0);
    assert_n("1E", Ok(Num::Blocks(1 << 60)), 0);
    assert_n("5KD", Ok(Num::Blocks(5000)), 0);
    assert_n("5kD", Ok(Num::Blocks(5000)), 0);
    assert_n("5k", Ok(Num::Blocks(5120)), 0);
    ''',
    'any_capital_b_makes_bytes': r'''
    assert_n("5B", Ok(Num::Bytes(5)), 0);
    assert_n("1KB", Ok(Num::Bytes(1000)), 0);
    assert_n("1kiB", Ok(Num::Bytes(1024)), 0);
    assert_n("1MiB", Ok(Num::Bytes(1 << 20)), 0);
    assert_n("3x4B", Ok(Num::Bytes(12)), 0);
    assert_n("2Bx3", Ok(Num::Bytes(6)), 0);
    assert_n("1EB", Ok(Num::Bytes(1_000_000_000_000_000_000)), 0);
    assert_n("010B", Ok(Num::Bytes(8)), 0);
    ''',
    'capital_b_after_a_suffix_letter_still_makes_bytes': r'''
    assert_n("5cB", Ok(Num::Bytes(5)), 0);
    assert_n("5wB", Ok(Num::Bytes(10)), 0);
    assert_n("5bB", Ok(Num::Bytes(2560)), 0);
    assert_n("5cBBB", Ok(Num::Bytes(5)), 0);
    assert_n("2x5cB", Ok(Num::Bytes(10)), 0);
    assert_n("5c", Ok(Num::Blocks(5)), 0);
    assert_n("5cK", Ok(Num::Blocks(5)), 0);
    ''',
    'zero_counts_and_zero_multiplier_warnings': r'''
    assert_n("00", Ok(Num::Blocks(0)), 0);
    assert_n("0B", Ok(Num::Bytes(0)), 0);
    assert_n("0c", Ok(Num::Blocks(0)), 0);
    assert_n("00x5", Ok(Num::Blocks(0)), 0);
    assert_n("5x0B", Ok(Num::Bytes(0)), 0);
    assert_n("5x0", Ok(Num::Blocks(0)), 0);
    assert_n("0x5", Ok(Num::Blocks(0)), 1);
    assert_n("0x5B", Ok(Num::Bytes(0)), 1);
    assert_n("0x0x5", Ok(Num::Blocks(0)), 2);
    assert_n("0x", invalid("0x"), 1);
    ''',
    'errors_are_returned_unchanged': r'''
    assert_n("", invalid(""), 0);
    assert_n("B", invalid("B"), 0);
    assert_n("KB", invalid("KB"), 0);
    assert_n("5Bc", parse_failure("5Bc"), 0);
    assert_n("bard", parse_failure("bard"), 0);
    assert_n("1cw", parse_failure("1cw"), 0);
    assert_n("2xBx3", invalid("2xBx3"), 0);
    assert_n("x", invalid("x"), 0);
    assert_n("08", invalid("08"), 0);
    assert_n("+5", invalid("+5"), 0);
    assert_n("3xwrong", parse_failure("wrong"), 0);
    ''',
    'too_large_and_overflowing_counts': r'''
    assert_n("18446744073709551616", too_large("18446744073709551616"), 0);
    assert_n("18446744073709551616B", too_large("18446744073709551616B"), 0);
    assert_n("16EiB", too_large("16EiB"), 0);
    assert_n("9223372036854775808w", overflow("9223372036854775808w"), 0);
    assert_n("36028797018963968bB", overflow("36028797018963968bB"), 0);
    assert_n("4294967296x4294967296", invalid("4294967296x4294967296"), 0);
    assert_n("4294967296x4294967296B", invalid("4294967296x4294967296B"), 0);
    ''',
    'largest_counts': r'''
    assert_n("18446744073709551615", Ok(Num::Blocks(u64::MAX)), 0);
    assert_n("18446744073709551615B", Ok(Num::Bytes(u64::MAX)), 0);
    assert_n("4294967296x4294967295B", Ok(Num::Bytes(18446744069414584320)), 0);
    assert_n("9223372036854775807w", Ok(Num::Blocks(18446744073709551614)), 0);
    assert_n("36028797018963967b", Ok(Num::Blocks(18446744073709551104)), 0);
    assert_n("15EiB", Ok(Num::Bytes(15 << 60)), 0);
    assert_n("18EB", Ok(Num::Bytes(18_000_000_000_000_000_000)), 0);
    ''',
    'octal_signs_and_hexadecimal_spellings': r'''
    assert_n("010", Ok(Num::Blocks(8)), 0);
    assert_n("010c", Ok(Num::Blocks(10)), 0);
    assert_n("+5c", Ok(Num::Blocks(5)), 0);
    assert_n("-5c", parse_failure("-5c"), 0);
    assert_n("0xA", invalid("0xA"), 1);
    assert_n("0x1B", Ok(Num::Bytes(0)), 1);
    ''',
    'error_text_of_each_variant': r'''
    let (texts, written) = with_stderr(|| [
        Parser::parse_n("19EB"),
        Parser::parse_n("KB"),
        Parser::parse_n("1bw"),
        Parser::parse_n("9223372036854775808wB"),
    ].map(|result| result.map_err(|error| error.to_string())));
    ::std::assert_eq!(texts, [
        Err(::std::format!("invalid number: '19EB': {TOO_LARGE}")),
        Err("dd-error-invalid-number".to_string()),
        Err("dd-error-multiplier-parse-failure".to_string()),
        Err("dd-error-multiplier-overflow".to_string()),
    ], "error texts");
    ::std::assert_eq!(String::from_utf8_lossy(&written), "", "bytes written to descriptor 2");
    ''',
}
