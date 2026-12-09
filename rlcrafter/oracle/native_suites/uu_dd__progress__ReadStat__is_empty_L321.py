"""Supplemental cases for uu_dd::progress::ReadStat::is_empty."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 10955
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

fn stat(complete: u64, partial: u64, truncated: u32, bytes: u64) -> ReadStat {
    ReadStat { reads_complete: complete, reads_partial: partial, records_truncated: truncated, bytes_total: bytes }
}

/// (reads_complete, reads_partial, records_truncated, bytes_total)
fn counts(stat: &ReadStat) -> (u64, u64, u32, u64) {
    (stat.reads_complete, stat.reads_partial, stat.records_truncated, stat.bytes_total)
}

fn empty(stat: &ReadStat) -> bool {
    ReadStat::is_empty(stat)
}
'''
CASES = {
    'zero_counts_are_empty_whatever_the_truncations_and_bytes': r'''
    let results = [
        empty(&stat(0, 0, u32::MAX, u64::MAX)),
        empty(&stat(0, 0, 1, 0)),
        empty(&stat(0, 0, 0, 1)),
        empty(&stat(0, 0, 0x8000_0000, 0x8000_0000_0000_0000)),
    ];
    ::std::assert_eq!(results, [true, true, true, true],
        "(0, 0, u32::MAX, u64::MAX), (0, 0, 1, 0), (0, 0, 0, 1), (0, 0, 2^31, 2^63)");
    ''',
    'each_single_bit_of_reads_complete_is_not_empty': r'''
    let results: Vec<(u32, bool)> = (0..64).map(|bit| (bit, empty(&stat(1 << bit, 0, 0, 0)))).collect();
    let empty_bits: Vec<u32> = results.iter().filter(|(_, result)| *result).map(|(bit, _)| *bit).collect();
    ::std::assert_eq!(results.len(), 64, "queries");
    ::std::assert_eq!(empty_bits, Vec::<u32>::new(), "bits b with is_empty() true for reads_complete = 1 << b");
    ''',
    'each_single_bit_of_reads_partial_is_not_empty': r'''
    let results: Vec<(u32, bool)> = (0..64).map(|bit| (bit, empty(&stat(0, 1 << bit, 0, 0)))).collect();
    let empty_bits: Vec<u32> = results.iter().filter(|(_, result)| *result).map(|(bit, _)| *bit).collect();
    ::std::assert_eq!(results.len(), 64, "queries");
    ::std::assert_eq!(empty_bits, Vec::<u32>::new(), "bits b with is_empty() true for reads_partial = 1 << b");
    ''',
    'maximal_counts_are_not_empty': r'''
    let results = [
        empty(&stat(u64::MAX, 0, 0, 0)),
        empty(&stat(0, u64::MAX, 0, 0)),
        empty(&stat(u64::MAX, u64::MAX, u32::MAX, u64::MAX)),
        empty(&stat(0xffff_ffff_0000_0000, 0, u32::MAX, 0)),
        empty(&stat(0, 0xffff_ffff_0000_0000, 0, u64::MAX)),
    ];
    ::std::assert_eq!(results, [false, false, false, false, false],
        "(u64::MAX, 0, 0, 0), (0, u64::MAX, 0, 0), all maximal, (0xffffffff00000000, 0, u32::MAX, 0), \
         (0, 0xffffffff00000000, 0, u64::MAX)");
    ''',
    'counts_whose_wrapping_sum_is_zero_are_not_empty': r'''
    let results = [
        empty(&stat(1, u64::MAX, 0, 0)),
        empty(&stat(u64::MAX, 1, 0, 0)),
        empty(&stat(1 << 63, 1 << 63, 0, 0)),
        empty(&stat(u64::MAX - 4, 5, 0, 0)),
    ];
    ::std::assert_eq!(results, [false, false, false, false],
        "(1, u64::MAX), (u64::MAX, 1), (2^63, 2^63), (u64::MAX - 4, 5)");
    ''',
    'boundary_value_table': r'''
    let mut rows = Vec::new();
    for complete in [0, 1, u64::MAX] {
        for partial in [0, 1, u64::MAX] {
            for (truncated, bytes) in [(0, 0), (1, 1), (u32::MAX, u64::MAX)] {
                let result = empty(&stat(complete, partial, truncated, bytes));
                rows.push(((complete, partial, truncated, bytes), result));
            }
        }
    }
    let true_rows: Vec<(u64, u64, u32, u64)> = rows.iter().filter(|(_, result)| *result).map(|(row, _)| *row).collect();
    ::std::assert_eq!(rows.len(), 27, "queries");
    ::std::assert_eq!(true_rows, [(0, 0, 0, 0), (0, 0, 1, 1), (0, 0, u32::MAX, u64::MAX)],
        "fields with is_empty() true over reads_complete, reads_partial in {{0, 1, u64::MAX}}");
    ''',
    'array_elements_are_queried_individually': r'''
    let stats = [stat(3, 0, 0, 0), stat(0, 0, 9, 9), stat(0, 4, 0, 0), stat(0, 0, 0, 0), stat(5, 6, 0, 0)];
    let results = [empty(&stats[0]), empty(&stats[1]), empty(&stats[2]), empty(&stats[3]), empty(&stats[4])];
    ::std::assert_eq!(results, [false, true, false, true, false],
        "is_empty() of (3, 0, 0, 0), (0, 0, 9, 9), (0, 4, 0, 0), (0, 0, 0, 0), (5, 6, 0, 0)");
    ''',
    'read_stat_inside_a_progress_update_ignores_the_write_counts': r'''
    let idle = ProgUpdate {
        read_stat: stat(0, 0, 4, 512),
        write_stat: WriteStat { writes_complete: 7, writes_partial: 8, bytes_total: 9 },
        duration: ::std::time::Duration::from_secs(3),
        update_type: ProgUpdateType::Final,
    };
    let busy = ProgUpdate {
        read_stat: stat(0, 1, 0, 0),
        write_stat: WriteStat::default(),
        duration: ::std::time::Duration::ZERO,
        update_type: ProgUpdateType::Periodic,
    };
    let results = [empty(&idle.read_stat), empty(&busy.read_stat)];
    ::std::assert_eq!(results, [true, false],
        "read_stat (0, 0, 4, 512) beside write_stat (7, 8, 9); read_stat (0, 1, 0, 0) beside a default write_stat");
    ''',
    'queries_leave_the_counter_unchanged': r'''
    let counter = stat(0, 0, 0xdead_beef, 0x0123_4567_89ab_cdef);
    let busy = stat(0x0123_4567_89ab_cdef, 0xfedc_ba98_7654_3210, 0xdead_beef, 1);
    let results = [empty(&counter), empty(&busy), empty(&counter), empty(&busy)];
    ::std::assert_eq!(results, [true, false, true, false], "alternating queries");
    ::std::assert_eq!(counts(&counter), (0, 0, 0xdead_beef, 0x0123_4567_89ab_cdef), "empty counter after the queries");
    ::std::assert_eq!(counts(&busy), (0x0123_4567_89ab_cdef, 0xfedc_ba98_7654_3210, 0xdead_beef, 1),
        "busy counter after the queries");
    ''',
}
