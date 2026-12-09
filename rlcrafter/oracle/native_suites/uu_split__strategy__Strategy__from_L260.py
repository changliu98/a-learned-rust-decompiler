"""Supplemental cases for uu_split::strategy::Strategy::from."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/strategy.rs'
START = 9201
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::clap::ArgMatches;
use ::std::ffi::OsString;

const MAX: &str = "18446744073709551615";

/// `split ARGS` as the crate's own command parses it.
fn matches(args: &[&str]) -> ArgMatches {
    let mut argv = ::std::vec!["split"];
    argv.extend_from_slice(args);
    match crate::uu_app().try_get_matches_from(&argv) {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("split {args:?} did not parse: {error}"),
    }
}

/// A result with its variant and every value, errors in full.
fn shown(result: Result<Strategy, StrategyError>) -> String {
    match result {
        Ok(Strategy::Lines(n)) => ::std::format!("Lines({n})"),
        Ok(Strategy::Bytes(n)) => ::std::format!("Bytes({n})"),
        Ok(Strategy::LineBytes(n)) => ::std::format!("LineBytes({n})"),
        Ok(Strategy::Number(number_type)) => ::std::format!("Number({number_type:?})"),
        Err(error) => ::std::format!("Err({error:?})"),
    }
}

fn expect(args: &[&str], obsolete: Option<&str>, expected: &str) {
    let parsed = matches(args);
    let actual = shown(Strategy::from(&parsed, obsolete));
    ::std::assert_eq!(actual, expected, "Strategy::from(split {args:?}, {obsolete:?})");
}

fn option_error(kind: &str, error: &str, value: &str, short: char, long: &str) -> String {
    ::std::format!("Err({kind}({error}, Some(OptionValue {{ value: {value:?}, short: Some({short:?}), long: Some({long:?}) }})))")
}

fn lines_error(error: &str, value: &str) -> String {
    option_error("Lines", error, value, 'l', "lines")
}

fn bytes_error(error: &str, value: &str) -> String {
    option_error("Bytes", error, value, 'b', "bytes")
}

fn line_bytes_error(error: &str, value: &str) -> String {
    option_error("Bytes", error, value, 'C', "line-bytes")
}

fn obsolete_error(text: &str) -> String {
    ::std::format!("Err(Lines(ParseFailure({text:?}), None))")
}

/// The displayed error of `split ARGS` with the obsolete count.
fn error_text(args: &[&str], obsolete: Option<&str>) -> String {
    let parsed = matches(args);
    match Strategy::from(&parsed, obsolete) {
        Ok(strategy) => ::std::panic!("Strategy::from(split {args:?}, {obsolete:?}) returned {}", shown(Ok(strategy))),
        Err(error) => error.to_string(),
    }
}

struct EnvGuard {
    key: &'static str,
    previous: Option<OsString>,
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
    'without_a_strategy_option_or_obsolete_count_lines_default_to_1000': r'''
    expect(&[], None, "Lines(1000)");
    expect(&["-d", "--verbose", "-a", "3", "in", "pre"], None, "Lines(1000)");
    expect(&["-e", "-t", ","], None, "Lines(1000)");
    expect(&["--additional-suffix=.x", "--filter=cat"], None, "Lines(1000)");
    expect(&["-x", "--io-blksize=4096", "--numeric-suffixes=2"], None, "Lines(1000)");
    ''',
    'obsolete_counts_become_line_counts_saturating_at_u64_max': r'''
    expect(&[], Some("1"), "Lines(1)");
    expect(&[], Some(MAX), "Lines(18446744073709551615)");
    expect(&[], Some("18446744073709551616"), "Lines(18446744073709551615)");
    expect(&[], Some("99999999999999999999999"), "Lines(18446744073709551615)");
    expect(&[], Some("999999999999999999999999999999999999999999"), "Lines(18446744073709551615)");
    expect(&[], Some("1K"), "Lines(1024)");
    expect(&[], Some("16E"), "Lines(18446744073709551615)");
    expect(&[], Some("1Q"), "Lines(18446744073709551615)");
    expect(&[], Some("0x10"), "Lines(16)");
    expect(&[], Some("010"), "Lines(8)");
    expect(&[], Some("b"), "Lines(512)");
    expect(&[], Some("k"), "Lines(1024)");
    expect(&["-d", "in"], Some("22"), "Lines(22)");
    ''',
    'zero_or_unparsable_obsolete_counts_report_unquoted_text': r'''
    expect(&[], Some("0"), &obsolete_error("0"));
    expect(&[], Some("00"), &obsolete_error("0"));
    expect(&[], Some("0K"), &obsolete_error("0"));
    expect(&[], Some("0x0"), &obsolete_error("0"));
    expect(&[], Some("abc"), &obsolete_error("abc"));
    expect(&[], Some(""), &obsolete_error(""));
    expect(&[], Some("1X"), &obsolete_error("1X"));
    expect(&[], Some("-1"), &obsolete_error("-1"));
    expect(&[], Some(" 1"), &obsolete_error(" 1"));
    expect(&[], Some("08"), &obsolete_error("08"));
    expect(&[], Some("1QQ"), &obsolete_error("1QQ"));
    ''',
    'an_obsolete_count_with_any_strategy_option_is_multiple_ways': r'''
    expect(&["-l", "1000"], Some("5"), "Err(MultipleWays)");
    expect(&["-b", "1"], Some("5"), "Err(MultipleWays)");
    expect(&["-C", "1"], Some("5"), "Err(MultipleWays)");
    expect(&["-n", "1"], Some("5"), "Err(MultipleWays)");
    expect(&["-b", "x"], Some("abc"), "Err(MultipleWays)");
    expect(&["-n", "0"], Some("0"), "Err(MultipleWays)");
    expect(&["--lines=0"], Some("0"), "Err(MultipleWays)");
    ''',
    'line_option_values_take_size_units_and_saturate': r'''
    expect(&["-l", "1"], None, "Lines(1)");
    expect(&["--lines=18446744073709551615"], None, "Lines(18446744073709551615)");
    expect(&["-l", "18446744073709551616"], None, "Lines(18446744073709551615)");
    expect(&["-l", "2K"], None, "Lines(2048)");
    expect(&["-l", "1000"], None, "Lines(1000)");
    expect(&["-l", "0x1F"], None, "Lines(31)");
    expect(&["-l", "1MB"], None, "Lines(1000000)");
    ''',
    'line_option_errors_carry_the_parse_error_and_the_option': r'''
    expect(&["-l", "abc"], None, &lines_error(r#"ParseFailure("'abc'")"#, "abc"));
    expect(&["-l", "00"], None, &lines_error(r#"ParseFailure("00")"#, "00"));
    expect(&["-l", "0K"], None, &lines_error(r#"ParseFailure("0K")"#, "0K"));
    expect(&["-l", "1X"], None, &lines_error(r#"InvalidSuffix("'1X'")"#, "1X"));
    expect(&["-l", "-1"], None, &lines_error(r#"ParseFailure("'-1'")"#, "-1"));
    expect(&["--lines="], None, &lines_error(r#"ParseFailure("''")"#, ""));
    expect(&["-l", "1.5"], None, &lines_error(r#"InvalidSuffix("'1.5'")"#, "1.5"));
    expect(&["-l", "08"], None, &lines_error(r#"ParseFailure("08")"#, "08"));
    expect(&["-l", "it's"], None, &lines_error(r#"ParseFailure("\"it's\"")"#, "it's"));
    ''',
    'byte_option_values_and_errors': r'''
    expect(&["-b", "1"], None, "Bytes(1)");
    expect(&["--bytes=1M"], None, "Bytes(1048576)");
    expect(&["-b", "99999999999999999999"], None, "Bytes(18446744073709551615)");
    expect(&["-b", "5Y"], None, "Bytes(18446744073709551615)");
    expect(&["-b", "1kD"], None, "Bytes(1000)");
    expect(&["-b", "0"], None, &bytes_error(r#"ParseFailure("0")"#, "0"));
    expect(&["-b", "000"], None, &bytes_error(r#"ParseFailure("000")"#, "000"));
    expect(&["-b", "abc"], None, &bytes_error(r#"ParseFailure("'abc'")"#, "abc"));
    expect(&["-b", "1Ki"], None, &bytes_error(r#"InvalidSuffix("'1Ki'")"#, "1Ki"));
    ''',
    'line_byte_option_values_and_errors_report_as_bytes_from_c': r'''
    expect(&["-C", "1"], None, "LineBytes(1)");
    expect(&["--line-bytes=4K"], None, "LineBytes(4096)");
    expect(&["-C", "18446744073709551616"], None, "LineBytes(18446744073709551615)");
    expect(&["-C", "0"], None, &line_bytes_error(r#"ParseFailure("0")"#, "0"));
    expect(&["-C", "x"], None, &line_bytes_error(r#"ParseFailure("'x'")"#, "x"));
    expect(&["-C", "2KQ"], None, &line_bytes_error(r#"InvalidSuffix("'2KQ'")"#, "2KQ"));
    ''',
    'number_option_values_become_number_types': r'''
    expect(&["-n", "4"], None, "Number(Bytes(4))");
    expect(&["-n", "2/4"], None, "Number(KthBytes(2, 4))");
    expect(&["-n", "l/4"], None, "Number(Lines(4))");
    expect(&["-n", "l/1/4"], None, "Number(KthLines(1, 4))");
    expect(&["-n", "r/4"], None, "Number(RoundRobin(4))");
    expect(&["-n", "r/4/4"], None, "Number(KthRoundRobin(4, 4))");
    expect(&["-n", "1K"], None, "Number(Bytes(1024))");
    expect(&["-n", "0"], None, r#"Err(NumberType(NumberOfChunks("0")))"#);
    expect(&["-n", "5/4"], None, r#"Err(NumberType(ChunkNumber("5")))"#);
    expect(&["-n", "l/x"], None, r#"Err(NumberType(NumberOfChunks("x")))"#);
    expect(&["--number=r/0"], None, r#"Err(NumberType(NumberOfChunks("0")))"#);
    expect(&["-n", "l/1/2/3"], None, r#"Err(NumberType(NumberOfChunks("l/1/2/3")))"#);
    ''',
    'two_or_more_strategy_options_are_multiple_ways_before_any_value_is_read': r'''
    expect(&["-l", "1", "-b", "1"], None, "Err(MultipleWays)");
    expect(&["-b", "1", "-C", "1"], None, "Err(MultipleWays)");
    expect(&["-C", "1", "-n", "1"], None, "Err(MultipleWays)");
    expect(&["-l", "1", "-n", "1"], None, "Err(MultipleWays)");
    expect(&["-l", "1", "-C", "1"], None, "Err(MultipleWays)");
    expect(&["-b", "1", "-n", "1"], None, "Err(MultipleWays)");
    expect(&["-l", "abc", "-b", "0"], None, "Err(MultipleWays)");
    expect(&["-b", "1", "-C", "2", "-l", "3", "-n", "4"], None, "Err(MultipleWays)");
    expect(&["-l", "1000", "-n", "4"], None, "Err(MultipleWays)");
    ''',
    'error_texts_are_message_ids_before_the_split_catalog_is_loaded': r'''
    ::std::assert_eq!(error_text(&["-l", "abc"], None), "split-error-invalid-number-of-lines", "-l abc");
    ::std::assert_eq!(error_text(&[], Some("0")), "split-error-invalid-number-of-lines", "obsolete 0");
    ::std::assert_eq!(error_text(&["-b", "0"], None), "split-error-invalid-number-of-bytes", "-b 0");
    ::std::assert_eq!(error_text(&["-C", "0"], None), "split-error-invalid-number-of-bytes", "-C 0");
    ::std::assert_eq!(error_text(&["-n", "0"], None), "split-error-invalid-number-of-chunks", "-n 0");
    ::std::assert_eq!(error_text(&["-n", "3/2"], None), "split-error-invalid-chunk-number", "-n 3/2");
    ::std::assert_eq!(error_text(&["-b", "1", "-l", "2"], None), "split-error-cannot-split-more-than-one-way", "-b 1 -l 2");
    ''',
    'error_texts_follow_the_english_split_catalog': r'''
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let texts = [
        error_text(&["-l", "abc"], None),
        error_text(&["-b", "0"], None),
        error_text(&["-C", "1X"], None),
        error_text(&["-l", "00"], None),
        error_text(&["-l", "-5"], None),
        error_text(&["-b", "it's"], None),
        error_text(&["-l", "1234567X"], None),
        error_text(&[], Some("abc")),
        error_text(&[], Some("00")),
        error_text(&[], Some("")),
        error_text(&["-b", "1", "-l", "2"], None),
        error_text(&["-n", "0"], None),
        error_text(&["-n", "r/abc/4"], None),
    ];
    ::std::assert!(localized, "setup_localization(\"split\")");
    let expected = [
        "invalid number of lines: 'abc'",
        "invalid number of bytes: 0",
        "invalid number of bytes: '1X'",
        "invalid number of lines: 0",
        "invalid number of lines: '-5'",
        "invalid number of bytes: \"it's\"",
        "invalid number of lines: '1234567X'",
        "invalid number of lines: abc",
        "invalid number of lines: 0",
        "invalid number of lines: ",
        "cannot split in more than one way",
        "invalid number of chunks: '0'",
        "invalid chunk number: 'abc'",
    ];
    ::std::assert_eq!(texts, expected, "error texts");
    ''',
}
