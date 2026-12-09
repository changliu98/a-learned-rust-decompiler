"""Supplemental cases for <uu_dd::progress::ReadStat as AddAssign>::add_assign."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 11681
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const OVERFLOW: &str = "attempt to add with overflow";

fn stat(complete: u64, partial: u64, truncated: u32, bytes: u64) -> ReadStat {
    ReadStat { reads_complete: complete, reads_partial: partial, records_truncated: truncated, bytes_total: bytes }
}

/// (reads_complete, reads_partial, records_truncated, bytes_total)
fn counts(stat: &ReadStat) -> (u64, u64, u32, u64) {
    (stat.reads_complete, stat.reads_partial, stat.records_truncated, stat.bytes_total)
}

fn add_into(total: &mut ReadStat, other: ReadStat) {
    ::std::ops::AddAssign::add_assign(total, other);
}

fn panic_text(payload: &(dyn ::std::any::Any + Send)) -> String {
    match payload.downcast_ref::<&str>() {
        Some(text) => (*text).to_string(),
        None => payload.downcast_ref::<String>().cloned().unwrap_or_else(|| "<non-text panic payload>".to_string()),
    }
}

/// `start += other` on a copy of `start`: the panic message, if any, and the fields afterwards.
fn add_caught(start: ReadStat, other: ReadStat) -> (Option<String>, (u64, u64, u32, u64)) {
    let mut total = start;
    let outcome = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| add_into(&mut total, other)));
    (outcome.err().map(|payload| panic_text(&*payload)), counts(&total))
}

/// One `+=` whose sum exceeds a field's range. With overflow checks (O0) the original panics
/// before it assigns any field; without them (O1-O3) every field wraps.
fn assert_overflow(start: ReadStat, other: ReadStat, wrapped: (u64, u64, u32, u64), label: &str) {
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
    let mut total = stat(0x0123_4567_89ab_cdef, 0x0fed_cba9_8765_4321, 0x0102_0304, 0x1111_2222_3333_4444);
    add_into(&mut total, stat(0x1000_0000_0000_0001, 0x0000_0001_0000_0010, 0x1020_3040, 0x0101_0101_0101_0101));
    ::std::assert_eq!(counts(&total), (0x1123_4567_89ab_cdf0, 0x0fed_cbaa_8765_4331, 0x1122_3344, 0x1212_2323_3434_4545),
        "fields after the first +=");
    add_into(&mut total, stat(0, 0x10, 0, 0x100));
    ::std::assert_eq!(counts(&total), (0x1123_4567_89ab_cdf0, 0x0fed_cbaa_8765_4341, 0x1122_3344, 0x1212_2323_3434_4645),
        "fields after += (0, 0x10, 0, 0x100)");
    ''',
    'each_field_of_the_addend_reaches_only_its_own_field': r'''
    let mut totals = [stat(1000, 2000, 3000, 4000); 4];
    add_into(&mut totals[0], stat(7, 0, 0, 0));
    add_into(&mut totals[1], stat(0, 7, 0, 0));
    add_into(&mut totals[2], stat(0, 0, 7, 0));
    add_into(&mut totals[3], stat(0, 0, 0, 7));
    ::std::assert_eq!(counts(&totals[0]), (1007, 2000, 3000, 4000), "(1000, 2000, 3000, 4000) += (7, 0, 0, 0)");
    ::std::assert_eq!(counts(&totals[1]), (1000, 2007, 3000, 4000), "(1000, 2000, 3000, 4000) += (0, 7, 0, 0)");
    ::std::assert_eq!(counts(&totals[2]), (1000, 2000, 3007, 4000), "(1000, 2000, 3000, 4000) += (0, 0, 7, 0)");
    ::std::assert_eq!(counts(&totals[3]), (1000, 2000, 3000, 4007), "(1000, 2000, 3000, 4000) += (0, 0, 0, 7)");
    ''',
    'adding_into_a_default_counter_copies_every_field': r'''
    let mut total = ReadStat::default();
    add_into(&mut total, stat(u64::MAX, 1, u32::MAX, 0x8000_0000_0000_0000));
    ::std::assert_eq!(counts(&total), (u64::MAX, 1, u32::MAX, 0x8000_0000_0000_0000),
        "default += (u64::MAX, 1, u32::MAX, 2^63)");
    ''',
    'sums_reach_each_field_maximum_without_overflow': r'''
    let mut total = stat(u64::MAX - 7, 1, u32::MAX - 3, u64::MAX / 2);
    add_into(&mut total, stat(7, u64::MAX - 1, 3, u64::MAX / 2 + 1));
    ::std::assert_eq!(counts(&total), (u64::MAX, u64::MAX, u32::MAX, u64::MAX),
        "(u64::MAX - 7, 1, u32::MAX - 3, 2^63 - 1) += (7, u64::MAX - 1, 3, 2^63)");
    ''',
    'carries_cross_byte_halfword_word_and_sign_bit_boundaries': r'''
    let mut first = stat(0xffff_ffff, 0x7fff_ffff_ffff_ffff, 0x7fff_ffff, 0x0000_0000_ffff_ffff);
    add_into(&mut first, stat(1, 1, 1, 0x0000_0001_0000_0001));
    ::std::assert_eq!(counts(&first), (0x1_0000_0000, 0x8000_0000_0000_0000, 0x8000_0000, 0x2_0000_0000),
        "(2^32 - 1, 2^63 - 1, 2^31 - 1, 2^32 - 1) += (1, 1, 1, 2^32 + 1)");
    let mut second = stat(0x00ff_ffff_ffff_ffff, 0xffff, 0xffff, 0x0fff_ffff_ffff_ffff);
    add_into(&mut second, stat(1, 1, 1, 1));
    ::std::assert_eq!(counts(&second), (0x0100_0000_0000_0000, 0x1_0000, 0x1_0000, 0x1000_0000_0000_0000),
        "(2^56 - 1, 2^16 - 1, 2^16 - 1, 2^60 - 1) += (1, 1, 1, 1)");
    ''',
    'repeated_additions_accumulate': r'''
    let mut total = stat(5, 6, 7, 8);
    for _ in 0..1000 {
        add_into(&mut total, stat(1, 2, 3, 4096));
    }
    ::std::assert_eq!(counts(&total), (1005, 2006, 3007, 4_096_008),
        "(5, 6, 7, 8) after 1000 additions of (1, 2, 3, 4096)");
    ''',
    'adding_a_copy_of_itself_doubles_every_field': r'''
    let mut total = stat(0x4000_0000_0000_0001, 21, 0x4000_0001, 0x7fff_ffff_ffff_ffff);
    let copy = total;
    add_into(&mut total, copy);
    ::std::assert_eq!(counts(&total), (0x8000_0000_0000_0002, 42, 0x8000_0002, 0xffff_ffff_ffff_fffe), "fields after x += x");
    ::std::assert_eq!(counts(&copy), (0x4000_0000_0000_0001, 21, 0x4000_0001, 0x7fff_ffff_ffff_ffff), "the copied addend");
    ''',
    'only_the_addressed_array_element_changes': r'''
    let mut stats = [stat(1, 2, 3, 4), stat(10, 20, 30, 40), stat(100, 200, 300, 400)];
    add_into(&mut stats[1], stat(5, 6, 7, 8));
    ::std::assert_eq!([counts(&stats[0]), counts(&stats[1]), counts(&stats[2])],
        [(1, 2, 3, 4), (15, 26, 37, 48), (100, 200, 300, 400)], "array after stats[1] += (5, 6, 7, 8)");
    ''',
    'reads_complete_overflow': r'''
    assert_overflow(stat(u64::MAX, 5, 6, 7), stat(2, 10, 20, 30), (1, 15, 26, 37),
        "(u64::MAX, 5, 6, 7) += (2, 10, 20, 30)");
    ''',
    'reads_partial_overflow': r'''
    assert_overflow(stat(5, u64::MAX - 1, 6, 7), stat(10, 3, 20, 30), (15, 1, 26, 37),
        "(5, u64::MAX - 1, 6, 7) += (10, 3, 20, 30)");
    ''',
    'records_truncated_overflow_past_u32_max': r'''
    assert_overflow(stat(5, 6, u32::MAX, 7), stat(10, 20, 2, 30), (15, 26, 1, 37),
        "(5, 6, u32::MAX, 7) += (10, 20, 2, 30)");
    ''',
    'bytes_total_overflow': r'''
    assert_overflow(stat(5, 6, 7, 1 << 63), stat(10, 20, 30, 1 << 63), (15, 26, 37, 0),
        "(5, 6, 7, 2^63) += (10, 20, 30, 2^63)");
    ''',
    'every_field_overflowing_at_once': r'''
    assert_overflow(stat(u64::MAX, u64::MAX, u32::MAX, u64::MAX), stat(1, 1, 1, 1), (0, 0, 0, 0),
        "(u64::MAX, u64::MAX, u32::MAX, u64::MAX) += (1, 1, 1, 1)");
    ''',
}
