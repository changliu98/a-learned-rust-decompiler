"""Supplemental cases for uu_dd::parseargs::Parser::parse_bytes."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 12267
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::os::fd::AsRawFd;

const TOO_LARGE: &str = "Value too large for defined data type";

fn invalid(val: &str) -> Result<usize, ParseError> {
    Err(ParseError::InvalidNumber(val.to_string()))
}

fn too_large(val: &str) -> Result<usize, ParseError> {
    Err(ParseError::InvalidNumberWithErrMsg(val.to_string(), TOO_LARGE.to_string()))
}

fn parse_failure(text: &str) -> Result<usize, ParseError> {
    Err(ParseError::MultiplierStringParseFailure(text.to_string()))
}

fn overflow(val: &str) -> Result<usize, ParseError> {
    Err(ParseError::MultiplierStringOverflow(val.to_string()))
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

/// Asserts the result for `arg`=`val` and the number of zero-multiplier warnings written to descriptor 2.
fn check(arg: &str, val: &str, expected: Result<usize, ParseError>, warnings: usize) {
    let (result, written) = with_stderr(|| Parser::parse_bytes(arg, val));
    ::std::assert_eq!(result, expected, "parse_bytes({arg:?}, {val:?}): result");
    let line = ::std::format!("{}: warning: dd-warning-zero-multiplier\n", ::uucore::util_name());
    ::std::assert_eq!(String::from_utf8_lossy(&written), line.repeat(warnings),
        "parse_bytes({arg:?}, {val:?}): bytes written to descriptor 2");
}
'''
CASES = {
    'positive_sizes_are_returned_as_usize': r'''
    check("bs", "1", Ok(1), 0);
    check("cbs", "1c", Ok(1), 0);
    check("ibs", "1b", Ok(512), 0);
    check("obs", "1B", Ok(1), 0);
    check("bs", "4K", Ok(4096), 0);
    check("bs", "1kB", Ok(1000), 0);
    check("bs", "3x4", Ok(12), 0);
    check("bs", "017", Ok(15), 0);
    check("bs", "1M", Ok(1 << 20), 0);
    check("bs", "2bx2w", Ok(4096), 0);
    ''',
    'zero_sizes_report_invalid_number_with_the_value': r'''
    check("bs", "00", invalid("00"), 0);
    check("ibs", "0c", invalid("0c"), 0);
    check("obs", "0w", invalid("0w"), 0);
    check("cbs", "0b", invalid("0b"), 0);
    check("bs", "0B", invalid("0B"), 0);
    check("bs", "0K", invalid("0K"), 0);
    check("bs", "5x0", invalid("5x0"), 0);
    check("bs", "0kB", invalid("0kB"), 0);
    check("bs", "00x5", invalid("00x5"), 0);
    ''',
    'zero_multiplier_warnings_precede_the_rejection': r'''
    check("bs", "0x5", invalid("0x5"), 1);
    check("bs", "0x0x5", invalid("0x0x5"), 2);
    check("ibs", "0x0", invalid("0x0"), 1);
    check("obs", "0x", invalid("0x"), 1);
    check("cbs", "0xbad", parse_failure("bad"), 1);
    check("bs", "0x1F", invalid("0x1F"), 1);
    check("bs", "2x3", Ok(6), 0);
    ''',
    'sizes_from_i64_max_up_are_too_large': r'''
    check("bs", "8E", too_large("8E"), 0);
    check("bs", "18446744073709551615", too_large("18446744073709551615"), 0);
    check("bs", "4611686018427387904x2", too_large("4611686018427387904x2"), 0);
    check("ibs", "9223372036854775807c", too_large("9223372036854775807c"), 0);
    check("obs", "4503599627370496x2048", too_large("4503599627370496x2048"), 0);
    check("bs", "18446744073709551615B", too_large("18446744073709551615B"), 0);
    check("cbs", "18014398509481984b", too_large("18014398509481984b"), 0);
    check("bs", "10EB", too_large("10EB"), 0);
    ''',
    'sizes_just_below_i64_max_are_accepted': r'''
    check("bs", "9223372036854775806c", Ok(9223372036854775806), 0);
    check("bs", "7E", Ok(7 << 60), 0);
    check("bs", "4611686018427387903x2", Ok(9223372036854775806), 0);
    check("bs", "4611686018427387903w", Ok(9223372036854775806), 0);
    check("bs", "18014398509481983b", Ok(9223372036854775296), 0);
    check("bs", "9EB", Ok(9_000_000_000_000_000_000), 0);
    check("bs", "1T", Ok(1 << 40), 0);
    check("bs", "1P", Ok(1 << 50), 0);
    ''',
    'callee_errors_are_returned_unchanged': r'''
    check("bs", "", invalid(""), 0);
    check("bs", "x", invalid("x"), 0);
    check("bs", "bard", parse_failure("bard"), 0);
    check("bs", "18446744073709551616", too_large("18446744073709551616"), 0);
    check("bs", "9223372036854775808w", overflow("9223372036854775808w"), 0);
    check("bs", "4294967296x4294967296", invalid("4294967296x4294967296"), 0);
    check("bs", "1cw", parse_failure("1cw"), 0);
    check("bs", "-1", invalid("-1"), 0);
    check("bs", "3xwrong", parse_failure("wrong"), 0);
    check("bs", "08", invalid("08"), 0);
    check("bs", "1.5K", invalid("1.5K"), 0);
    ''',
    'operand_name_does_not_change_the_result': r'''
    check("", "5", Ok(5), 0);
    for arg in ["bs", "ibs", "obs", "cbs", "count", "x", "anything else"] {
        check(arg, "5", Ok(5), 0);
        check(arg, "000", invalid("000"), 0);
        check(arg, "8E", too_large("8E"), 0);
        check(arg, "c", parse_failure("c"), 0);
    }
    ''',
    'octal_signs_and_suffix_letters': r'''
    check("bs", "010", Ok(8), 0);
    check("bs", "010c", Ok(10), 0);
    check("bs", "+8c", Ok(8), 0);
    check("bs", "+8", invalid("+8"), 0);
    check("bs", "8cjunk", Ok(8), 0);
    check("bs", "2wzz", Ok(4), 0);
    check("bs", "2b3", Ok(1024), 0);
    check("bs", "0777", Ok(511), 0);
    ''',
    'error_text_of_each_variant': r'''
    let (texts, written) = with_stderr(|| [
        Parser::parse_bytes("bs", "8E"),
        Parser::parse_bytes("bs", "0c"),
        Parser::parse_bytes("ibs", "1bw"),
        Parser::parse_bytes("obs", "9223372036854775808w"),
    ].map(|result| result.map_err(|error| error.to_string())));
    ::std::assert_eq!(texts, [
        Err(::std::format!("invalid number: '8E': {TOO_LARGE}")),
        Err("dd-error-invalid-number".to_string()),
        Err("dd-error-multiplier-parse-failure".to_string()),
        Err("dd-error-multiplier-overflow".to_string()),
    ], "error texts");
    ::std::assert_eq!(String::from_utf8_lossy(&written), "", "bytes written to descriptor 2");
    ''',
}
