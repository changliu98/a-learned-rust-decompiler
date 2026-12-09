"""Supplemental cases for uu_split::strategy::NumberType::from."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/strategy.rs'
START = 2880
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::OsString;

const MAX: u64 = u64::MAX;

fn expect(input: &str, expected: Result<NumberType, NumberTypeError>) {
    let actual = NumberType::from(input);
    ::std::assert_eq!(actual, expected, "NumberType::from({input:?})");
}

fn count_error(text: &str) -> Result<NumberType, NumberTypeError> {
    Err(NumberTypeError::NumberOfChunks(text.to_string()))
}

fn chunk_error(text: &str) -> Result<NumberType, NumberTypeError> {
    Err(NumberTypeError::ChunkNumber(text.to_string()))
}

/// The displayed error for `input`.
fn error_text(input: &str) -> String {
    match NumberType::from(input) {
        Ok(value) => ::std::panic!("NumberType::from({input:?}) returned Ok({value:?})"),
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
    'bare_counts_take_size_units_and_radix_prefixes': r'''
    expect("1", Ok(NumberType::Bytes(1)));
    expect("18446744073709551615", Ok(NumberType::Bytes(MAX)));
    expect("1K", Ok(NumberType::Bytes(1024)));
    expect("1KiB", Ok(NumberType::Bytes(1024)));
    expect("2kB", Ok(NumberType::Bytes(2000)));
    expect("1kD", Ok(NumberType::Bytes(1000)));
    expect("3M", Ok(NumberType::Bytes(3_145_728)));
    expect("1MB", Ok(NumberType::Bytes(1_000_000)));
    expect("2b", Ok(NumberType::Bytes(1024)));
    expect("1e", Ok(NumberType::Bytes(1_152_921_504_606_846_976)));
    expect("15E", Ok(NumberType::Bytes(17_293_822_569_102_704_640)));
    expect("0x10", Ok(NumberType::Bytes(16)));
    expect("0x1K", Ok(NumberType::Bytes(1024)));
    expect("010", Ok(NumberType::Bytes(8)));
    expect("007", Ok(NumberType::Bytes(7)));
    expect("0b101", Ok(NumberType::Bytes(5)));
    expect("0b1", Ok(NumberType::Bytes(1)));
    ''',
    'a_bare_unit_counts_as_one_of_that_unit': r'''
    expect("b", Ok(NumberType::Bytes(512)));
    expect("k", Ok(NumberType::Bytes(1024)));
    expect("KB", Ok(NumberType::Bytes(1000)));
    expect("kD", Ok(NumberType::Bytes(1000)));
    expect("m", Ok(NumberType::Bytes(1_048_576)));
    expect("e", Ok(NumberType::Bytes(1_152_921_504_606_846_976)));
    expect("q", count_error("q"));
    expect("R", count_error("R"));
    expect("r", count_error("r"));
    expect("l", count_error("l"));
    ''',
    'bare_counts_that_are_zero_or_unparsable_report_the_whole_text': r'''
    expect("", count_error(""));
    expect("00", count_error("00"));
    expect("0x0", count_error("0x0"));
    expect("0b0", count_error("0b0"));
    expect("0K", count_error("0K"));
    expect("0b", count_error("0b"));
    expect("-1", count_error("-1"));
    expect("+1", count_error("+1"));
    expect(" 1", count_error(" 1"));
    expect("1 ", count_error("1 "));
    expect("1.5", count_error("1.5"));
    expect("1X", count_error("1X"));
    expect("0x", count_error("0x"));
    expect("0X10", count_error("0X10"));
    expect("0b2", count_error("0b2"));
    expect("08", count_error("08"));
    expect("18446744073709551616", count_error("18446744073709551616"));
    expect("16E", count_error("16E"));
    expect("1Q", count_error("1Q"));
    expect("\u{ff15}", count_error("\u{ff15}"));
    ''',
    'kth_byte_chunks_accept_every_k_from_one_to_n': r'''
    expect("1/1", Ok(NumberType::KthBytes(1, 1)));
    expect("1/18446744073709551615", Ok(NumberType::KthBytes(1, MAX)));
    expect("18446744073709551615/18446744073709551615", Ok(NumberType::KthBytes(MAX, MAX)));
    expect("18446744073709551614/18446744073709551615", Ok(NumberType::KthBytes(MAX - 1, MAX)));
    expect("1K/2K", Ok(NumberType::KthBytes(1024, 2048)));
    expect("b/1K", Ok(NumberType::KthBytes(512, 1024)));
    expect("0x2/0x3", Ok(NumberType::KthBytes(2, 3)));
    expect("07/010", Ok(NumberType::KthBytes(7, 8)));
    expect("k/k", Ok(NumberType::KthBytes(1024, 1024)));
    ''',
    'kth_byte_errors_check_the_count_before_the_chunk_number': r'''
    expect("x/y", count_error("y"));
    expect("0/y", count_error("y"));
    expect("5/", count_error(""));
    expect("/", count_error(""));
    expect("1/18446744073709551616", count_error("18446744073709551616"));
    expect("1/16E", count_error("16E"));
    expect("x/0", chunk_error("x"));
    expect("0/0", chunk_error("0"));
    expect("1/0", chunk_error("1"));
    expect("2/1", chunk_error("2"));
    expect("18446744073709551615/18446744073709551614", chunk_error("18446744073709551615"));
    expect("18446744073709551616/1", chunk_error("18446744073709551616"));
    expect("/5", chunk_error(""));
    expect("L/5", chunk_error("L"));
    expect("R/5", chunk_error("R"));
    expect("k/5", chunk_error("k"));
    expect("-1/5", chunk_error("-1"));
    expect("1.0/2", chunk_error("1.0"));
    expect("a b/5", chunk_error("a b"));
    expect("\u{e9}/1", chunk_error("\u{e9}"));
    ''',
    'line_counts_and_kth_line_chunks': r'''
    expect("l/18446744073709551615", Ok(NumberType::Lines(MAX)));
    expect("l/1K", Ok(NumberType::Lines(1024)));
    expect("l/k", Ok(NumberType::Lines(1024)));
    expect("l/0x10", Ok(NumberType::Lines(16)));
    expect("l/1/1", Ok(NumberType::KthLines(1, 1)));
    expect("l/18446744073709551615/18446744073709551615", Ok(NumberType::KthLines(MAX, MAX)));
    expect("l/1K/2K", Ok(NumberType::KthLines(1024, 2048)));
    expect("l/1/k", Ok(NumberType::KthLines(1, 1024)));
    expect("l/", count_error(""));
    expect("l//", count_error(""));
    expect("l/00", count_error("00"));
    expect("l/0K", count_error("0K"));
    expect("l/16E", count_error("16E"));
    expect("l/-1", count_error("-1"));
    expect("l/5/", count_error(""));
    expect("l/a\"b", count_error("a\"b"));
    expect("l/$x", count_error("$x"));
    expect("l/a\nb", count_error("a\nb"));
    expect("l/18446744073709551616/18446744073709551615", chunk_error("18446744073709551616"));
    expect("l//5", chunk_error(""));
    expect("l/0/5", chunk_error("0"));
    expect("l/1/0", chunk_error("1"));
    expect("l/0/0", chunk_error("0"));
    expect("l/6/5", chunk_error("6"));
    expect("l/x/0", chunk_error("x"));
    ''',
    'round_robin_counts_and_kth_round_robin_chunks': r'''
    expect("r/18446744073709551615", Ok(NumberType::RoundRobin(MAX)));
    expect("r/1K", Ok(NumberType::RoundRobin(1024)));
    expect("r/k", Ok(NumberType::RoundRobin(1024)));
    expect("r/0x10", Ok(NumberType::RoundRobin(16)));
    expect("r/1/2", Ok(NumberType::KthRoundRobin(1, 2)));
    expect("r/18446744073709551615/18446744073709551615", Ok(NumberType::KthRoundRobin(MAX, MAX)));
    expect("r/1K/2K", Ok(NumberType::KthRoundRobin(1024, 2048)));
    expect("r/1/k", Ok(NumberType::KthRoundRobin(1, 1024)));
    expect("r/", count_error(""));
    expect("r//", count_error(""));
    expect("r/00", count_error("00"));
    expect("r/0K", count_error("0K"));
    expect("r/16E", count_error("16E"));
    expect("r/-1", count_error("-1"));
    expect("r/5/", count_error(""));
    expect("r/18446744073709551615/18446744073709551616", count_error("18446744073709551616"));
    expect("r//5", chunk_error(""));
    expect("r/0/5", chunk_error("0"));
    expect("r/1/0", chunk_error("1"));
    expect("r/0/0", chunk_error("0"));
    expect("r/6/5", chunk_error("6"));
    expect("r/x/0", chunk_error("x"));
    ''',
    'other_shapes_report_the_whole_text_as_the_count': r'''
    expect("lines/5", count_error("lines/5"));
    expect("l2/5", count_error("l2/5"));
    expect("r2/5", count_error("r2/5"));
    expect("round/5", count_error("round/5"));
    expect("lr/1", count_error("lr/1"));
    expect("rl/1", count_error("rl/1"));
    expect("1/2/3", count_error("1/2/3"));
    expect("x/1/2", count_error("x/1/2"));
    expect("L/1/2", count_error("L/1/2"));
    expect("R/1/2", count_error("R/1/2"));
    expect("l/1/2/3", count_error("l/1/2/3"));
    expect("r/1/2/", count_error("r/1/2/"));
    expect("r/0/0/0", count_error("r/0/0/0"));
    expect("l/1/2/3/4", count_error("l/1/2/3/4"));
    expect("a/b/c/d/e", count_error("a/b/c/d/e"));
    expect("//", count_error("//"));
    expect("///", count_error("///"));
    expect("it's", count_error("it's"));
    ''',
    'error_texts_are_message_ids_before_the_split_catalog_is_loaded': r'''
    ::std::assert_eq!(error_text("00"), "split-error-invalid-number-of-chunks", "00");
    ::std::assert_eq!(error_text("l/qq"), "split-error-invalid-number-of-chunks", "l/qq");
    ::std::assert_eq!(error_text("1/0"), "split-error-invalid-chunk-number", "1/0");
    ::std::assert_eq!(error_text("r/9/8"), "split-error-invalid-chunk-number", "r/9/8");
    ''',
    'error_texts_quote_the_rejected_part_in_the_english_catalog': r'''
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let texts = [
        ("l/abc/qq", error_text("l/abc/qq")),
        ("r/abc/5", error_text("r/abc/5")),
        ("", error_text("")),
        ("it's", error_text("it's")),
        ("a b/5", error_text("a b/5")),
        ("l/a\nb", error_text("l/a\nb")),
        ("l/a\"b", error_text("l/a\"b")),
        ("-1/5", error_text("-1/5")),
        ("1.5", error_text("1.5")),
        ("\u{e9}/1", error_text("\u{e9}/1")),
        ("0/0", error_text("0/0")),
        ("l/2/1", error_text("l/2/1")),
    ];
    ::std::assert!(localized, "setup_localization(\"split\")");
    let expected = [
        ("l/abc/qq", "invalid number of chunks: 'qq'"),
        ("r/abc/5", "invalid chunk number: 'abc'"),
        ("", "invalid number of chunks: ''"),
        ("it's", "invalid number of chunks: \"it's\""),
        ("a b/5", "invalid chunk number: 'a b'"),
        ("l/a\nb", "invalid number of chunks: $'a\\nb'"),
        ("l/a\"b", "invalid number of chunks: 'a\"b'"),
        ("-1/5", "invalid chunk number: '-1'"),
        ("1.5", "invalid number of chunks: '1.5'"),
        ("\u{e9}/1", "invalid chunk number: '\u{e9}'"),
        ("0/0", "invalid chunk number: '0'"),
        ("l/2/1", "invalid chunk number: '2'"),
    ];
    for ((input, actual), (_, wanted)) in texts.iter().zip(expected) {
        ::std::assert_eq!(actual, wanted, "error text for {input:?}");
    }
    ''',
}
