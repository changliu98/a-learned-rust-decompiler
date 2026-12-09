"""Supplemental cases for uu_dd::blocks::block."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/blocks.rs'
START = 429
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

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

fn shown(records: &[Vec<u8>]) -> String {
    let mut parts: Vec<String> = records.iter().take(6).map(|record| ::std::format!("\"{}\"", escaped(record))).collect();
    if records.len() > 6 {
        parts.push(::std::format!("... {} more", records.len() - 6));
    }
    ::std::format!("{} records [{}]", records.len(), parts.join(", "))
}

fn assert_records(actual: &[Vec<u8>], expected: &[Vec<u8>], label: &str) {
    if actual == expected {
        return;
    }
    let index = actual.iter().zip(expected).position(|(a, e)| a != e).unwrap_or(actual.len().min(expected.len()));
    let at = |records: &[Vec<u8>]| records.get(index)
        .map_or_else(|| String::from("no record"), |record| ::std::format!("\"{}\"", escaped(record)));
    ::std::panic!("{label}: got {}; expected {}; first difference at record {index}: got {}, expected {}",
        shown(actual), shown(expected), at(actual), at(expected));
}

/// Runs block on a copy of `before`; returns the records and the updated counters.
fn call(buf: &[u8], cbs: usize, sync: bool, before: ReadStat) -> (Vec<Vec<u8>>, ReadStat) {
    let mut stat = before;
    let records = block(buf, cbs, sync, &mut stat);
    (records, stat)
}

fn call_label(buf: &[u8], cbs: usize, sync: bool, before: &ReadStat) -> String {
    ::std::format!("block(\"{}\", cbs {cbs}, sync {sync}) with reads_partial {}", escaped(buf), before.reads_partial)
}

fn assert_counters(after: &ReadStat, before: &ReadStat, truncated: u32, label: &str) {
    ::std::assert_eq!(fields(after),
        (before.reads_complete, before.reads_partial, before.records_truncated + truncated, before.bytes_total),
        "{label}: (reads_complete, reads_partial, records_truncated, bytes_total)");
}

/// Checks the returned records and that records_truncated alone changed, by `truncated`.
fn expect(buf: &[u8], cbs: usize, sync: bool, before: ReadStat, expected: &[&[u8]], truncated: u32) {
    let (actual, after) = call(buf, cbs, sync, before);
    let label = call_label(buf, cbs, sync, &before);
    let expected: Vec<Vec<u8>> = expected.iter().map(|record| record.to_vec()).collect();
    assert_records(&actual, &expected, &label);
    assert_counters(&after, &before, truncated, &label);
}

/// `text` followed by spaces up to `cbs` bytes.
fn padded(text: &[u8], cbs: usize) -> Vec<u8> {
    let mut record = text.to_vec();
    record.resize(cbs, b' ');
    record
}
'''
CASES = {
    'sync_keeps_the_final_padding_record_for_any_nonzero_partial_count': r'''
    expect(b"ab\n", 3, true, read_stat(0, 1, 0, 0), &[b"ab ", b"   "], 0);
    for partial in [2u64, 255, 256, 0xffff_ffff, 0x1_0000_0000, 1 << 63, u64::MAX] {
        expect(b"ab\n", 3, true, read_stat(0, partial, 0, 0), &[b"ab ", b"   "], 0);
        expect(b"", 2, true, read_stat(9, partial, 4, 70), &[b"  "], 0);
        expect(b"x\n\n", 1, true, read_stat(0, partial, 0, 0), &[b"x", b" ", b" "], 0);
        expect(b"ab\ncd", 3, true, read_stat(0, partial, 0, 0), &[b"ab ", b"cd "], 0);
    }
    ''',
    'with_sync_and_no_partial_reads_the_final_padding_record_is_removed': r'''
    expect(b"ab\n", 3, true, read_stat(0, 0, 0, 0), &[b"ab "], 0);
    for (complete, total) in [(1u64, 3u64), (7, 99), (0x1_0000_0000, 1 << 40), (u64::MAX, u64::MAX)] {
        expect(b"ab\n", 3, true, read_stat(complete, 0, 0, total), &[b"ab "], 0);
        expect(b"", 2, true, read_stat(complete, 0, 0, total), &[], 0);
        expect(b"x\n\n", 1, true, read_stat(complete, 0, 0, total), &[b"x", b" "], 0);
    }
    ''',
    'without_sync_the_final_padding_record_is_removed_whatever_the_counters': r'''
    expect(b"ab\n", 3, false, read_stat(0, 1, 0, 0), &[b"ab "], 0);
    for partial in [0u64, 1, 0x1_0000_0000, u64::MAX] {
        expect(b"ab\n", 3, false, read_stat(5, partial, 2, 40), &[b"ab "], 0);
        expect(b"", 2, false, read_stat(5, partial, 2, 40), &[], 0);
        expect(b"\n", 2, false, read_stat(5, partial, 2, 40), &[b"  "], 0);
        expect(b"ab\ncd", 3, false, read_stat(5, partial, 2, 40), &[b"ab ", b"cd "], 0);
    }
    ''',
    'newline_only_buffers_give_one_record_per_newline_separated_piece': r'''
    expect(b"\n", 4, true, read_stat(0, 1, 0, 0), &[b"    ", b"    "], 0);
    expect(b"\n", 4, true, read_stat(0, 0, 0, 0), &[b"    "], 0);
    expect(b"\n\n", 3, false, read_stat(0, 0, 0, 0), &[b"   ", b"   "], 0);
    expect(b"\n\n\n", 1, false, read_stat(0, 0, 0, 0), &[b" ", b" ", b" "], 0);
    expect(b"\n\n\n", 1, true, read_stat(0, 3, 0, 0), &[b" ", b" ", b" ", b" "], 0);
    ''',
    'only_the_last_record_is_removed_and_only_when_it_is_all_spaces': r'''
    expect(b"a\n\n", 2, false, read_stat(0, 0, 0, 0), &[b"a ", b"  "], 0);
    expect(b"\n\nb", 2, false, read_stat(0, 0, 0, 0), &[b"  ", b"  ", b"b "], 0);
    expect(b"a\n\n\nb", 2, false, read_stat(0, 0, 0, 0), &[b"a ", b"  ", b"  ", b"b "], 0);
    expect(b"a\n  \nb", 2, false, read_stat(0, 0, 0, 0), &[b"a ", b"  ", b"b "], 0);
    expect(b"a\n  ", 2, false, read_stat(0, 0, 0, 0), &[b"a "], 0);
    expect(b"a\n ", 2, false, read_stat(0, 0, 0, 0), &[b"a "], 0);
    expect(b"a\n  ", 2, true, read_stat(0, 1, 0, 0), &[b"a ", b"  "], 0);
    expect(b"a\n x", 2, false, read_stat(0, 0, 0, 0), &[b"a ", b" x"], 0);
    expect(b"a\nx ", 2, false, read_stat(0, 0, 0, 0), &[b"a ", b"x "], 0);
    expect(b"   ", 3, false, read_stat(0, 0, 0, 0), &[], 0);
    expect(b"  ", 5, false, read_stat(0, 0, 0, 0), &[], 0);
    expect(b"  ", 5, true, read_stat(0, 2, 0, 0), &[b"     "], 0);
    ''',
    'a_final_record_is_judged_after_truncation': r'''
    expect(b"ab\n   x", 3, false, read_stat(0, 0, 0, 0), &[b"ab "], 1);
    expect(b"ab\n     ", 3, false, read_stat(0, 0, 0, 0), &[b"ab "], 1);
    expect(b"    xyz", 3, false, read_stat(0, 0, 0, 0), &[], 1);
    expect(b"    xyz", 3, true, read_stat(0, 1, 0, 0), &[b"   "], 1);
    expect(b"    xyz", 3, true, read_stat(0, 0, 0, 0), &[], 1);
    expect(b"ab\nx    ", 3, false, read_stat(0, 0, 0, 0), &[b"ab ", b"x  "], 1);
    expect(b"   x\nab", 3, false, read_stat(0, 0, 0, 0), &[b"   ", b"ab "], 1);
    expect(b"ab\n   x\n", 3, false, read_stat(0, 0, 0, 0), &[b"ab ", b"   "], 1);
    ''',
    'only_the_newline_byte_splits_and_only_the_space_byte_pads': r'''
    expect(b"\x00\t\x0b\x0c\r\x8a\xff\x7f\n\r\n\xa0\n\t\n\x00", 8, false, read_stat(0, 0, 0, 0),
        &[b"\x00\t\x0b\x0c\r\x8a\xff\x7f", b"\r       ", b"\xa0       ", b"\t       ", b"\x00       "], 0);
    expect(b"a\n\t", 2, false, read_stat(0, 0, 0, 0), &[b"a ", b"\t "], 0);
    expect(b"a\n\xa0", 2, false, read_stat(0, 0, 0, 0), &[b"a ", b"\xa0 "], 0);
    expect(b"a\n\x00\x00", 2, false, read_stat(0, 0, 0, 0), &[b"a ", b"\x00\x00"], 0);
    expect(b"a\r\n", 2, false, read_stat(0, 0, 0, 0), &[b"a\r"], 0);
    expect(b"\x8a\x8a\n\x8a", 2, false, read_stat(0, 0, 0, 0), &[b"\x8a\x8a", b"\x8a "], 0);
    expect(b"_\n_", 2, false, read_stat(0, 0, 0, 0), &[b"_ ", b"_ "], 0);
    ''',
    'each_record_longer_than_cbs_counts_once': r'''
    expect(b"abc\ndef\nghi", 3, false, read_stat(0, 0, 0, 0), &[b"abc", b"def", b"ghi"], 0);
    expect(b"abcd\nefg\nhijkl\n", 3, false, read_stat(0, 0, 0, 0), &[b"abc", b"efg", b"hij"], 2);
    expect(b"abcdefghijklmnop", 3, false, read_stat(0, 0, 0, 0), &[b"abc"], 1);
    expect(b"ab\nabcdefgh\nabc\nabcd", 4, false, read_stat(0, 0, 0, 0), &[b"ab  ", b"abcd", b"abc ", b"abcd"], 1);
    expect(b"abcd\n\nefgh\n\nijkl", 2, true, read_stat(0, 1, 0, 0), &[b"ab", b"  ", b"ef", b"  ", b"ij"], 3);
    ''',
    'the_truncation_counter_adds_to_its_previous_value': r'''
    expect(b"abcd\nefgh\nijkl", 2, false, read_stat(0, 0, 0xffff_fffc, 0), &[b"ab", b"ef", b"ij"], 3);
    expect(b"abc", 2, false, read_stat(0, 0, 255, 0), &[b"ab"], 1);
    expect(b"abc", 2, false, read_stat(0, 0, 0xffff, 0), &[b"ab"], 1);
    expect(b"abc\nabc", 2, false, read_stat(u64::MAX, u64::MAX, 41, u64::MAX), &[b"ab", b"ab"], 2);
    let mut stat = read_stat(1, 2, 3, 4);
    let first = block(b"abcd\nefgh", 2, false, &mut stat);
    let second = block(b"ijkl\nmn", 2, false, &mut stat);
    let third = block(b"op\n", 2, false, &mut stat);
    assert_records(&first, &[b"ab".to_vec(), b"ef".to_vec()], "block(\"abcd\\nefgh\", cbs 2), first of three calls sharing one ReadStat");
    assert_records(&second, &[b"ij".to_vec(), b"mn".to_vec()], "block(\"ijkl\\nmn\", cbs 2), second of three calls sharing one ReadStat");
    assert_records(&third, &[b"op".to_vec()], "block(\"op\\n\", cbs 2), third of three calls sharing one ReadStat");
    ::std::assert_eq!(fields(&stat), (1, 2, 6, 4),
        "after three calls sharing one ReadStat: (reads_complete, reads_partial, records_truncated, bytes_total)");
    ''',
    'zero_cbs_gives_empty_records': r'''
    expect(b"ab\n\ncd", 0, false, read_stat(0, 0, 0, 0), &[b"", b""], 2);
    expect(b"ab\n\ncd", 0, true, read_stat(0, 1, 0, 0), &[b"", b"", b""], 2);
    expect(b"", 0, false, read_stat(0, 0, 0, 0), &[], 0);
    expect(b"", 0, true, read_stat(0, 1, 0, 0), &[b""], 0);
    expect(b"x", 0, false, read_stat(0, 0, 0, 0), &[], 1);
    expect(b"\n", 0, true, read_stat(0, 0, 0, 0), &[b""], 0);
    expect(b" \n ", 0, false, read_stat(0, 0, 0, 0), &[b""], 2);
    ''',
    'cbs_one_keeps_the_first_byte_of_each_record': r'''
    expect(b"abc\n\nd\n e", 1, false, read_stat(0, 0, 0, 0), &[b"a", b" ", b"d"], 2);
    expect(b"abc\n\nd\ne ", 1, false, read_stat(0, 0, 0, 0), &[b"a", b" ", b"d", b"e"], 2);
    expect(b"abc\n\nd\n e", 1, true, read_stat(0, 1, 0, 0), &[b"a", b" ", b"d", b" "], 2);
    ''',
    'wide_cbs_pads_every_record_to_full_width': r'''
    expect(b"a\nbc\n", 4096, false, read_stat(0, 0, 0, 0), &[&padded(b"a", 4096)[..], &padded(b"bc", 4096)[..]], 0);
    let long = b"x".repeat(4097);
    let mut input = long.clone();
    input.push(b'\n');
    input.extend_from_slice(&b"y".repeat(4096));
    expect(&input, 4096, false, read_stat(0, 0, 0, 0), &[&long[..4096], &b"y".repeat(4096)[..]], 1);
    expect(b"\n", 4096, true, read_stat(0, 1, 0, 0), &[&padded(b"", 4096)[..], &padded(b"", 4096)[..]], 0);
    ''',
    'many_records_are_blocked_in_order': r'''
    expect(&b"abcdef\n".repeat(1000), 4, false, read_stat(0, 0, 0, 0), &[&b"abcd"[..]; 1000], 1000);
    let mut numbered = Vec::new();
    for index in 0..1200 {
        numbered.extend_from_slice(::std::format!("r{index}\n").as_bytes());
    }
    let (actual, after) = call(&numbered, 5, false, read_stat(0, 0, 0, 0));
    let expected: Vec<Vec<u8>> = (0..1200).map(|index| ::std::format!("{:<5}", ::std::format!("r{index}")).into_bytes()).collect();
    assert_records(&actual, &expected, "block of the 1200 records r0 to r1199, each newline-terminated, cbs 5, sync false");
    assert_counters(&after, &read_stat(0, 0, 0, 0), 0, "block of the 1200 records r0 to r1199");
    ''',
}
