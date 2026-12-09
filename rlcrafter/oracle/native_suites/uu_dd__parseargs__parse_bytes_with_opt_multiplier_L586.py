"""Supplemental cases for uu_dd::parseargs::parse_bytes_with_opt_multiplier."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 20877
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::os::fd::AsRawFd;

const TOO_LARGE: &str = "Value too large for defined data type";
const ZERO_WARNING: &str = "dd-warning-zero-multiplier";

fn invalid(s: &str) -> Result<u64, ParseError> {
    Err(ParseError::InvalidNumber(s.to_string()))
}

fn too_large(s: &str) -> Result<u64, ParseError> {
    Err(ParseError::InvalidNumberWithErrMsg(s.to_string(), TOO_LARGE.to_string()))
}

fn parse_failure(s: &str) -> Result<u64, ParseError> {
    Err(ParseError::MultiplierStringParseFailure(s.to_string()))
}

fn overflow(s: &str) -> Result<u64, ParseError> {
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

/// `count` warning lines with this text, as the utility writes them.
fn warning_lines(text: &str, count: usize) -> String {
    ::std::format!("{}: warning: {text}\n", ::uucore::util_name()).repeat(count)
}

/// Asserts the result for `input` and the number of zero-multiplier warnings written to descriptor 2.
fn assert_parse(input: &str, expected: Result<u64, ParseError>, warnings: usize) {
    let (result, written) = with_stderr(|| parse_bytes_with_opt_multiplier(input));
    ::std::assert_eq!(result, expected, "{input:?}: result");
    ::std::assert_eq!(String::from_utf8_lossy(&written), warning_lines(ZERO_WARNING, warnings),
        "{input:?}: bytes written to descriptor 2");
}

/// An environment variable set until dropped.
struct EnvGuard {
    key: &'static str,
    previous: Option<::std::ffi::OsString>,
}

impl EnvGuard {
    fn set(key: &'static str, value: &str) -> Self {
        let previous = ::std::env::var_os(key);
        unsafe { ::std::env::set_var(key, value) };
        Self { key, previous }
    }
}

impl Drop for EnvGuard {
    fn drop(&mut self) {
        match self.previous.take() {
            Some(value) => unsafe { ::std::env::set_var(self.key, value) },
            None => unsafe { ::std::env::remove_var(self.key) },
        }
    }
}
'''
CASES = {
    'single_component_errors_name_the_whole_operand': r'''
    assert_parse("77zz", invalid("77zz"), 0);
    assert_parse("-7", invalid("-7"), 0);
    assert_parse("99999999999999999999", too_large("99999999999999999999"), 0);
    assert_parse("1Z", too_large("1Z"), 0);
    assert_parse("5cw", parse_failure("5cw"), 0);
    assert_parse("c", parse_failure("c"), 0);
    assert_parse("9223372036854775808w", overflow("9223372036854775808w"), 0);
    assert_parse("2X3", invalid("2X3"), 0);
    assert_parse("0X5", invalid("0X5"), 0);
    ''',
    'single_component_values_follow_the_size_parser': r'''
    assert_parse("017", Ok(15), 0);
    assert_parse("08", invalid("08"), 0);
    assert_parse("00", Ok(0), 0);
    assert_parse("0", Ok(0), 0);
    assert_parse("1KD", Ok(1000), 0);
    assert_parse("1kiB", Ok(1024), 0);
    assert_parse("15E", Ok(15 << 60), 0);
    assert_parse("16E", too_large("16E"), 0);
    assert_parse("18446744073709551615", Ok(u64::MAX), 0);
    assert_parse("18446744073709551615B", Ok(u64::MAX), 0);
    assert_parse("%", invalid("%"), 0);
    ''',
    'components_multiply_left_to_right': r'''
    assert_parse("2x3", Ok(6), 0);
    assert_parse("1bx1b", Ok(262144), 0);
    assert_parse("1Bx2", Ok(2), 0);
    assert_parse("1KiBx2", Ok(2048), 0);
    assert_parse("017x2", Ok(30), 0);
    assert_parse("10x10x10x10", Ok(10000), 0);
    assert_parse("3wx2cx1b", Ok(6144), 0);
    assert_parse("2cx3", Ok(6), 0);
    assert_parse("5c7x2", Ok(10), 0);
    assert_parse("+2cx3", Ok(6), 0);
    let twos = ["2"; 63].join("x");
    assert_parse(&twos, Ok(1 << 63), 0);
    ''',
    'product_overflow_reports_invalid_number_for_the_whole_operand': r'''
    assert_parse("4294967296x4294967296", invalid("4294967296x4294967296"), 0);
    assert_parse("4294967296x4294967295", Ok(18446744069414584320), 0);
    assert_parse("3x6148914691236517205", Ok(u64::MAX), 0);
    assert_parse("3x6148914691236517206", invalid("3x6148914691236517206"), 0);
    assert_parse("1x18446744073709551615", Ok(u64::MAX), 0);
    assert_parse("2x9223372036854775807w", invalid("2x9223372036854775807w"), 0);
    assert_parse("9223372036854775808wx1", overflow("9223372036854775808wx1"), 0);
    let twos = ["2"; 64].join("x");
    assert_parse(&twos, invalid(&twos), 0);
    ''',
    'each_zero_component_before_the_last_writes_one_warning': r'''
    assert_parse("0x5", Ok(0), 1);
    assert_parse("0x0", Ok(0), 1);
    assert_parse("0x0x0", Ok(0), 2);
    assert_parse("0x0x0x7", Ok(0), 3);
    assert_parse("5x0", Ok(0), 0);
    assert_parse("5x0x5", Ok(0), 1);
    assert_parse("00x5", Ok(0), 0);
    assert_parse("0cx5", Ok(0), 0);
    assert_parse("0Bx5", Ok(0), 0);
    assert_parse("0x10", Ok(0), 1);
    ''',
    'zero_product_absorbs_later_overflow': r'''
    assert_parse("0x18446744073709551615x18446744073709551615", Ok(0), 1);
    assert_parse("2x0x18446744073709551615", Ok(0), 1);
    assert_parse("18446744073709551615x0", Ok(0), 0);
    assert_parse("18446744073709551615x18446744073709551615x0",
        invalid("18446744073709551615x18446744073709551615x0"), 0);
    ''',
    'warnings_are_written_before_a_later_component_fails': r'''
    assert_parse("0x", invalid("0x"), 1);
    assert_parse("0xbad", parse_failure("bad"), 1);
    assert_parse("0xFF", invalid("0xFF"), 1);
    assert_parse("0x18446744073709551616", too_large("0x18446744073709551616"), 1);
    assert_parse("0x0xq", invalid("0x0xq"), 2);
    assert_parse("0x5cw", parse_failure("0x5cw"), 1);
    assert_parse("0x0x36028797018963968b", overflow("0x0x36028797018963968b"), 2);
    assert_parse("0xx", invalid("0xx"), 1);
    ''',
    'scan_stops_at_the_first_failing_component': r'''
    assert_parse("5xbadx0x7", parse_failure("bad"), 0);
    assert_parse("xx0x1", invalid("xx0x1"), 0);
    assert_parse("18446744073709551615x2x0x5", invalid("18446744073709551615x2x0x5"), 0);
    assert_parse("1x2cwx0x1", parse_failure("1x2cwx0x1"), 0);
    assert_parse("0x7xbadx0x1", parse_failure("bad"), 1);
    ''',
    'empty_components_are_invalid_numbers': r'''
    assert_parse("x", invalid("x"), 0);
    assert_parse("7x", invalid("7x"), 0);
    assert_parse("x7", invalid("x7"), 0);
    assert_parse("7xx7", invalid("7xx7"), 0);
    assert_parse("xxx", invalid("xxx"), 0);
    ''',
    'signs_and_spaces_inside_components': r'''
    assert_parse("+2x3", invalid("+2x3"), 0);
    assert_parse(" 2x3", invalid(" 2x3"), 0);
    assert_parse("2x 3", invalid("2x 3"), 0);
    assert_parse("2x-3", invalid("2x-3"), 0);
    assert_parse("2x+3c", Ok(6), 0);
    assert_parse("2x-3c", parse_failure("-3c"), 0);
    ''',
    'error_text_of_each_variant': r'''
    let (texts, written) = with_stderr(|| [
        parse_bytes_with_opt_multiplier("2x16E"),
        parse_bytes_with_opt_multiplier("2xK"),
        parse_bytes_with_opt_multiplier("2x1cw"),
        parse_bytes_with_opt_multiplier("2x9223372036854775808w"),
        parse_bytes_with_opt_multiplier("4294967296x4294967296"),
    ].map(|result| result.map_err(|error| error.to_string())));
    ::std::assert_eq!(texts, [
        Err(::std::format!("invalid number: '2x16E': {TOO_LARGE}")),
        Err("dd-error-invalid-number".to_string()),
        Err("dd-error-multiplier-parse-failure".to_string()),
        Err("dd-error-multiplier-overflow".to_string()),
        Err("dd-error-invalid-number".to_string()),
    ], "error texts");
    ::std::assert_eq!(String::from_utf8_lossy(&written), "", "bytes written to descriptor 2");
    ''',
    'localized_warning_quotes_the_zero_and_its_alternative': r'''
    let _lang = EnvGuard::set("LANG", "en_US.UTF-8");
    let localized = ::uucore::locale::setup_localization("dd").is_ok();
    let (result, written) = with_stderr(|| parse_bytes_with_opt_multiplier("0x0x5"));
    ::std::assert!(localized, "setup_localization(\"dd\") failed");
    ::std::assert_eq!(result, Ok(0), "\"0x0x5\": result");
    let text = "'0x' is a zero multiplier; use '00x' if that is intended";
    ::std::assert_eq!(String::from_utf8_lossy(&written), warning_lines(text, 2),
        "\"0x0x5\": bytes written to descriptor 2");
    let (result, written) = with_stderr(|| parse_bytes_with_opt_multiplier("0xq"));
    ::std::assert_eq!(result.map_err(|error| error.to_string()), Err("invalid number: '0xq'".to_string()),
        "\"0xq\": error text");
    ::std::assert_eq!(String::from_utf8_lossy(&written), warning_lines(text, 1),
        "\"0xq\": bytes written to descriptor 2");
    ''',
}
