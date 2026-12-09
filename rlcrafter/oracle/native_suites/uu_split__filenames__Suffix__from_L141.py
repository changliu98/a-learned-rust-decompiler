"""Supplemental cases for uu_split::filenames::Suffix::from."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/filenames.rs'
START = 3125
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use crate::cli::options;
use crate::strategy::{NumberType, Strategy};
use ::clap::{Arg, ArgAction, ArgMatches, Command};
use ::std::ffi::{OsStr, OsString};
use ::std::os::unix::ffi::OsStrExt;
use ::uucore::display::Quotable;

const DEFAULT: Strategy = Strategy::Lines(1000);

/// `Suffix::from`'s result as data: every suffix field, or the error and its value.
#[derive(Debug, PartialEq)]
enum Parsed {
    Suffix { stype: &'static str, length: usize, start: usize, auto_widening: bool, additional: OsString },
    NotParsable(String),
    ContainsSeparator(OsString),
    TooSmall(usize),
}

fn kind(stype: SuffixType) -> &'static str {
    match stype {
        SuffixType::Alphabetic => "alphabetic",
        SuffixType::Decimal => "decimal",
        SuffixType::Hexadecimal => "hexadecimal",
    }
}

fn parsed(result: Result<Suffix, SuffixError>) -> Parsed {
    match result {
        Ok(suffix) => Parsed::Suffix {
            stype: kind(suffix.stype),
            length: suffix.length,
            start: suffix.start,
            auto_widening: suffix.auto_widening,
            additional: suffix.additional,
        },
        Err(SuffixError::NotParsable(value)) => Parsed::NotParsable(value),
        Err(SuffixError::ContainsSeparator(value)) => Parsed::ContainsSeparator(value),
        Err(SuffixError::TooSmall(length)) => Parsed::TooSmall(length),
    }
}

/// An accepted suffix whose additional suffix is empty.
fn ok(stype: &'static str, length: usize, start: usize, auto_widening: bool) -> Parsed {
    with_additional(stype, length, start, auto_widening, b"")
}

fn with_additional(stype: &'static str, length: usize, start: usize, auto_widening: bool, additional: &[u8]) -> Parsed {
    Parsed::Suffix { stype, length, start, auto_widening, additional: OsStr::from_bytes(additional).to_os_string() }
}

fn not_parsable(value: &str) -> Parsed {
    Parsed::NotParsable(value.to_string())
}

fn separator(value: &[u8]) -> Parsed {
    Parsed::ContainsSeparator(OsStr::from_bytes(value).to_os_string())
}

fn number(number_type: NumberType) -> Strategy {
    Strategy::Number(number_type)
}

fn describe(strategy: &Strategy) -> String {
    match strategy {
        Strategy::Lines(count) => ::std::format!("Lines({count})"),
        Strategy::Bytes(count) => ::std::format!("Bytes({count})"),
        Strategy::LineBytes(count) => ::std::format!("LineBytes({count})"),
        Strategy::Number(number_type) => ::std::format!("Number({number_type:?})"),
    }
}

struct Row {
    args: &'static [&'static [u8]],
    strategy: Strategy,
    expected: Parsed,
}

fn row(args: &'static [&'static [u8]], strategy: Strategy, expected: Parsed) -> Row {
    Row { args, strategy, expected }
}

fn os_args(args: &[&[u8]]) -> Vec<OsString> {
    let mut argv = ::std::vec![OsString::from("split")];
    argv.extend(args.iter().map(|arg| OsStr::from_bytes(arg).to_os_string()));
    argv
}

/// `split ARGS...` parsed by the utility's own command.
fn split_args(args: &[&[u8]]) -> ArgMatches {
    let argv = os_args(args);
    match crate::uu_app().try_get_matches_from(&argv) {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("{argv:?} did not parse: {error}"),
    }
}

/// `split ARGS...` parsed by a command that has the suffix options and no overrides among them.
fn independent_args(args: &[&[u8]]) -> ArgMatches {
    let command = Command::new("split")
        .arg(Arg::new(options::NUMERIC_SUFFIXES).long(options::NUMERIC_SUFFIXES).require_equals(true).num_args(0..=1))
        .arg(Arg::new(options::HEX_SUFFIXES).long(options::HEX_SUFFIXES).require_equals(true).num_args(0..=1))
        .arg(Arg::new(options::NUMERIC_SUFFIXES_SHORT).short('d').action(ArgAction::SetTrue))
        .arg(Arg::new(options::HEX_SUFFIXES_SHORT).short('x').action(ArgAction::SetTrue))
        .arg(Arg::new(options::SUFFIX_LENGTH).short('a'))
        .arg(Arg::new(options::ADDITIONAL_SUFFIX).long(options::ADDITIONAL_SUFFIX).default_value("")
            .value_parser(::clap::value_parser!(OsString)));
    let argv = os_args(args);
    match command.try_get_matches_from(&argv) {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("{argv:?} did not parse: {error}"),
    }
}

/// `Suffix::from` on every row; fails listing each row whose result differs.
fn check(rows: &[Row], parse: fn(&[&[u8]]) -> ArgMatches, label: &str) {
    let mut differences = Vec::new();
    for row in rows {
        let matches = parse(row.args);
        let got = parsed(Suffix::from(&matches, &row.strategy));
        if got != row.expected {
            let args: Vec<&OsStr> = row.args.iter().map(|arg| OsStr::from_bytes(arg)).collect();
            differences.push(::std::format!("{args:?} with {}: got {got:?}, expected {:?}",
                describe(&row.strategy), row.expected));
        }
    }
    ::std::assert!(differences.is_empty(), "{label}: {} of {} rows differ:\n{}",
        differences.len(), rows.len(), differences.join("\n"));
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
    'suffix_type_and_start_follow_the_last_suffix_option': r'''
    check(&[
        row(&[], DEFAULT, ok("alphabetic", 2, 0, true)),
        row(&[b"-d"], DEFAULT, ok("decimal", 2, 0, true)),
        row(&[b"-x"], DEFAULT, ok("hexadecimal", 2, 0, true)),
        row(&[b"--numeric-suffixes"], DEFAULT, ok("decimal", 2, 0, true)),
        row(&[b"--hex-suffixes"], DEFAULT, ok("hexadecimal", 2, 0, true)),
        row(&[b"--numeric-suffixes=0"], DEFAULT, ok("decimal", 2, 0, false)),
        row(&[b"--hex-suffixes=0"], DEFAULT, ok("hexadecimal", 2, 0, false)),
        row(&[b"--numeric-suffixes=12"], DEFAULT, ok("decimal", 2, 12, false)),
        row(&[b"--numeric-suffixes=010"], DEFAULT, ok("decimal", 2, 10, false)),
        row(&[b"--numeric-suffixes=+7"], DEFAULT, ok("decimal", 2, 7, false)),
        row(&[b"--hex-suffixes=1f"], DEFAULT, ok("hexadecimal", 2, 31, false)),
        row(&[b"--hex-suffixes=FF"], DEFAULT, ok("hexadecimal", 2, 255, false)),
        row(&[b"--hex-suffixes=10"], DEFAULT, ok("hexadecimal", 2, 16, false)),
        row(&[b"--hex-suffixes=+a"], DEFAULT, ok("hexadecimal", 2, 10, false)),
        row(&[b"--numeric-suffixes=18446744073709551615"], DEFAULT, ok("decimal", 2, usize::MAX, false)),
        row(&[b"--hex-suffixes=ffffffffffffffff"], DEFAULT, ok("hexadecimal", 2, usize::MAX, false)),
        row(&[b"-d", b"-x"], DEFAULT, ok("hexadecimal", 2, 0, true)),
        row(&[b"-x", b"-d"], DEFAULT, ok("decimal", 2, 0, true)),
        row(&[b"--numeric-suffixes=5", b"-x"], DEFAULT, ok("hexadecimal", 2, 0, true)),
        row(&[b"-x", b"--numeric-suffixes=5"], DEFAULT, ok("decimal", 2, 5, false)),
        row(&[b"--hex-suffixes=a", b"--numeric-suffixes=3"], DEFAULT, ok("decimal", 2, 3, false)),
        row(&[b"--numeric-suffixes=3", b"--hex-suffixes=a"], DEFAULT, ok("hexadecimal", 2, 10, false)),
        row(&[b"--numeric-suffixes=3", b"--numeric-suffixes=4"], DEFAULT, ok("decimal", 2, 4, false)),
        row(&[b"--hex-suffixes=b", b"-d"], DEFAULT, ok("decimal", 2, 0, true)),
        row(&[b"--numeric-suffixes=q", b"-x"], DEFAULT, ok("hexadecimal", 2, 0, true)),
    ], split_args, "suffix type and start");
    ''',
    'unparsable_start_values_are_reported_verbatim': r'''
    check(&[
        row(&[b"--numeric-suffixes=x"], DEFAULT, not_parsable("x")),
        row(&[b"--numeric-suffixes=-1"], DEFAULT, not_parsable("-1")),
        row(&[b"--numeric-suffixes=-0"], DEFAULT, not_parsable("-0")),
        row(&[b"--numeric-suffixes=1.5"], DEFAULT, not_parsable("1.5")),
        row(&[b"--numeric-suffixes= 1"], DEFAULT, not_parsable(" 1")),
        row(&[b"--numeric-suffixes=1a"], DEFAULT, not_parsable("1a")),
        row(&[b"--numeric-suffixes=a"], DEFAULT, not_parsable("a")),
        row(&[b"--numeric-suffixes=+"], DEFAULT, not_parsable("+")),
        row(&[b"--numeric-suffixes="], DEFAULT, not_parsable("")),
        row(&[b"--numeric-suffixes=0x10"], DEFAULT, not_parsable("0x10")),
        row(&[b"--numeric-suffixes=18446744073709551616"], DEFAULT, not_parsable("18446744073709551616")),
        row(&[b"--hex-suffixes=g"], DEFAULT, not_parsable("g")),
        row(&[b"--hex-suffixes=0x1f"], DEFAULT, not_parsable("0x1f")),
        row(&[b"--hex-suffixes=-1"], DEFAULT, not_parsable("-1")),
        row(&[b"--hex-suffixes=1 "], DEFAULT, not_parsable("1 ")),
        row(&[b"--hex-suffixes=10000000000000000"], DEFAULT, not_parsable("10000000000000000")),
        row(&[b"--hex-suffixes=\xd9\xa3"], DEFAULT, not_parsable("\u{663}")),
        row(&[b"--numeric-suffixes=x", b"-a", b"y"], DEFAULT, not_parsable("x")),
        row(&[b"--hex-suffixes=z", b"--additional-suffix=a/b"], DEFAULT, not_parsable("z")),
        row(&[b"-x", b"--numeric-suffixes=q"], DEFAULT, not_parsable("q")),
        row(&[b"--numeric-suffixes=x"], number(NumberType::Bytes(5)), not_parsable("x")),
    ], split_args, "unparsable start values");
    ''',
    'suffix_length_option_sets_the_width_and_turns_widening_off': r'''
    check(&[
        row(&[b"-a", b"1"], DEFAULT, ok("alphabetic", 1, 0, false)),
        row(&[b"-a", b"2"], DEFAULT, ok("alphabetic", 2, 0, false)),
        row(&[b"-a3"], DEFAULT, ok("alphabetic", 3, 0, false)),
        row(&[b"--suffix-length=5"], DEFAULT, ok("alphabetic", 5, 0, false)),
        row(&[b"--suffix-length", b"6"], DEFAULT, ok("alphabetic", 6, 0, false)),
        row(&[b"-a", b"4096"], DEFAULT, ok("alphabetic", 4096, 0, false)),
        row(&[b"-a", b"+4"], DEFAULT, ok("alphabetic", 4, 0, false)),
        row(&[b"-a", b"007"], DEFAULT, ok("alphabetic", 7, 0, false)),
        row(&[b"-a", b"0"], DEFAULT, ok("alphabetic", 2, 0, true)),
        row(&[b"-a", b"00"], DEFAULT, ok("alphabetic", 2, 0, true)),
        row(&[b"-d", b"-a", b"0"], DEFAULT, ok("decimal", 2, 0, true)),
        row(&[b"-a", b"0", b"--numeric-suffixes=3"], DEFAULT, ok("decimal", 2, 3, false)),
        row(&[b"-a", b"1", b"--hex-suffixes=f"], DEFAULT, ok("hexadecimal", 1, 15, false)),
        row(&[b"-a", b"9", b"-x"], DEFAULT, ok("hexadecimal", 9, 0, false)),
        row(&[b"-a", b"3"], Strategy::Bytes(10), ok("alphabetic", 3, 0, false)),
        row(&[b"-a", b"3"], Strategy::LineBytes(10), ok("alphabetic", 3, 0, false)),
    ], split_args, "suffix lengths");
    ''',
    'invalid_or_oversized_lengths_are_reported_verbatim': r'''
    check(&[
        row(&[b"-a", b"4097"], DEFAULT, not_parsable("4097")),
        row(&[b"--suffix-length=99999"], DEFAULT, not_parsable("99999")),
        row(&[b"-a", b"18446744073709551615"], DEFAULT, not_parsable("18446744073709551615")),
        row(&[b"-a", b"18446744073709551616"], DEFAULT, not_parsable("18446744073709551616")),
        row(&[b"-a", b"-1"], DEFAULT, not_parsable("-1")),
        row(&[b"-a", b""], DEFAULT, not_parsable("")),
        row(&[b"-a", b"x"], DEFAULT, not_parsable("x")),
        row(&[b"-a", b"2.0"], DEFAULT, not_parsable("2.0")),
        row(&[b"-a", b" 2"], DEFAULT, not_parsable(" 2")),
        row(&[b"-a", b"0x2"], DEFAULT, not_parsable("0x2")),
        row(&[b"-d", b"-a", b"4097"], DEFAULT, not_parsable("4097")),
        row(&[b"--numeric-suffixes=7", b"-a", b"z"], DEFAULT, not_parsable("z")),
        row(&[b"-a", b"x", b"--additional-suffix=a/b"], DEFAULT, not_parsable("x")),
        row(&[b"-a", b"x"], number(NumberType::Bytes(1000)), not_parsable("x")),
        row(&[b"-a", b"5000"], number(NumberType::Bytes(2)), not_parsable("5000")),
    ], split_args, "invalid lengths");
    ''',
    'number_strategy_widens_the_default_length_to_hold_every_chunk': r'''
    check(&[
        row(&[], number(NumberType::Bytes(1)), ok("alphabetic", 2, 0, false)),
        row(&[], number(NumberType::Bytes(26)), ok("alphabetic", 2, 0, false)),
        row(&[], number(NumberType::Bytes(27)), ok("alphabetic", 2, 0, false)),
        row(&[], number(NumberType::Bytes(676)), ok("alphabetic", 2, 0, false)),
        row(&[], number(NumberType::Bytes(677)), ok("alphabetic", 3, 0, false)),
        row(&[], number(NumberType::KthBytes(9, 17576)), ok("alphabetic", 3, 0, false)),
        row(&[], number(NumberType::Lines(17577)), ok("alphabetic", 4, 0, false)),
        row(&[], number(NumberType::KthLines(1, 100000)), ok("alphabetic", 4, 0, false)),
        row(&[], number(NumberType::RoundRobin(456976)), ok("alphabetic", 4, 0, false)),
        row(&[], number(NumberType::Bytes(u64::MAX)), ok("alphabetic", 14, 0, false)),
        row(&[b"-d"], number(NumberType::Lines(10)), ok("decimal", 2, 0, false)),
        row(&[b"-d"], number(NumberType::Lines(99)), ok("decimal", 2, 0, false)),
        row(&[b"-d"], number(NumberType::Lines(100)), ok("decimal", 2, 0, false)),
        row(&[b"-d"], number(NumberType::Lines(101)), ok("decimal", 3, 0, false)),
        row(&[b"-d"], number(NumberType::Lines(1000)), ok("decimal", 3, 0, false)),
        row(&[b"-d"], number(NumberType::Lines(1001)), ok("decimal", 4, 0, false)),
        row(&[b"--numeric-suffixes"], number(NumberType::RoundRobin(1000000)), ok("decimal", 6, 0, false)),
        row(&[b"-d"], number(NumberType::KthRoundRobin(5, 1000000000)), ok("decimal", 9, 0, false)),
        row(&[b"-d"], number(NumberType::Bytes(u64::MAX)), ok("decimal", 20, 0, false)),
        row(&[b"-x"], number(NumberType::RoundRobin(16)), ok("hexadecimal", 2, 0, false)),
        row(&[b"-x"], number(NumberType::RoundRobin(256)), ok("hexadecimal", 2, 0, false)),
        row(&[b"-x"], number(NumberType::RoundRobin(257)), ok("hexadecimal", 3, 0, false)),
        row(&[b"-x"], number(NumberType::KthRoundRobin(1, 4096)), ok("hexadecimal", 3, 0, false)),
        row(&[b"--hex-suffixes"], number(NumberType::KthBytes(2, 4097)), ok("hexadecimal", 4, 0, false)),
        row(&[b"-x"], number(NumberType::Bytes(1048576)), ok("hexadecimal", 5, 0, false)),
        row(&[b"-x"], number(NumberType::Bytes(u64::MAX)), ok("hexadecimal", 16, 0, false)),
        row(&[b"-a", b"0"], number(NumberType::Bytes(1)), ok("alphabetic", 2, 0, false)),
        row(&[b"-a", b"0"], number(NumberType::Bytes(26)), ok("alphabetic", 1, 0, false)),
        row(&[b"-a", b"0", b"-d"], number(NumberType::Bytes(5)), ok("decimal", 1, 0, false)),
        row(&[b"-a", b"0", b"-d"], number(NumberType::Bytes(1000)), ok("decimal", 3, 0, false)),
        row(&[b"-a", b"0", b"-x"], number(NumberType::Bytes(4097)), ok("hexadecimal", 4, 0, false)),
    ], split_args, "chunk counts");
    ''',
    'start_offsets_count_toward_the_required_length': r'''
    check(&[
        row(&[b"--numeric-suffixes=1"], number(NumberType::RoundRobin(100)), ok("decimal", 3, 1, false)),
        row(&[b"--numeric-suffixes=5"], number(NumberType::Lines(10)), ok("decimal", 2, 5, false)),
        row(&[b"--numeric-suffixes=9"], number(NumberType::Bytes(1)), ok("decimal", 2, 9, false)),
        row(&[b"--numeric-suffixes=99"], number(NumberType::Bytes(1)), ok("decimal", 2, 99, false)),
        row(&[b"--numeric-suffixes=100"], number(NumberType::RoundRobin(100)), Parsed::TooSmall(3)),
        row(&[b"--numeric-suffixes=95"], number(NumberType::Lines(10)), Parsed::TooSmall(3)),
        row(&[b"--numeric-suffixes=90", b"-a", b"2"], number(NumberType::Lines(10)), ok("decimal", 2, 90, false)),
        row(&[b"--numeric-suffixes=91", b"-a", b"2"], number(NumberType::Lines(10)), Parsed::TooSmall(3)),
        row(&[b"--hex-suffixes=1"], number(NumberType::Bytes(300)), ok("hexadecimal", 3, 1, false)),
        row(&[b"--hex-suffixes=f0"], number(NumberType::Bytes(16)), ok("hexadecimal", 2, 240, false)),
        row(&[b"--hex-suffixes=f1"], number(NumberType::Bytes(16)), Parsed::TooSmall(3)),
        row(&[b"-a", b"0", b"--hex-suffixes=ff"], number(NumberType::Bytes(1)), Parsed::TooSmall(2)),
        row(&[b"-a", b"0", b"--numeric-suffixes=5"], number(NumberType::Bytes(3)), Parsed::TooSmall(1)),
        row(&[b"-a", b"0", b"--numeric-suffixes=2"], number(NumberType::Bytes(3)), ok("decimal", 1, 2, false)),
    ], split_args, "start offsets");
    ''',
    'explicit_lengths_must_hold_every_chunk': r'''
    check(&[
        row(&[b"-a", b"1"], number(NumberType::Bytes(26)), ok("alphabetic", 1, 0, false)),
        row(&[b"-a", b"1"], number(NumberType::Bytes(27)), Parsed::TooSmall(2)),
        row(&[b"-a", b"5"], number(NumberType::Bytes(30)), ok("alphabetic", 5, 0, false)),
        row(&[b"-a", b"2"], number(NumberType::Bytes(677)), Parsed::TooSmall(3)),
        row(&[b"-a", b"3"], number(NumberType::Bytes(677)), ok("alphabetic", 3, 0, false)),
        row(&[b"-a", b"2"], number(NumberType::Lines(676)), ok("alphabetic", 2, 0, false)),
        row(&[b"-d", b"-a", b"1"], number(NumberType::Bytes(10)), ok("decimal", 1, 0, false)),
        row(&[b"-d", b"-a", b"1"], number(NumberType::Bytes(11)), Parsed::TooSmall(2)),
        row(&[b"-a", b"1", b"-d"], number(NumberType::KthLines(3, 11)), Parsed::TooSmall(2)),
        row(&[b"--numeric-suffixes=0", b"-a", b"1"], number(NumberType::Bytes(10)), ok("decimal", 1, 0, false)),
        row(&[b"-x", b"-a", b"2"], number(NumberType::RoundRobin(256)), ok("hexadecimal", 2, 0, false)),
        row(&[b"-x", b"-a", b"2"], number(NumberType::RoundRobin(257)), Parsed::TooSmall(3)),
        row(&[b"-a", b"13"], number(NumberType::Bytes(u64::MAX)), Parsed::TooSmall(14)),
        row(&[b"-a", b"14"], number(NumberType::Bytes(u64::MAX)), ok("alphabetic", 14, 0, false)),
        row(&[b"-a", b"4096"], number(NumberType::Bytes(u64::MAX)), ok("alphabetic", 4096, 0, false)),
        row(&[b"-a", b"1", b"--additional-suffix=a/b"], number(NumberType::Bytes(27)), Parsed::TooSmall(2)),
    ], split_args, "explicit lengths with a chunk count");
    ''',
    'additional_suffix_is_kept_unless_it_contains_a_slash': r'''
    check(&[
        row(&[b"--additional-suffix=.txt"], DEFAULT, with_additional("alphabetic", 2, 0, true, b".txt")),
        row(&[b"--additional-suffix", b"-x"], DEFAULT, with_additional("alphabetic", 2, 0, true, b"-x")),
        row(&[b"--additional-suffix=-d"], DEFAULT, with_additional("alphabetic", 2, 0, true, b"-d")),
        row(&[b"--additional-suffix="], DEFAULT, ok("alphabetic", 2, 0, true)),
        row(&[b"--additional-suffix=a\\b"], DEFAULT, with_additional("alphabetic", 2, 0, true, b"a\\b")),
        row(&[b"--additional-suffix=\xff.bin"], DEFAULT, with_additional("alphabetic", 2, 0, true, b"\xff.bin")),
        row(&[b"--additional-suffix=\xe2\x88\x95"], DEFAULT, with_additional("alphabetic", 2, 0, true, b"\xe2\x88\x95")),
        row(&[b"--additional-suffix=\xef\xbc\x8f"], DEFAULT, with_additional("alphabetic", 2, 0, true, b"\xef\xbc\x8f")),
        row(&[b"-x", b"--additional-suffix=\x80"], DEFAULT, with_additional("hexadecimal", 2, 0, true, b"\x80")),
        row(&[b"--additional-suffix=/"], DEFAULT, separator(b"/")),
        row(&[b"--additional-suffix=x/"], DEFAULT, separator(b"x/")),
        row(&[b"--additional-suffix=/x"], DEFAULT, separator(b"/x")),
        row(&[b"--additional-suffix=a//b"], DEFAULT, separator(b"a//b")),
        row(&[b"--additional-suffix=\xff/\xfe"], DEFAULT, separator(b"\xff/\xfe")),
        row(&[b"--additional-suffix=.d/e", b"-a", b"3", b"-d"], DEFAULT, separator(b".d/e")),
        row(&[b"--additional-suffix=p/q"], number(NumberType::Bytes(27)), separator(b"p/q")),
    ], split_args, "additional suffixes");
    ''',
    'simultaneous_suffix_options_take_numeric_then_hex_then_d_then_x': r'''
    check(&[
        row(&[b"--numeric-suffixes=5", b"--hex-suffixes=a"], DEFAULT, ok("decimal", 2, 5, false)),
        row(&[b"--hex-suffixes=a", b"--numeric-suffixes=5"], DEFAULT, ok("decimal", 2, 5, false)),
        row(&[b"--numeric-suffixes", b"--hex-suffixes=a"], DEFAULT, ok("decimal", 2, 0, true)),
        row(&[b"--numeric-suffixes=1", b"--hex-suffixes=q"], DEFAULT, ok("decimal", 2, 1, false)),
        row(&[b"--numeric-suffixes=q", b"--hex-suffixes=a"], DEFAULT, not_parsable("q")),
        row(&[b"--hex-suffixes=a", b"-d"], DEFAULT, ok("hexadecimal", 2, 10, false)),
        row(&[b"-d", b"--hex-suffixes=z"], DEFAULT, not_parsable("z")),
        row(&[b"--hex-suffixes", b"-d", b"-x"], DEFAULT, ok("hexadecimal", 2, 0, true)),
        row(&[b"-d", b"-x"], DEFAULT, ok("decimal", 2, 0, true)),
        row(&[b"-x", b"-d"], DEFAULT, ok("decimal", 2, 0, true)),
        row(&[b"-x"], DEFAULT, ok("hexadecimal", 2, 0, true)),
        row(&[b"-d", b"-x", b"-a", b"3", b"--additional-suffix=.n"], DEFAULT, with_additional("decimal", 3, 0, false, b".n")),
        row(&[], DEFAULT, ok("alphabetic", 2, 0, true)),
        row(&[b"--numeric-suffixes=2", b"--hex-suffixes=ff"], number(NumberType::Bytes(100)), ok("decimal", 3, 2, false)),
    ], independent_args, "suffix options present together");
    ''',
    'only_the_strategy_argument_decides_the_auto_width': r'''
    check(&[
        row(&[b"-n", b"1000"], DEFAULT, ok("alphabetic", 2, 0, true)),
        row(&[b"-n", b"1000", b"-a", b"1"], DEFAULT, ok("alphabetic", 1, 0, false)),
        row(&[b"-n", b"5"], number(NumberType::Bytes(1000)), ok("alphabetic", 3, 0, false)),
        row(&[], Strategy::Lines(100000), ok("alphabetic", 2, 0, true)),
        row(&[], Strategy::Bytes(100000), ok("alphabetic", 2, 0, true)),
        row(&[], Strategy::LineBytes(100000), ok("alphabetic", 2, 0, true)),
        row(&[b"-a", b"1"], Strategy::Lines(100000), ok("alphabetic", 1, 0, false)),
        row(&[b"-e", b"--verbose", b"-t", b":", b"in", b"out-"], DEFAULT, ok("alphabetic", 2, 0, true)),
        row(&[b"--filter=cat", b"-x", b"-b", b"5"], Strategy::Bytes(5), ok("hexadecimal", 2, 0, true)),
        row(&[b"--numeric-suffixes=1000"], Strategy::Lines(1), ok("decimal", 2, 1000, false)),
        row(&[b"--numeric-suffixes=1000", b"-a", b"1"], Strategy::Bytes(5), ok("decimal", 1, 1000, false)),
        row(&[], number(NumberType::Bytes(0)), ok("alphabetic", 2, 0, true)),
        row(&[b"--numeric-suffixes=3"], number(NumberType::Bytes(0)), ok("decimal", 2, 3, false)),
    ], split_args, "strategies");
    ''',
    'error_text_quotes_the_rejected_value': r'''
    // Building the utility's command sets up localization for the test binary's own name
    // when the thread has none, so the split catalog is set up before any parsing.
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let rows = [
        row(&[b"--numeric-suffixes=x"], DEFAULT, not_parsable("x")),
        row(&[b"-a", b"4097"], DEFAULT, not_parsable("4097")),
        row(&[b"--additional-suffix=x/y"], DEFAULT, separator(b"x/y")),
        row(&[b"-a", b"1"], number(NumberType::Bytes(27)), Parsed::TooSmall(2)),
        row(&[b"--additional-suffix=\xff/"], DEFAULT, separator(b"\xff/")),
    ];
    let errors: Vec<SuffixError> = rows.iter().map(|row| match Suffix::from(&split_args(row.args), &row.strategy) {
        Ok(_) => ::std::panic!("{:?}: returned Ok", row.expected),
        Err(error) => error,
    }).collect();
    ::std::assert!(localized, "setup_localization(\"split\") failed");
    let english: Vec<String> = errors.iter().map(|error| error.to_string()).collect();
    ::std::assert_eq!(english, [
        "invalid suffix length: 'x'".to_string(),
        "invalid suffix length: '4097'".to_string(),
        "invalid suffix 'x/y', contains directory separator".to_string(),
        "the suffix length needs to be at least 2".to_string(),
        ::std::format!("invalid suffix {}, contains directory separator", OsStr::from_bytes(b"\xff/").quote()),
    ], "English error text");
    let values: Vec<Parsed> = errors.into_iter().map(|error| parsed(Err(error))).collect();
    let expected: Vec<&Parsed> = rows.iter().map(|row| &row.expected).collect();
    ::std::assert_eq!(values.iter().collect::<Vec<_>>(), expected, "error values");
    ''',
}
