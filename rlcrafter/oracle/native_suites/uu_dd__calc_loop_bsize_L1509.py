"""Supplemental cases for uu_dd::calc_loop_bsize."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 53425
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const MAX: usize = usize::MAX;

fn stat(complete: u64, partial: u64, truncated: u32, bytes: u64) -> ReadStat {
    ReadStat { reads_complete: complete, reads_partial: partial, records_truncated: truncated, bytes_total: bytes }
}

fn expect(count: Option<Num>, rstat: &ReadStat, ibs: usize, ideal: usize, expected: usize, label: &str) {
    ::std::assert_eq!(calc_loop_bsize(count, rstat, ibs, ideal), expected,
        "{label}: count {count:?}, reads_complete {}, reads_partial {}, records_truncated {}, bytes_total {}, \
         ibs {ibs}, ideal_bsize {ideal}",
        rstat.reads_complete, rstat.reads_partial, rstat.records_truncated, rstat.bytes_total);
}
'''
CASES = {
    'no_count_returns_the_ideal_size_for_any_progress': r'''
    ::std::assert_eq!(calc_loop_bsize(None, &stat(0, 0, 0, 0), 512, 4096), 4096, "no count, nothing read");
    let stats = [stat(0, 0, 0, 0), stat(7, 3, 1, 12_345), stat(u64::MAX, u64::MAX, u32::MAX, u64::MAX)];
    for rstat in &stats {
        for ibs in [0, 1, 512, MAX] {
            for ideal in [0, 1, 511, 4096, 1 << 40, MAX] {
                expect(None, rstat, ibs, ideal, ideal, "no count");
            }
        }
    }
    ''',
    'block_count_gives_the_smaller_of_ideal_and_remaining_records': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Blocks(8)), &stat(0, 0, 0, 0), 512, 1024), 1024,
        "8 records of 512, none read, ideal 1024");
    for (rmax, complete, partial, ibs, ideal, expected) in [
        (8, 0, 0, 512, 4096, 4096),
        (8, 0, 0, 512, 8192, 4096),
        (8, 6, 0, 512, 4096, 1024),
        (8, 6, 1, 512, 4096, 512),
        (8, 4, 0, 512, 2048, 2048),
        (8, 4, 0, 512, 2047, 2047),
        (8, 4, 0, 512, 2049, 2048),
        (1, 0, 0, 1, MAX, 1),
        (100, 0, 99, 3, 10, 3),
        (100, 99, 0, 3, 10, 3),
        (100, 50, 49, 3, 10, 3),
        (100, 50, 48, 3, 10, 6),
        (3, 1, 1, 7, 6, 6),
        (3, 0, 0, 7, 20, 20),
        (3, 0, 0, 7, 22, 21),
    ] {
        expect(Some(Num::Blocks(rmax)), &stat(complete, partial, 0, 0), ibs, ideal, expected, "count in records");
    }
    ''',
    'block_count_ignores_bytes_and_truncated_records': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Blocks(10)), &stat(2, 1, u32::MAX, u64::MAX), 4, 16), 16,
        "10 records of 4, 3 read, records_truncated and bytes_total at their maximum");
    for (bytes, truncated) in [(0, 0), (10, 1), (u64::MAX, u32::MAX), (1 << 40, 7)] {
        let rstat = stat(2, 1, truncated, bytes);
        expect(Some(Num::Blocks(10)), &rstat, 4, 16, 16, "7 records left");
        expect(Some(Num::Blocks(5)), &rstat, 4, 16, 8, "2 records left");
        expect(Some(Num::Blocks(4)), &rstat, 4, 16, 4, "1 record left");
        expect(Some(Num::Blocks(3)), &rstat, 4, 16, 0, "no record left");
        expect(Some(Num::Blocks(1000)), &rstat, 512, 4096, 4096, "997 records left");
    }
    ''',
    'block_count_reached_or_zero_ibs_gives_zero': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Blocks(0)), &stat(0, 0, 0, 0), 512, 4096), 0, "count of 0 records");
    for (rmax, complete, partial) in [
        (0, 0, 0),
        (5, 5, 0),
        (5, 0, 5),
        (5, 2, 3),
        (u64::MAX, u64::MAX, 0),
        (u64::MAX, u64::MAX - 1, 1),
        (u64::MAX, 0, u64::MAX),
    ] {
        for ibs in [0, 1, 512, MAX] {
            for ideal in [0, 1, 4096, MAX] {
                expect(Some(Num::Blocks(rmax)), &stat(complete, partial, 0, 100), ibs, ideal, 0, "no record left");
            }
        }
    }
    for rmax in [1, 5, 1 << 40, u64::MAX] {
        for ideal in [0, 1, 4096, MAX] {
            expect(Some(Num::Blocks(rmax)), &stat(0, 0, 0, 0), 0, ideal, 0, "ibs 0");
        }
    }
    ''',
    'block_count_products_beyond_32_bits_are_exact': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Blocks(1 << 20)), &stat(0, 0, 0, 0), 1 << 20, 1 << 41), 1 << 40,
        "2^20 records of 2^20, ideal 2^41");
    for (rmax, complete, partial, ibs, ideal, expected) in [
        ((1 << 32) + 5, 5, 0, 1, MAX, 1 << 32),
        ((1 << 32) + 5, 2, 3, 1, (1 << 32) + 1, 1 << 32),
        (1 << 32, 0, 0, (1 << 32) - 1, MAX, 0xffff_ffff_0000_0000),
        (u64::MAX, 0, 0, 1, MAX, MAX),
        (u64::MAX, 1, 0, 1, MAX, MAX - 1),
        (u64::MAX, 0, 1, 1, MAX, MAX - 1),
        (u64::MAX, 0, 0, 1, MAX - 1, MAX - 1),
        ((1 << 62) + 3, 2, 1, 3, MAX, 3 << 62),
        (3, 0, 0, 1 << 62, MAX, 3 << 62),
        (1, 0, 0, MAX, MAX, MAX),
        (1, 0, 0, MAX, 4096, 4096),
        (2, 1, 0, MAX, MAX - 1, MAX - 1),
        (5, 0, 0, 1 << 40, 1 << 42, 1 << 42),
        (5, 1, 0, 1 << 40, 1 << 43, 1 << 42),
    ] {
        expect(Some(Num::Blocks(rmax)), &stat(complete, partial, 0, 0), ibs, ideal, expected, "count in records");
    }
    ''',
    'byte_count_gives_the_smaller_of_ideal_and_remaining_bytes': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Bytes(1000)), &stat(0, 0, 0, 600), 512, 512), 400,
        "1000 bytes, 600 read, ideal 512");
    for (bmax, bytes, ideal, expected) in [
        (1000, 0, 512, 512),
        (1000, 488, 512, 512),
        (1000, 489, 512, 511),
        (1000, 999, 512, 1),
        (1000, 999, 0, 0),
        (0, 0, 512, 0),
        (0, u64::MAX, 512, 0),
        (5, 0, MAX, 5),
        ((1 << 32) + 1, 0, MAX, (1 << 32) + 1),
        ((1 << 32) + 1, 1, MAX, 1 << 32),
        (1 << 40, 1 << 39, 1 << 40, 1 << 39),
        (1 << 40, 0, 1 << 39, 1 << 39),
        (u64::MAX, 0, MAX, MAX),
        (u64::MAX, 1, MAX, MAX - 1),
        (u64::MAX, u64::MAX - 1, MAX, 1),
        (u64::MAX, u64::MAX, MAX, 0),
        (u64::MAX, 0, 4096, 4096),
    ] {
        expect(Some(Num::Bytes(bmax)), &stat(0, 0, 0, bytes), 512, ideal, expected, "count in bytes");
    }
    ''',
    'byte_count_ignores_ibs_and_record_counts': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Bytes(1000)), &stat(u64::MAX, u64::MAX, u32::MAX, 100), 0, 4096), 900,
        "1000 bytes, 100 read, record counters at their maximum, ibs 0");
    for (complete, partial, truncated) in [(0, 0, 0), (999, 0, 0), (0, 999, 3), (u64::MAX, u64::MAX, u32::MAX), (u64::MAX, 1, 0)] {
        for ibs in [0, 1, 512, MAX] {
            let rstat = stat(complete, partial, truncated, 100);
            expect(Some(Num::Bytes(1000)), &rstat, ibs, 4096, 900, "900 bytes left");
            expect(Some(Num::Bytes(1000)), &rstat, ibs, 512, 512, "900 bytes left");
            expect(Some(Num::Bytes(100)), &rstat, ibs, 4096, 0, "no byte left");
            expect(Some(Num::Bytes(50)), &rstat, ibs, 4096, 0, "count below the bytes read");
        }
    }
    ''',
    'zero_ideal_size_gives_zero_under_every_count': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Blocks(10)), &stat(0, 0, 0, 0), 512, 0), 0, "10 records of 512, ideal 0");
    for count in [
        None,
        Some(Num::Blocks(1)),
        Some(Num::Blocks(10)),
        Some(Num::Blocks(1 << 20)),
        Some(Num::Bytes(1)),
        Some(Num::Bytes(1 << 40)),
        Some(Num::Bytes(u64::MAX)),
    ] {
        for ibs in [0, 1, 512, 1 << 40] {
            expect(count, &stat(0, 0, 0, 0), ibs, 0, 0, "ideal 0");
        }
    }
    expect(Some(Num::Blocks(u64::MAX)), &stat(0, 0, 0, 0), 1, 0, 0, "ideal 0");
    expect(Some(Num::Bytes(u64::MAX)), &stat(0, 0, 0, 0), MAX, 0, 0, "ideal 0");
    ''',
    'records_and_bytes_of_one_count_limit_differently': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Blocks(4)), &stat(1, 0, 0, 100), 512, 1 << 20), 1536,
        "4 records of 512, 1 read, ideal 2^20");
    let rstat = stat(1, 0, 0, 100);
    for (number, records, bytes) in [
        (4, 1536, 0),
        (1, 0, 0),
        (101, 51_200, 1),
        (4096, 1 << 20, 3996),
        (2049, 1 << 20, 1949),
        (2048, 1_048_064, 1948),
    ] {
        expect(Some(Num::Blocks(number)), &rstat, 512, 1 << 20, records, "count in records");
        expect(Some(Num::Bytes(number)), &rstat, 512, 1 << 20, bytes, "count in bytes");
    }
    ''',
    'small_counts_follow_the_remaining_records_and_bytes': r'''
    ::std::assert_eq!(calc_loop_bsize(Some(Num::Blocks(6)), &stat(1, 2, 0, 0), 3, 512), 9, "6 records of 3, 3 read");
    for rmax in 0u64..=6 {
        for complete in 0..=rmax {
            for partial in 0..=rmax - complete {
                for ibs in [0usize, 1, 3, 512] {
                    for ideal in [0usize, 1, 2, 3, 511, 512, 513, 4096] {
                        let remaining = (rmax - complete - partial) * ibs as u64;
                        let expected = remaining.min(ideal as u64) as usize;
                        expect(Some(Num::Blocks(rmax)), &stat(complete, partial, 0, 0), ibs, ideal, expected,
                            "records 0 to 6");
                    }
                }
            }
        }
    }
    for bmax in 0u64..=24 {
        for bytes in 0u64..=30 {
            for ideal in 0usize..=26 {
                let expected = bmax.saturating_sub(bytes).min(ideal as u64) as usize;
                expect(Some(Num::Bytes(bmax)), &stat(0, 0, 0, bytes), 512, ideal, expected, "bytes 0 to 24");
            }
        }
    }
    ''',
}
