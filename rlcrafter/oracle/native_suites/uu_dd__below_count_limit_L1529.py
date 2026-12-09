"""Supplemental cases for uu_dd::below_count_limit."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 54222
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

fn stat(complete: u64, partial: u64, truncated: u32, bytes: u64) -> ReadStat {
    ReadStat {
        reads_complete: complete,
        reads_partial: partial,
        records_truncated: truncated,
        bytes_total: bytes,
    }
}

/// What `below_count_limit` did: "returned BOOL" or "panicked: MESSAGE".
fn outcome(count: Option<Num>, rstat: &ReadStat) -> String {
    match ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| below_count_limit(count, rstat))) {
        Ok(below) => ::std::format!("returned {below}"),
        Err(payload) => match payload.downcast::<String>() {
            Ok(text) => ::std::format!("panicked: {text}"),
            Err(payload) => match payload.downcast::<&'static str>() {
                Ok(text) => ::std::format!("panicked: {text}"),
                Err(_) => String::from("panicked with a payload that is not text"),
            },
        },
    }
}
'''
CASES = {
    'no_limit_is_below_for_any_progress': r'''
    ::std::assert!(below_count_limit(None, &stat(u64::MAX, u64::MAX, u32::MAX, u64::MAX)),
        "None after u64::MAX complete reads, u64::MAX partial reads, u32::MAX truncated records and u64::MAX bytes");
    for (complete, partial, truncated, bytes) in [
        (0, 0, 0, 0), (1, 0, 0, 512), (0, 1, 0, 1), (3, 4, 1, 99), (u64::MAX, 1, 0, 0),
        (1, u64::MAX, 7, 1), (1 << 63, 1 << 63, 0, 1 << 63), (0, 0, u32::MAX, u64::MAX),
    ] {
        ::std::assert!(below_count_limit(None, &stat(complete, partial, truncated, bytes)),
            "None after {complete} complete reads, {partial} partial reads, {truncated} truncated records and {bytes} bytes");
    }
    ''',
    'block_limits_compare_complete_plus_partial_reads': r'''
    ::std::assert!(!below_count_limit(Some(Num::Blocks(5)), &stat(2, 3, 0, 0)), "Blocks(5) after 2 complete and 3 partial reads");
    for complete in 0..=6 {
        for partial in 0..=6 {
            for limit in 0..=14 {
                ::std::assert_eq!(below_count_limit(Some(Num::Blocks(limit)), &stat(complete, partial, 0, 0)),
                    complete + partial < limit, "Blocks({limit}) after {complete} complete and {partial} partial reads");
            }
        }
    }
    ''',
    'block_limits_ignore_bytes_and_truncated_records': r'''
    ::std::assert!(below_count_limit(Some(Num::Blocks(3)), &stat(1, 1, u32::MAX, u64::MAX)),
        "Blocks(3) after 1 complete read, 1 partial read, u32::MAX truncated records and u64::MAX bytes");
    for bytes in [0, 1, 2, 3, 4, 512, 1 << 63, u64::MAX] {
        for truncated in [0, 1, u32::MAX] {
            for (complete, partial, below) in [(1, 1, true), (0, 2, true), (2, 0, true), (0, 0, true),
                                               (2, 1, false), (0, 3, false), (3, 0, false), (4, 4, false)] {
                ::std::assert_eq!(below_count_limit(Some(Num::Blocks(3)), &stat(complete, partial, truncated, bytes)), below,
                    "Blocks(3) after {complete} complete reads, {partial} partial reads, {truncated} truncated records and {bytes} bytes");
            }
        }
    }
    ''',
    'byte_limits_compare_the_bytes_read': r'''
    ::std::assert!(!below_count_limit(Some(Num::Bytes(512)), &stat(0, 0, 0, 512)), "Bytes(512) after 512 bytes");
    for bytes in 0..=40 {
        for limit in 0..=40 {
            ::std::assert_eq!(below_count_limit(Some(Num::Bytes(limit)), &stat(0, 0, 0, bytes)), bytes < limit,
                "Bytes({limit}) after {bytes} bytes");
        }
    }
    ''',
    'byte_limits_ignore_read_counts_and_truncated_records': r'''
    ::std::assert!(below_count_limit(Some(Num::Bytes(10)), &stat(u64::MAX, u64::MAX, u32::MAX, 9)),
        "Bytes(10) after u64::MAX complete reads, u64::MAX partial reads, u32::MAX truncated records and 9 bytes");
    for (complete, partial) in [(0, 0), (100, 0), (0, 100), (u64::MAX, 0), (0, u64::MAX), (u64::MAX, u64::MAX), (1 << 63, 1 << 63)] {
        for truncated in [0, u32::MAX] {
            for (bytes, below) in [(0, true), (9, true), (10, false), (11, false), (u64::MAX, false)] {
                ::std::assert_eq!(below_count_limit(Some(Num::Bytes(10)), &stat(complete, partial, truncated, bytes)), below,
                    "Bytes(10) after {complete} complete reads, {partial} partial reads, {truncated} truncated records and {bytes} bytes");
            }
        }
    }
    ''',
    'zero_limits_are_never_below': r'''
    ::std::assert!(!below_count_limit(Some(Num::Blocks(0)), &stat(0, 0, 0, 0)), "Blocks(0) before any read");
    for (complete, partial, truncated, bytes) in [
        (0, 0, 0, 0), (0, 0, u32::MAX, u64::MAX), (1, 0, 0, 1), (0, 1, 0, 0), (5, 5, 3, 5000),
        (u64::MAX, 0, 0, u64::MAX), (0, u64::MAX, u32::MAX, 0),
    ] {
        let rstat = stat(complete, partial, truncated, bytes);
        let label = ::std::format!("after {complete} complete reads, {partial} partial reads, {truncated} truncated records and {bytes} bytes");
        ::std::assert!(!below_count_limit(Some(Num::Blocks(0)), &rstat), "Blocks(0) {label}");
        ::std::assert!(!below_count_limit(Some(Num::Bytes(0)), &rstat), "Bytes(0) {label}");
    }
    ''',
    'limits_beyond_i64_max_compare_as_unsigned': r'''
    const HIGH: u64 = 1 << 63;
    ::std::assert!(!below_count_limit(Some(Num::Bytes(1)), &stat(0, 0, 0, HIGH)), "Bytes(1) after 2^63 bytes");
    for (count, complete, partial, bytes, below) in [
        (Num::Bytes(HIGH), 0, 0, 1, true),
        (Num::Bytes(HIGH), 0, 0, HIGH - 1, true),
        (Num::Bytes(HIGH), 0, 0, HIGH, false),
        (Num::Bytes(HIGH + 1), 0, 0, HIGH, true),
        (Num::Bytes(u64::MAX), 0, 0, u64::MAX - 1, true),
        (Num::Bytes(u64::MAX), 0, 0, u64::MAX, false),
        (Num::Bytes(1), 0, 0, u64::MAX, false),
        (Num::Blocks(1), HIGH, 0, 0, false),
        (Num::Blocks(1), 0, HIGH, 0, false),
        (Num::Blocks(HIGH), 1, 0, 0, true),
        (Num::Blocks(HIGH), HIGH / 2, HIGH / 2, 0, false),
        (Num::Blocks(HIGH + 1), HIGH / 2, HIGH / 2, 0, true),
        (Num::Blocks(u64::MAX), u64::MAX - 5, 5, 0, false),
        (Num::Blocks(u64::MAX), u64::MAX - 5, 4, 0, true),
        (Num::Blocks(u64::MAX), 0, u64::MAX - 1, 0, true),
        (Num::Blocks(u64::MAX), HIGH, HIGH - 1, 0, false),
        (Num::Blocks(2), u64::MAX, 0, 0, false),
    ] {
        ::std::assert_eq!(below_count_limit(Some(count), &stat(complete, partial, 0, bytes)), below,
            "{count:?} after {complete} complete reads, {partial} partial reads and {bytes} bytes");
    }
    ''',
    'the_limit_unit_selects_the_counter': r'''
    let one_block = stat(1, 0, 0, 512);
    ::std::assert!(below_count_limit(Some(Num::Blocks(2)), &one_block), "Blocks(2) after 1 complete read of 512 bytes");
    for (count, below) in [(Num::Bytes(2), false), (Num::Blocks(512), true), (Num::Bytes(512), false),
                           (Num::Bytes(513), true), (Num::Blocks(1), false), (Num::Bytes(1), false)] {
        ::std::assert_eq!(below_count_limit(Some(count), &one_block), below, "{count:?} after 1 complete read of 512 bytes");
    }
    let partial_reads = stat(0, 3, 2, 2);
    for (count, below) in [(Num::Blocks(3), false), (Num::Bytes(3), true), (Num::Blocks(4), true), (Num::Bytes(2), false)] {
        ::std::assert_eq!(below_count_limit(Some(count), &partial_reads), below,
            "{count:?} after 3 partial reads of 2 bytes in total with 2 truncated records");
    }
    ''',
    'block_read_sums_that_overflow': r'''
    let first = outcome(Some(Num::Blocks(1)), &stat(u64::MAX, 1, 0, 0));
    let debug = ::std::cfg!(debug_assertions);
    let expected = |wrapped: bool| if debug {
        String::from("panicked: attempt to add with overflow")
    } else {
        ::std::format!("returned {wrapped}")
    };
    ::std::assert_eq!(first, expected(true), "Blocks(1) after u64::MAX complete reads and 1 partial read, debug assertions {debug}");
    for (limit, complete, partial, wrapped) in [
        (0, u64::MAX, 1, false),
        (5, u64::MAX, 6, false),
        (6, u64::MAX, 6, true),
        (u64::MAX, u64::MAX, u64::MAX, true),
        (u64::MAX - 1, u64::MAX, u64::MAX, false),
        (1, 1 << 63, 1 << 63, true),
        (1, 1, u64::MAX, true),
    ] {
        ::std::assert_eq!(outcome(Some(Num::Blocks(limit)), &stat(complete, partial, 0, 0)), expected(wrapped),
            "Blocks({limit}) after {complete} complete reads and {partial} partial reads, debug assertions {debug}");
    }
    ''',
}
