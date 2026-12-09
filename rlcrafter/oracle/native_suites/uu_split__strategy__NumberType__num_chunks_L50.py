"""Supplemental cases for uu_split::strategy::NumberType::num_chunks."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/strategy.rs'
START = 1431
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const MAX: u64 = u64::MAX;

/// Sample counts with distinct bytes.
const PATTERNS: [u64; 8] = [
    0x0123_4567_89AB_CDEF,
    0xFEDC_BA98_7654_3210,
    0x8000_0000_0000_0001,
    0x0000_0001_0000_0000,
    0x0000_0000_FFFF_FFFF,
    0xFFFF_FFFF_0000_0000,
    0x00FF_00FF_00FF_00FF,
    0x7FFF_FFFF_FFFF_FFFF,
];

fn expect(value: &NumberType, expected: u64) {
    let actual = value.num_chunks();
    ::std::assert_eq!(actual, expected, "{value:?}.num_chunks()");
}

/// The six kinds with count `n`; the chunk-numbered kinds carry `k`.
fn every_kind(k: u64, n: u64) -> [NumberType; 6] {
    [
        NumberType::Bytes(n),
        NumberType::KthBytes(k, n),
        NumberType::Lines(n),
        NumberType::KthLines(k, n),
        NumberType::RoundRobin(n),
        NumberType::KthRoundRobin(k, n),
    ]
}
'''
CASES = {
    'bytes_returns_its_count_at_the_u64_boundaries': r'''
    expect(&NumberType::Bytes(0), 0);
    expect(&NumberType::Bytes(1), 1);
    expect(&NumberType::Bytes(2), 2);
    expect(&NumberType::Bytes(0xFFFF_FFFF), 0xFFFF_FFFF);
    expect(&NumberType::Bytes(1 << 32), 1 << 32);
    expect(&NumberType::Bytes(1 << 63), 1 << 63);
    expect(&NumberType::Bytes(MAX - 1), MAX - 1);
    expect(&NumberType::Bytes(MAX), MAX);
    ''',
    'kth_bytes_returns_the_count_and_not_the_chunk_number': r'''
    expect(&NumberType::KthBytes(MAX, 0), 0);
    expect(&NumberType::KthBytes(0, MAX), MAX);
    expect(&NumberType::KthBytes(1, 1), 1);
    expect(&NumberType::KthBytes(8, 3), 3);
    expect(&NumberType::KthBytes(1 << 32, 1 << 63), 1 << 63);
    expect(&NumberType::KthBytes(1 << 63, 1 << 32), 1 << 32);
    expect(&NumberType::KthBytes(MAX, MAX), MAX);
    expect(&NumberType::KthBytes(MAX - 1, MAX), MAX);
    ''',
    'lines_returns_its_count_at_the_u64_boundaries': r'''
    expect(&NumberType::Lines(0), 0);
    expect(&NumberType::Lines(1), 1);
    expect(&NumberType::Lines(10), 10);
    expect(&NumberType::Lines(0xFFFF_FFFF), 0xFFFF_FFFF);
    expect(&NumberType::Lines(1 << 32), 1 << 32);
    expect(&NumberType::Lines(1 << 63), 1 << 63);
    expect(&NumberType::Lines(MAX - 1), MAX - 1);
    expect(&NumberType::Lines(MAX), MAX);
    ''',
    'kth_lines_returns_the_count_and_not_the_chunk_number': r'''
    expect(&NumberType::KthLines(MAX, 0), 0);
    expect(&NumberType::KthLines(0, MAX), MAX);
    expect(&NumberType::KthLines(2, 2), 2);
    expect(&NumberType::KthLines(9, 5), 5);
    expect(&NumberType::KthLines(1 << 32, 1 << 63), 1 << 63);
    expect(&NumberType::KthLines(1 << 63, 1 << 32), 1 << 32);
    expect(&NumberType::KthLines(MAX, MAX), MAX);
    expect(&NumberType::KthLines(1, MAX - 1), MAX - 1);
    ''',
    'round_robin_returns_its_count_at_the_u64_boundaries': r'''
    expect(&NumberType::RoundRobin(0), 0);
    expect(&NumberType::RoundRobin(1), 1);
    expect(&NumberType::RoundRobin(11), 11);
    expect(&NumberType::RoundRobin(0xFFFF_FFFF), 0xFFFF_FFFF);
    expect(&NumberType::RoundRobin(1 << 32), 1 << 32);
    expect(&NumberType::RoundRobin(1 << 63), 1 << 63);
    expect(&NumberType::RoundRobin(MAX - 1), MAX - 1);
    expect(&NumberType::RoundRobin(MAX), MAX);
    ''',
    'kth_round_robin_returns_the_count_and_not_the_chunk_number': r'''
    expect(&NumberType::KthRoundRobin(MAX, 0), 0);
    expect(&NumberType::KthRoundRobin(0, MAX), MAX);
    expect(&NumberType::KthRoundRobin(3, 3), 3);
    expect(&NumberType::KthRoundRobin(12, 4), 4);
    expect(&NumberType::KthRoundRobin(1 << 32, 1 << 63), 1 << 63);
    expect(&NumberType::KthRoundRobin(1 << 63, 1 << 32), 1 << 32);
    expect(&NumberType::KthRoundRobin(MAX, MAX), MAX);
    expect(&NumberType::KthRoundRobin(MAX, 1), 1);
    ''',
    'counts_with_distinct_bit_patterns_come_back_whole': r'''
    expect(&NumberType::KthLines(!PATTERNS[0], PATTERNS[0]), PATTERNS[0]);
    for n in PATTERNS {
        for value in every_kind(!n, n) {
            expect(&value, n);
        }
        for value in every_kind(n, !n) {
            expect(&value, !n);
        }
    }
    ''',
    'every_kind_with_the_same_count_answers_the_same': r'''
    expect(&NumberType::RoundRobin(MAX), MAX);
    for (k, n) in [(0, 0), (1, 0), (0, 1), (1, 1), (MAX, 1), (1, MAX), (MAX, MAX), (0, MAX), (1000, 1000)] {
        let values = every_kind(k, n);
        let counts: Vec<u64> = values.iter().map(NumberType::num_chunks).collect();
        ::std::assert_eq!(counts, [n; 6], "num_chunks of {values:?}");
        let again: Vec<u64> = values.iter().map(NumberType::num_chunks).collect();
        ::std::assert_eq!(again, counts, "second num_chunks of {values:?}");
        ::std::assert_eq!(values, every_kind(k, n), "values after num_chunks");
    }
    ''',
}
