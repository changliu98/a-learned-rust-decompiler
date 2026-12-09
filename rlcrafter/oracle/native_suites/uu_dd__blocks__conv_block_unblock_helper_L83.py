"""Supplemental cases for uu_dd::blocks::conv_block_unblock_helper."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/blocks.rs'
START = 2239
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::any::Any;
use crate::conversion_tables::{ASCII_TO_EBCDIC, EBCDIC_TO_ASCII};

/// The identity table with the given byte pairs replaced.
const fn identity_with(pairs: &[(u8, u8)]) -> ConversionTable {
    let mut table = [0u8; 256];
    let mut index = 0;
    while index < 256 {
        table[index] = index as u8;
        index += 1;
    }
    let mut pair = 0;
    while pair < pairs.len() {
        table[pairs[pair].0 as usize] = pairs[pair].1;
        pair += 1;
    }
    table
}

/// Each byte value plus one, wrapping.
const fn plus_one() -> ConversionTable {
    let mut table = [0u8; 256];
    let mut index = 0;
    while index < 256 {
        table[index] = (index as u8).wrapping_add(1);
        index += 1;
    }
    table
}

/// Swaps newline with '|' and space with '.'.
static SWAP: ConversionTable = identity_with(&[(b'\n', b'|'), (b'|', b'\n'), (b' ', b'.'), (b'.', b' ')]);
/// Each byte value plus one, wrapping: 0x09 becomes a newline and 0x1f a space.
static PLUS_ONE: ConversionTable = plus_one();

fn table_name(table: &ConversionTable) -> &'static str {
    if *table == SWAP {
        "SWAP (newline and '|' swapped, space and '.' swapped)"
    } else if *table == PLUS_ONE {
        "PLUS_ONE (each byte plus one, wrapping)"
    } else if *table == ASCII_TO_EBCDIC {
        "ASCII_TO_EBCDIC"
    } else if *table == EBCDIC_TO_ASCII {
        "EBCDIC_TO_ASCII"
    } else {
        "another table"
    }
}

fn describe(mode: &ConversionMode) -> String {
    match mode {
        ConversionMode::ConvertOnly(table) => ::std::format!("ConvertOnly({})", table_name(table)),
        ConversionMode::BlockOnly(cbs, sync) => ::std::format!("BlockOnly(cbs {cbs}, sync {sync})"),
        ConversionMode::UnblockOnly(cbs) => ::std::format!("UnblockOnly(cbs {cbs})"),
        ConversionMode::BlockThenConvert(table, cbs, sync) =>
            ::std::format!("BlockThenConvert({}, cbs {cbs}, sync {sync})", table_name(table)),
        ConversionMode::ConvertThenBlock(table, cbs, sync) =>
            ::std::format!("ConvertThenBlock({}, cbs {cbs}, sync {sync})", table_name(table)),
        ConversionMode::UnblockThenConvert(table, cbs) =>
            ::std::format!("UnblockThenConvert({}, cbs {cbs})", table_name(table)),
        ConversionMode::ConvertThenUnblock(table, cbs) =>
            ::std::format!("ConvertThenUnblock({}, cbs {cbs})", table_name(table)),
    }
}

fn read_stat(reads_complete: u64, reads_partial: u64, records_truncated: u32, bytes_total: u64) -> ReadStat {
    ReadStat { reads_complete, reads_partial, records_truncated, bytes_total }
}

/// (reads_complete, reads_partial, records_truncated, bytes_total)
fn fields(stat: &ReadStat) -> (u64, u64, u32, u64) {
    (stat.reads_complete, stat.reads_partial, stat.records_truncated, stat.bytes_total)
}

/// The bytes escaped, or their length and escaped ends when longer than 64 bytes.
fn escaped(bytes: &[u8]) -> String {
    if bytes.len() <= 64 {
        return bytes.escape_ascii().to_string();
    }
    ::std::format!("<{} bytes: \"{}\" ... \"{}\">", bytes.len(), bytes[..24].escape_ascii(),
        bytes[bytes.len() - 24..].escape_ascii())
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    if actual == expected {
        return;
    }
    let index = actual.iter().zip(expected).position(|(a, e)| a != e).unwrap_or(actual.len().min(expected.len()));
    let start = index.saturating_sub(8);
    let around = |bytes: &[u8]| escaped(&bytes[start.min(bytes.len())..(index + 8).min(bytes.len())]);
    ::std::panic!("{label}: got \"{}\" ({} bytes), expected \"{}\" ({} bytes); first difference at byte {index}: \
        got \"{}\", expected \"{}\" from byte {start}",
        escaped(actual), actual.len(), escaped(expected), expected.len(), around(actual), around(expected));
}

/// Runs the helper on a copy of `before`; returns the bytes and the updated counters.
fn call(buf: &[u8], mode: &ConversionMode, before: ReadStat) -> (Vec<u8>, ReadStat) {
    let mut stat = before;
    let output = conv_block_unblock_helper(buf.to_vec(), mode, &mut stat);
    (output, stat)
}

/// Checks the returned bytes and that records_truncated alone changed, by `truncated`.
fn expect(buf: &[u8], mode: &ConversionMode, before: ReadStat, expected: &[u8], truncated: u32) {
    let (actual, after) = call(buf, mode, before);
    let label = ::std::format!("{} on \"{}\" with reads_partial {}", describe(mode), escaped(buf), before.reads_partial);
    assert_bytes(&actual, expected, &label);
    ::std::assert_eq!(fields(&after),
        (before.reads_complete, before.reads_partial, before.records_truncated + truncated, before.bytes_total),
        "{label}: (reads_complete, reads_partial, records_truncated, bytes_total)");
}

fn panic_text(payload: &(dyn Any + Send)) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        return (*text).to_string();
    }
    payload.downcast_ref::<String>().cloned().unwrap_or_else(|| String::from("<panic payload is not a string>"))
}
'''
CASES = {
    'convert_only_maps_every_byte_value_through_the_table': r'''
    expect(b"a \n\n  b", &ConversionMode::ConvertOnly(&SWAP), read_stat(0, 1, 0, 0), b"a.||..b", 0);
    expect(b"..||", &ConversionMode::ConvertOnly(&SWAP), read_stat(0, 0, 0, 0), b"  \n\n", 0);
    let all: Vec<u8> = (0..=255u8).collect();
    let shifted: Vec<u8> = (1..=255u8).chain([0]).collect();
    expect(&all, &ConversionMode::ConvertOnly(&PLUS_ONE), read_stat(3, 4, 5, 6), &shifted, 0);
    expect(&all, &ConversionMode::ConvertOnly(&ASCII_TO_EBCDIC), read_stat(0, 1, 0, 0), &ASCII_TO_EBCDIC, 0);
    expect(&all, &ConversionMode::ConvertOnly(&EBCDIC_TO_ASCII), read_stat(0, 1, 0, 0), &EBCDIC_TO_ASCII, 0);
    let reversed: Vec<u8> = (0..=255u8).rev().collect();
    let reversed_table: Vec<u8> = ASCII_TO_EBCDIC.iter().rev().copied().collect();
    expect(&reversed, &ConversionMode::ConvertOnly(&ASCII_TO_EBCDIC), read_stat(0, 0, 0, 0), &reversed_table, 0);
    ''',
    'block_then_convert_blocks_the_unconverted_bytes_and_converts_the_padding': r'''
    expect(b"ab|c\nd", &ConversionMode::BlockThenConvert(&SWAP, 4, false), read_stat(0, 0, 0, 0), b"ab\ncd...", 0);
    expect(b"a.\n.", &ConversionMode::BlockThenConvert(&SWAP, 3, false), read_stat(0, 0, 0, 0), b"a . ..", 0);
    expect(b"ab\n", &ConversionMode::BlockThenConvert(&SWAP, 3, false), read_stat(0, 0, 0, 0), b"ab.", 0);
    expect(b"ab\n...", &ConversionMode::BlockThenConvert(&SWAP, 3, false), read_stat(0, 0, 0, 0), b"ab.   ", 0);
    expect(b"ab\n  ", &ConversionMode::BlockThenConvert(&SWAP, 3, false), read_stat(0, 0, 0, 0), b"ab.", 0);
    expect(b"abc\x1f\n\x1f\x1f", &ConversionMode::BlockThenConvert(&PLUS_ONE, 3, false), read_stat(0, 0, 0, 0),
        b"bcd  !", 1);
    expect(b"Hello\nworld!\n", &ConversionMode::BlockThenConvert(&ASCII_TO_EBCDIC, 8, false), read_stat(0, 0, 0, 0),
        &[0xc8, 0x85, 0x93, 0x93, 0x96, 0x40, 0x40, 0x40, 0xa6, 0x96, 0x99, 0x93, 0x84, 0x5a, 0x40, 0x40], 0);
    ''',
    'convert_then_block_blocks_the_converted_bytes_and_pads_with_spaces': r'''
    expect(b"ab|c\nd", &ConversionMode::ConvertThenBlock(&SWAP, 4, false), read_stat(0, 0, 0, 0), b"ab  c|d ", 0);
    expect(b"ab|...", &ConversionMode::ConvertThenBlock(&SWAP, 3, false), read_stat(0, 0, 0, 0), b"ab ", 0);
    expect(b"ab|...", &ConversionMode::ConvertThenBlock(&SWAP, 3, true), read_stat(0, 1, 0, 0), b"ab    ", 0);
    expect(b"ab|  ", &ConversionMode::ConvertThenBlock(&SWAP, 3, false), read_stat(0, 0, 0, 0), b"ab .. ", 0);
    expect(b"ab\tcd", &ConversionMode::ConvertThenBlock(&PLUS_ONE, 3, false), read_stat(0, 0, 0, 0), b"bc de ", 0);
    expect(b"ab\ncd", &ConversionMode::ConvertThenBlock(&PLUS_ONE, 3, false), read_stat(0, 0, 0, 0), b"bc\x0b", 1);
    expect(&[0xc8, 0x85, 0x93, 0x93, 0x96, 0x25, 0xa6, 0x96, 0x99, 0x93, 0x84, 0x5a, 0x25],
        &ConversionMode::ConvertThenBlock(&EBCDIC_TO_ASCII, 8, false), read_stat(0, 0, 0, 0), b"Hello   world!  ", 0);
    ''',
    'block_only_and_unblock_only_apply_no_table': r'''
    expect(b"line1\nab\n\ncd", &ConversionMode::BlockOnly(4, false), read_stat(0, 0, 0, 0), b"lineab      cd  ", 1);
    expect(b"|.\n", &ConversionMode::BlockOnly(3, false), read_stat(0, 0, 0, 0), b"|. ", 0);
    expect(b"ab  cd  e", &ConversionMode::UnblockOnly(4), read_stat(0, 0, 0, 0), b"ab\ncd\ne\n", 0);
    expect(b"|.  \t   ", &ConversionMode::UnblockOnly(4), read_stat(0, 0, 0, 0), b"|.\n\t\n", 0);
    expect(&[0xc8, 0x40, 0x40, 0x20], &ConversionMode::UnblockOnly(4), read_stat(0, 0, 0, 0), &[0xc8, 0x40, 0x40, 0x0a], 0);
    ''',
    'unblock_then_convert_converts_the_appended_newlines': r'''
    expect(b"ab  cd  ", &ConversionMode::UnblockThenConvert(&SWAP, 4), read_stat(0, 0, 0, 0), b"ab|cd|", 0);
    expect(b"ab..", &ConversionMode::UnblockThenConvert(&SWAP, 4), read_stat(0, 0, 0, 0), b"ab  |", 0);
    expect(b"    ", &ConversionMode::UnblockThenConvert(&SWAP, 2), read_stat(0, 0, 0, 0), b"||", 0);
    expect(b"a|  ", &ConversionMode::UnblockThenConvert(&SWAP, 4), read_stat(0, 0, 0, 0), b"a\n|", 0);
    expect(b"ab  c", &ConversionMode::UnblockThenConvert(&PLUS_ONE, 4), read_stat(0, 0, 0, 0), b"bc\x0bd\x0b", 0);
    expect(b"Hello   world!  ", &ConversionMode::UnblockThenConvert(&ASCII_TO_EBCDIC, 8), read_stat(0, 0, 0, 0),
        &[0xc8, 0x85, 0x93, 0x93, 0x96, 0x25, 0xa6, 0x96, 0x99, 0x93, 0x84, 0x5a, 0x25], 0);
    expect(&[0xc8, 0x85, 0x93, 0x93, 0x96, 0x40, 0x40, 0x40], &ConversionMode::UnblockThenConvert(&EBCDIC_TO_ASCII, 8),
        read_stat(0, 0, 0, 0), b"Hello   \x8e", 0);
    ''',
    'convert_then_unblock_trims_converted_spaces_and_appends_newlines': r'''
    expect(b"ab..", &ConversionMode::ConvertThenUnblock(&SWAP, 4), read_stat(0, 0, 0, 0), b"ab\n", 0);
    expect(b"ab  ", &ConversionMode::ConvertThenUnblock(&SWAP, 4), read_stat(0, 0, 0, 0), b"ab..\n", 0);
    expect(b"a|..b\n..", &ConversionMode::ConvertThenUnblock(&SWAP, 4), read_stat(0, 0, 0, 0), b"a\n\nb|\n", 0);
    expect(b"ab\x1f\x1fc", &ConversionMode::ConvertThenUnblock(&PLUS_ONE, 4), read_stat(0, 0, 0, 0), b"bc\nd\n", 0);
    expect(&[0xc8, 0x85, 0x93, 0x93, 0x96, 0x40, 0x40, 0x40, 0xa6, 0x96, 0x99, 0x93, 0x84, 0x5a, 0x40, 0x40],
        &ConversionMode::ConvertThenUnblock(&EBCDIC_TO_ASCII, 8), read_stat(0, 0, 0, 0), b"Hello\nworld!\n", 0);
    expect(b"Hello   ", &ConversionMode::ConvertThenUnblock(&ASCII_TO_EBCDIC, 8), read_stat(0, 0, 0, 0),
        &[0xc8, 0x85, 0x93, 0x93, 0x96, 0x40, 0x40, 0x40, 0x0a], 0);
    ''',
    'final_padding_record_follows_sync_and_partial_reads_in_every_block_mode': r'''
    expect(b"a\n", &ConversionMode::BlockOnly(3, true), read_stat(0, 1, 0, 0), b"a     ", 0);
    expect(b"a\n", &ConversionMode::BlockOnly(3, true), read_stat(5, 0, 0, 5), b"a  ", 0);
    expect(b"a\n", &ConversionMode::BlockOnly(3, false), read_stat(0, 1, 0, 0), b"a  ", 0);
    expect(b"a\n", &ConversionMode::BlockThenConvert(&SWAP, 3, true), read_stat(0, 1, 0, 0), b"a.....", 0);
    expect(b"a\n", &ConversionMode::BlockThenConvert(&SWAP, 3, true), read_stat(5, 0, 0, 5), b"a..", 0);
    expect(b"a\n", &ConversionMode::BlockThenConvert(&SWAP, 3, false), read_stat(0, 1, 0, 0), b"a..", 0);
    expect(b"a|", &ConversionMode::ConvertThenBlock(&SWAP, 3, true), read_stat(0, 1, 0, 0), b"a     ", 0);
    expect(b"a|", &ConversionMode::ConvertThenBlock(&SWAP, 3, true), read_stat(5, 0, 0, 5), b"a  ", 0);
    expect(b"a|", &ConversionMode::ConvertThenBlock(&SWAP, 3, false), read_stat(0, 1, 0, 0), b"a  ", 0);
    for partial in [0x1_0000_0000u64, u64::MAX] {
        expect(b"a\n", &ConversionMode::BlockOnly(2, true), read_stat(0, partial, 0, 0), b"a   ", 0);
        expect(b"a\n", &ConversionMode::BlockThenConvert(&PLUS_ONE, 2, true), read_stat(0, partial, 0, 0), b"b!!!", 0);
        expect(b"a\t", &ConversionMode::ConvertThenBlock(&PLUS_ONE, 2, true), read_stat(0, partial, 0, 0), b"b   ", 0);
    }
    ''',
    'empty_input_in_every_mode': r'''
    expect(b"", &ConversionMode::ConvertOnly(&PLUS_ONE), read_stat(0, 1, 0, 0), b"", 0);
    expect(b"", &ConversionMode::BlockOnly(3, false), read_stat(0, 1, 0, 0), b"", 0);
    expect(b"", &ConversionMode::BlockOnly(3, true), read_stat(0, 1, 0, 0), b"   ", 0);
    expect(b"", &ConversionMode::BlockOnly(3, true), read_stat(0, 0, 0, 0), b"", 0);
    expect(b"", &ConversionMode::BlockThenConvert(&SWAP, 3, true), read_stat(0, 1, 0, 0), b"...", 0);
    expect(b"", &ConversionMode::BlockThenConvert(&SWAP, 3, false), read_stat(0, 1, 0, 0), b"", 0);
    expect(b"", &ConversionMode::ConvertThenBlock(&SWAP, 3, true), read_stat(0, 1, 0, 0), b"   ", 0);
    expect(b"", &ConversionMode::ConvertThenBlock(&PLUS_ONE, 3, false), read_stat(0, 1, 0, 0), b"", 0);
    expect(b"", &ConversionMode::UnblockOnly(3), read_stat(0, 1, 0, 0), b"", 0);
    expect(b"", &ConversionMode::UnblockThenConvert(&SWAP, 3), read_stat(0, 1, 0, 0), b"", 0);
    expect(b"", &ConversionMode::ConvertThenUnblock(&SWAP, 3), read_stat(0, 1, 0, 0), b"", 0);
    ''',
    'truncated_records_are_counted_only_in_block_modes': r'''
    expect(b"abc\ndef\ng", &ConversionMode::BlockOnly(2, false), read_stat(11, 0, 7, 99), b"abdeg ", 2);
    expect(b"abc\ndef\ng", &ConversionMode::BlockThenConvert(&PLUS_ONE, 2, false), read_stat(11, 0, 7, 99), b"bcefh!", 2);
    expect(b"abc\tdef\tg", &ConversionMode::ConvertThenBlock(&PLUS_ONE, 2, false), read_stat(11, 0, 7, 99), b"bcefh ", 2);
    expect(b"abc\ndef\ng", &ConversionMode::ConvertOnly(&PLUS_ONE), read_stat(11, 0, 7, 99), b"bcd\x0befg\x0bh", 0);
    expect(b"abc   def", &ConversionMode::UnblockOnly(2), read_stat(11, 0, 7, 99), b"ab\nc\n\nde\nf\n", 0);
    expect(b"abc   def", &ConversionMode::UnblockThenConvert(&PLUS_ONE, 2), read_stat(11, 0, 7, 99),
        b"bc\x0bd\x0b\x0bef\x0bg\x0b", 0);
    expect(b"abc\x1f\x1f\x1fdef", &ConversionMode::ConvertThenUnblock(&PLUS_ONE, 2), read_stat(11, 0, 7, 99),
        b"bc\nd\n\nef\ng\n", 0);
    let mut stat = read_stat(1, 2, 3, 4);
    let first = conv_block_unblock_helper(b"abcd\nefgh".to_vec(), &ConversionMode::BlockOnly(2, false), &mut stat);
    let second = conv_block_unblock_helper(b"ijkl".to_vec(), &ConversionMode::BlockThenConvert(&PLUS_ONE, 2, false), &mut stat);
    assert_bytes(&first, b"abef", "BlockOnly(cbs 2, sync false) on \"abcd\\nefgh\", first of two calls sharing one ReadStat");
    assert_bytes(&second, b"jk", "BlockThenConvert(PLUS_ONE, cbs 2, sync false) on \"ijkl\", second of two calls sharing one ReadStat");
    ::std::assert_eq!(fields(&stat), (1, 2, 6, 4),
        "after two calls sharing one ReadStat: (reads_complete, reads_partial, records_truncated, bytes_total)");
    ''',
    'zero_cbs_empties_block_modes_and_panics_in_unblock_modes': r'''
    expect(b"ab\ncd", &ConversionMode::BlockOnly(0, false), read_stat(0, 0, 0, 0), b"", 2);
    expect(b"ab\n", &ConversionMode::BlockThenConvert(&SWAP, 0, true), read_stat(0, 1, 0, 0), b"", 1);
    expect(b"a|b", &ConversionMode::ConvertThenBlock(&SWAP, 0, false), read_stat(0, 0, 0, 0), b"", 2);
    let modes = [
        ConversionMode::UnblockOnly(0),
        ConversionMode::UnblockThenConvert(&SWAP, 0),
        ConversionMode::ConvertThenUnblock(&SWAP, 0),
    ];
    for mode in &modes {
        for buf in [&b"ab"[..], &b""[..]] {
            let mut stat = read_stat(1, 2, 3, 4);
            let label = ::std::format!("{} on \"{}\"", describe(mode), escaped(buf));
            let result = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(
                || conv_block_unblock_helper(buf.to_vec(), mode, &mut stat)));
            match result {
                Ok(bytes) => ::std::panic!("{label}: returned \"{}\"", escaped(&bytes)),
                Err(payload) => ::std::assert_eq!(panic_text(&*payload), "chunk size must be non-zero",
                    "{label}: panic message"),
            }
            ::std::assert_eq!(fields(&stat), (1, 2, 3, 4),
                "{label}: (reads_complete, reads_partial, records_truncated, bytes_total) after the panic");
        }
    }
    ''',
    'long_inputs_in_every_mode': r'''
    expect(&b"abc\n".repeat(1000), &ConversionMode::BlockThenConvert(&PLUS_ONE, 5, false), read_stat(0, 0, 0, 0),
        &b"bcd!!".repeat(1000), 0);
    expect(&b"abc\t".repeat(1000), &ConversionMode::ConvertThenBlock(&PLUS_ONE, 5, false), read_stat(0, 0, 0, 0),
        &b"bcd  ".repeat(1000), 0);
    expect(&b"abcdef\n".repeat(1000), &ConversionMode::BlockOnly(3, false), read_stat(0, 0, 0, 0),
        &b"abc".repeat(1000), 1000);
    expect(&b"ab  ".repeat(1000), &ConversionMode::UnblockOnly(4), read_stat(0, 0, 0, 0), &b"ab\n".repeat(1000), 0);
    expect(&b"ab  ".repeat(1000), &ConversionMode::UnblockThenConvert(&PLUS_ONE, 4), read_stat(0, 0, 0, 0),
        &b"bc\x0b".repeat(1000), 0);
    expect(&b"ab\x1f\x1f".repeat(1000), &ConversionMode::ConvertThenUnblock(&PLUS_ONE, 4), read_stat(0, 0, 0, 0),
        &b"bc\n".repeat(1000), 0);
    let all: Vec<u8> = (0..=255u8).collect();
    let shifted: Vec<u8> = (1..=255u8).chain([0]).collect();
    expect(&all.repeat(256), &ConversionMode::ConvertOnly(&PLUS_ONE), read_stat(0, 0, 0, 0), &shifted.repeat(256), 0);
    ''',
}
