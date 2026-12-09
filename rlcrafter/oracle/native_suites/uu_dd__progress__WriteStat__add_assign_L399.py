"""Supplemental cases for <uu_dd::progress::WriteStat as AddAssign>::add_assign."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 13590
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

fn add_into(total: &mut WriteStat, other: WriteStat) {
    ::std::ops::AddAssign::add_assign(total, other);
}

fn panic_text(payload: &(dyn ::std::any::Any + Send)) -> String {
    match payload.downcast_ref::<&str>() {
        Some(text) => (*text).to_string(),
        None => payload.downcast_ref::<String>().cloned().unwrap_or_else(|| "<non-text panic payload>".to_string()),
    }
}

/// `start += other` on a copy of `start`: the panic message, if any, and the fields afterwards.
fn add_caught(start: WriteStat, other: WriteStat) -> (Option<String>, (u64, u64, u128)) {
    let mut total = start;
    let outcome = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| add_into(&mut total, other)));
    (outcome.err().map(|payload| panic_text(&*payload)), counts(&total))
}

/// One `+=` whose sum exceeds a field's range. With overflow checks (O0) the original panics
/// before it assigns any field; without them (O1-O3) every field wraps.
fn assert_overflow(start: WriteStat, other: WriteStat, wrapped: (u64, u64, u128), label: &str) {
    let (panic, after) = add_caught(start, other);
    if ::std::cfg!(debug_assertions) {
        ::std::assert_eq!(panic.as_deref(), Some(OVERFLOW), "{label}: panic with overflow checks");
        ::std::assert_eq!(after, counts(&start), "{label}: fields after the panic");
    } else {
        ::std::assert_eq!(panic, None, "{label}: panic without overflow checks");
        ::std::assert_eq!(after, wrapped, "{label}: fields without overflow checks");
    }
}
'''
CASES = {
    'each_field_receives_its_own_sum': r'''
    let mut total = stat(0x0123_4567_89ab_cdef, 0x0fed_cba9_8765_4321, 0x0011_2233_4455_6677_8899_aabb_ccdd_eeff);
    add_into(&mut total, stat(0x1000_0000_0000_0001, 0x0000_0001_0000_0010, 0x1000_0000_0000_0000_0000_0000_0000_0001));
    ::std::assert_eq!(counts(&total), (0x1123_4567_89ab_cdf0, 0x0fed_cbaa_8765_4331, 0x1011_2233_4455_6677_8899_aabb_ccdd_ef00),
        "fields after the first +=");
    add_into(&mut total, stat(0, 0x10, 0x100));
    ::std::assert_eq!(counts(&total), (0x1123_4567_89ab_cdf0, 0x0fed_cbaa_8765_4341, 0x1011_2233_4455_6677_8899_aabb_ccdd_f000),
        "fields after += (0, 0x10, 0x100)");
    ''',
    'each_field_of_the_addend_reaches_only_its_own_field': r'''
    let mut totals = [stat(1000, 2000, 3000); 3];
    add_into(&mut totals[0], stat(7, 0, 0));
    add_into(&mut totals[1], stat(0, 7, 0));
    add_into(&mut totals[2], stat(0, 0, 7));
    ::std::assert_eq!(counts(&totals[0]), (1007, 2000, 3000), "(1000, 2000, 3000) += (7, 0, 0)");
    ::std::assert_eq!(counts(&totals[1]), (1000, 2007, 3000), "(1000, 2000, 3000) += (0, 7, 0)");
    ::std::assert_eq!(counts(&totals[2]), (1000, 2000, 3007), "(1000, 2000, 3000) += (0, 0, 7)");
    ''',
    'adding_into_a_default_counter_copies_every_field': r'''
    let mut total = WriteStat::default();
    add_into(&mut total, stat(u64::MAX, 1, u128::MAX));
    ::std::assert_eq!(counts(&total), (u64::MAX, 1, u128::MAX), "default += (u64::MAX, 1, u128::MAX)");
    ''',
    'bytes_total_carries_from_the_low_into_the_high_64_bits': r'''
    let mut low = stat(3, 4, u128::from(u64::MAX));
    add_into(&mut low, stat(0, 0, 1));
    ::std::assert_eq!(counts(&low), (3, 4, 1u128 << 64), "(3, 4, 2^64 - 1) += (0, 0, 1)");
    let mut mixed = stat(0, 0, 0x0123_4567_89ab_cdef_ffff_ffff_ffff_ffff);
    add_into(&mut mixed, stat(0, 0, 0x0000_0000_0000_0001_0000_0000_0000_0001));
    ::std::assert_eq!(counts(&mixed), (0, 0, 0x0123_4567_89ab_cdf1_0000_0000_0000_0000),
        "(0, 0, 0x0123456789abcdef_ffffffffffffffff) += (0, 0, 0x1_0000000000000001)");
    ''',
    'sums_reach_each_field_maximum_without_overflow': r'''
    let mut total = stat(u64::MAX - 9, 1, u128::MAX - 12_345);
    add_into(&mut total, stat(9, u64::MAX - 1, 12_345));
    ::std::assert_eq!(counts(&total), (u64::MAX, u64::MAX, u128::MAX),
        "(u64::MAX - 9, 1, u128::MAX - 12345) += (9, u64::MAX - 1, 12345)");
    ''',
    'counts_carry_across_32_bit_and_sign_bit_boundaries': r'''
    let mut total = stat(0xffff_ffff, 0x7fff_ffff_ffff_ffff, (1u128 << 127) - 1);
    add_into(&mut total, stat(1, 1, 1));
    ::std::assert_eq!(counts(&total), (0x1_0000_0000, 0x8000_0000_0000_0000, 1u128 << 127),
        "(2^32 - 1, 2^63 - 1, 2^127 - 1) += (1, 1, 1)");
    ''',
    'repeated_additions_accumulate': r'''
    let mut total = stat(5, 6, 1u128 << 70);
    for _ in 0..1000 {
        add_into(&mut total, stat(1, 2, 65_536));
    }
    ::std::assert_eq!(counts(&total), (1005, 2006, (1u128 << 70) + 65_536_000),
        "(5, 6, 2^70) after 1000 additions of (1, 2, 65536)");
    ''',
    'adding_a_copy_of_itself_doubles_every_field': r'''
    let mut total = stat(0x4000_0000_0000_0001, 21, 0x7fff_ffff_ffff_ffff_0000_0000_0000_0001);
    let copy = total;
    add_into(&mut total, copy);
    ::std::assert_eq!(counts(&total), (0x8000_0000_0000_0002, 42, 0xffff_ffff_ffff_fffe_0000_0000_0000_0002),
        "fields after x += x");
    ::std::assert_eq!(counts(&copy), (0x4000_0000_0000_0001, 21, 0x7fff_ffff_ffff_ffff_0000_0000_0000_0001),
        "the copied addend");
    ''',
    'only_the_addressed_array_element_changes': r'''
    let mut stats = [stat(1, 2, 3), stat(10, 20, 30), stat(100, 200, 300)];
    add_into(&mut stats[1], stat(5, 6, 1u128 << 100));
    ::std::assert_eq!([counts(&stats[0]), counts(&stats[1]), counts(&stats[2])],
        [(1, 2, 3), (15, 26, (1u128 << 100) + 30), (100, 200, 300)], "array after stats[1] += (5, 6, 2^100)");
    ''',
    'writes_complete_overflow': r'''
    assert_overflow(stat(u64::MAX, 5, 6), stat(2, 10, 20), (1, 15, 26), "(u64::MAX, 5, 6) += (2, 10, 20)");
    ''',
    'writes_partial_overflow': r'''
    assert_overflow(stat(5, u64::MAX - 2, 6), stat(10, 4, 20), (15, 1, 26), "(5, u64::MAX - 2, 6) += (10, 4, 20)");
    ''',
    'bytes_total_overflow': r'''
    assert_overflow(stat(5, 6, u128::MAX), stat(10, 20, 3), (15, 26, 2), "(5, 6, u128::MAX) += (10, 20, 3)");
    assert_overflow(stat(7, 8, 1u128 << 127), stat(1, 1, 1u128 << 127), (8, 9, 0), "(7, 8, 2^127) += (1, 1, 2^127)");
    ''',
    'every_field_overflowing_at_once': r'''
    assert_overflow(stat(u64::MAX, u64::MAX, u128::MAX), stat(1, 1, 1), (0, 0, 0),
        "(u64::MAX, u64::MAX, u128::MAX) += (1, 1, 1)");
    ''',
}
