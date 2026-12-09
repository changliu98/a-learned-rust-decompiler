"""Supplemental cases for <uu_dd::progress::WriteStat as Add>::add."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 14036
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const OVERFLOW: &str = "attempt to add with overflow";

fn stat(complete: u64, partial: u64, bytes: u128) -> WriteStat {
    WriteStat { writes_complete: complete, writes_partial: partial, bytes_total: bytes }
}

/// (writes_complete, writes_partial, bytes_total)
fn counts(stat: &WriteStat) -> (u64, u64, u128) {
    (stat.writes_complete, stat.writes_partial, stat.bytes_total)
}

fn sum(lhs: WriteStat, rhs: WriteStat) -> WriteStat {
    <WriteStat as ::std::ops::Add>::add(lhs, rhs)
}

fn panic_text(payload: &(dyn ::std::any::Any + Send)) -> String {
    match payload.downcast_ref::<&str>() {
        Some(text) => (*text).to_string(),
        None => payload.downcast_ref::<String>().cloned().unwrap_or_else(|| "<non-text panic payload>".to_string()),
    }
}

/// The fields of `lhs + rhs`, or the panic message when the addition panics.
fn sum_caught(lhs: WriteStat, rhs: WriteStat) -> Result<(u64, u64, u128), String> {
    ::std::panic::catch_unwind(move || counts(&sum(lhs, rhs))).map_err(|payload| panic_text(&*payload))
}

/// One `+` whose sum exceeds a field's range. With overflow checks (O0) the original panics;
/// without them (O1-O3) every field wraps.
fn assert_overflow(lhs: WriteStat, rhs: WriteStat, wrapped: (u64, u64, u128), label: &str) {
    let outcome = sum_caught(lhs, rhs);
    if ::std::cfg!(debug_assertions) {
        ::std::assert_eq!(outcome, Err(OVERFLOW.to_string()), "{label}: outcome with overflow checks");
    } else {
        ::std::assert_eq!(outcome, Ok(wrapped), "{label}: outcome without overflow checks");
    }
}
'''
CASES = {
    'each_field_receives_its_own_sum_in_either_order': r'''
    let lhs = stat(0x0123_4567_89ab_cdef, 0x0fed_cba9_8765_4321, 0x0011_2233_4455_6677_8899_aabb_ccdd_eeff);
    let rhs = stat(0x1000_0000_0000_0001, 0x0000_0001_0000_0010, 0x1000_0000_0000_0000_0000_0000_0000_0001);
    let forward = sum(lhs, rhs);
    let backward = sum(rhs, lhs);
    let expected: (u64, u64, u128) = (0x1123_4567_89ab_cdf0, 0x0fed_cbaa_8765_4331, 0x1011_2233_4455_6677_8899_aabb_ccdd_ef00);
    ::std::assert_eq!(counts(&forward), expected, "lhs + rhs");
    ::std::assert_eq!(counts(&backward), expected, "rhs + lhs");
    ::std::assert_eq!(counts(&lhs), (0x0123_4567_89ab_cdef, 0x0fed_cba9_8765_4321, 0x0011_2233_4455_6677_8899_aabb_ccdd_eeff),
        "lhs after the additions");
    ::std::assert_eq!(counts(&rhs), (0x1000_0000_0000_0001, 0x0000_0001_0000_0010, 0x1000_0000_0000_0000_0000_0000_0000_0001),
        "rhs after the additions");
    ''',
    'each_field_of_an_operand_reaches_only_its_own_field': r'''
    let base = stat(1000, 2000, 3000);
    let results = [sum(base, stat(7, 0, 0)), sum(base, stat(0, 7, 0)), sum(base, stat(0, 0, 7)), sum(stat(0, 7, 0), base)];
    ::std::assert_eq!(results.map(|total| counts(&total)),
        [(1007, 2000, 3000), (1000, 2007, 3000), (1000, 2000, 3007), (1000, 2007, 3000)],
        "(1000, 2000, 3000) + (7, 0, 0), + (0, 7, 0), + (0, 0, 7); (0, 7, 0) + (1000, 2000, 3000)");
    ''',
    'default_on_the_left_returns_the_right_operand': r'''
    let total = sum(WriteStat::default(), stat(u64::MAX, 1, u128::MAX));
    ::std::assert_eq!(counts(&total), (u64::MAX, 1, u128::MAX), "default + (u64::MAX, 1, u128::MAX)");
    ''',
    'bytes_total_carries_from_the_low_into_the_high_64_bits': r'''
    let results = [
        sum(stat(0, 0, u128::from(u64::MAX)), stat(0, 0, 1)),
        sum(stat(0, 0, 0x0000_0000_0000_0001_ffff_ffff_ffff_ffff), stat(0, 0, 1)),
        sum(stat(0, 0, 0x0123_4567_89ab_cdef_ffff_ffff_ffff_ffff), stat(0, 0, 0x0000_0000_0000_0001_0000_0000_0000_0001)),
    ];
    ::std::assert_eq!(results.map(|total| total.bytes_total),
        [1u128 << 64, 2u128 << 64, 0x0123_4567_89ab_cdf1_0000_0000_0000_0000],
        "bytes_total of (2^64 - 1) + 1, (2^65 - 1) + 1, 0x0123456789abcdef_ffffffffffffffff + 0x1_0000000000000001");
    ::std::assert_eq!(results.map(|total| (total.writes_complete, total.writes_partial)), [(0, 0); 3], "record counts");
    ''',
    'sums_reach_each_field_maximum_without_overflow': r'''
    let total = sum(stat(u64::MAX - 9, 1, u128::MAX - 12_345), stat(9, u64::MAX - 1, 12_345));
    ::std::assert_eq!(counts(&total), (u64::MAX, u64::MAX, u128::MAX),
        "(u64::MAX - 9, 1, u128::MAX - 12345) + (9, u64::MAX - 1, 12345)");
    ''',
    'counts_carry_across_32_bit_and_sign_bit_boundaries': r'''
    let total = sum(stat(0xffff_ffff, 0x7fff_ffff_ffff_ffff, (1u128 << 127) - 1), stat(1, 1, 1));
    ::std::assert_eq!(counts(&total), (0x1_0000_0000, 0x8000_0000_0000_0000, 1u128 << 127),
        "(2^32 - 1, 2^63 - 1, 2^127 - 1) + (1, 1, 1)");
    ''',
    'folding_many_writes': r'''
    let total = (0..1000u64).fold(WriteStat::default(), |total, i| sum(total, stat(1, i % 2, 512 + u128::from(i))));
    ::std::assert_eq!(counts(&total), (1000, 500, 1_011_500), "sum of (1, i % 2, 512 + i) for i in 0..1000");
    ''',
    'writes_complete_overflow': r'''
    assert_overflow(stat(u64::MAX, 5, 6), stat(2, 10, 20), (1, 15, 26), "(u64::MAX, 5, 6) + (2, 10, 20)");
    ''',
    'writes_partial_overflow': r'''
    assert_overflow(stat(5, u64::MAX - 2, 6), stat(10, 4, 20), (15, 1, 26), "(5, u64::MAX - 2, 6) + (10, 4, 20)");
    ''',
    'bytes_total_overflow': r'''
    assert_overflow(stat(5, 6, u128::MAX), stat(10, 20, 3), (15, 26, 2), "(5, 6, u128::MAX) + (10, 20, 3)");
    assert_overflow(stat(0, 0, 1u128 << 127), stat(0, 0, 1u128 << 127), (0, 0, 0), "(0, 0, 2^127) + (0, 0, 2^127)");
    ''',
    'every_field_overflowing_at_once': r'''
    assert_overflow(stat(u64::MAX, u64::MAX, u128::MAX), stat(1, 1, 1), (0, 0, 0),
        "(u64::MAX, u64::MAX, u128::MAX) + (1, 1, 1)");
    ''',
}
