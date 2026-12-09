"""Supplemental cases for uu_dd::Num::to_bytes."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 5205
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// Values at power-of-two and integer-width boundaries.
const EDGES: [u64; 18] = [
    0, 1, 2, 3, 255, 256, 511, 4096,
    (1 << 31) - 1, 1 << 31, (1 << 32) - 1, 1 << 32, (1 << 32) + 1,
    (1 << 63) - 1, 1 << 63, (1 << 63) + 1, u64::MAX - 1, u64::MAX,
];

/// The next value of a xorshift64 sequence.
fn advance(state: &mut u64) -> u64 {
    *state ^= *state << 13;
    *state ^= *state >> 7;
    *state ^= *state << 17;
    *state
}

/// The product of `count` and `block_size` in 128 bits, saturated to u64::MAX.
fn saturated_product(count: u64, block_size: u64) -> u64 {
    u64::try_from(u128::from(count) * u128::from(block_size)).unwrap_or(u64::MAX)
}
'''
CASES = {
    'block_counts_multiply_by_common_block_sizes': r'''
    let first = Num::Blocks(5).to_bytes(1_048_576);
    ::std::assert_eq!(first, 5_242_880, "Blocks(5).to_bytes(1048576)");
    let table: [(u64, u64, u64); 10] = [
        (1, 512, 512),
        (2, 4096, 8192),
        (1000, 1000, 1_000_000),
        (123_456, 65_536, 8_090_812_416),
        (4, 1 << 30, 1 << 32),
        (1 << 20, 1 << 20, 1 << 40),
        (3, 3, 9),
        (7, 1_000_000_007, 7_000_000_049),
        (65_535, 65_537, 4_294_967_295),
        (1 << 32, 1 << 31, 1 << 63),
    ];
    for (count, block_size, bytes) in table {
        ::std::assert_eq!(Num::Blocks(count).to_bytes(block_size), bytes, "Blocks({count}).to_bytes({block_size})");
    }
    ''',
    'count_one_or_block_size_one_returns_the_other_operand': r'''
    let first = Num::Blocks(1).to_bytes(u64::MAX);
    ::std::assert_eq!(first, u64::MAX, "Blocks(1).to_bytes(u64::MAX)");
    for value in EDGES {
        ::std::assert_eq!(Num::Blocks(1).to_bytes(value), value, "Blocks(1).to_bytes({value})");
        ::std::assert_eq!(Num::Blocks(value).to_bytes(1), value, "Blocks({value}).to_bytes(1)");
    }
    ''',
    'products_at_or_just_below_u64_max_are_exact': r'''
    let first = Num::Blocks(u64::MAX / 3).to_bytes(3);
    ::std::assert_eq!(first, u64::MAX, "Blocks(u64::MAX / 3).to_bytes(3)");
    let factors: [u64; 12] = [3, 5, 15, 17, 255, 257, 641, 65_535, 65_537, 6_700_417, 4_294_967_295, 4_294_967_297];
    for factor in factors {
        let count = u64::MAX / factor;
        ::std::assert_eq!(Num::Blocks(count).to_bytes(factor), u64::MAX, "Blocks({count}).to_bytes({factor})");
        ::std::assert_eq!(Num::Blocks(factor).to_bytes(count), u64::MAX, "Blocks({factor}).to_bytes({count})");
    }
    let below: [(u64, u64, u64); 4] = [
        (u64::MAX / 3 - 1, 3, u64::MAX - 3),
        (1 << 32, (1 << 32) - 1, 18_446_744_069_414_584_320),
        ((1 << 62) - 1, 4, u64::MAX - 3),
        (u64::MAX / 17 - 1, 17, u64::MAX - 17),
    ];
    for (count, block_size, bytes) in below {
        ::std::assert_eq!(Num::Blocks(count).to_bytes(block_size), bytes, "Blocks({count}).to_bytes({block_size})");
    }
    ''',
    'products_past_u64_max_saturate': r'''
    let first = Num::Blocks(1 << 32).to_bytes(1 << 32);
    ::std::assert_eq!(first, u64::MAX, "Blocks(4294967296).to_bytes(4294967296)");
    let pairs: [(u64, u64); 10] = [
        (1 << 33, 1 << 31),
        (u64::MAX / 3 + 1, 3),
        (3, u64::MAX / 3 + 1),
        (1 << 63, 2),
        (2, 1 << 63),
        (u64::MAX, u64::MAX),
        (4_294_967_297, 4_294_967_296),
        (u64::MAX / 65_537 + 1, 65_537),
        (1 << 63, 1 << 63),
        (u64::MAX - 1, 3),
    ];
    for (count, block_size) in pairs {
        ::std::assert_eq!(Num::Blocks(count).to_bytes(block_size), u64::MAX, "Blocks({count}).to_bytes({block_size})");
    }
    ''',
    'zero_count_or_zero_block_size_gives_zero': r'''
    let first = Num::Blocks(0).to_bytes(u64::MAX);
    ::std::assert_eq!(first, 0, "Blocks(0).to_bytes(u64::MAX)");
    for value in EDGES {
        ::std::assert_eq!(Num::Blocks(0).to_bytes(value), 0, "Blocks(0).to_bytes({value})");
        ::std::assert_eq!(Num::Blocks(value).to_bytes(0), 0, "Blocks({value}).to_bytes(0)");
    }
    ''',
    'byte_counts_ignore_the_block_size': r'''
    let first = Num::Bytes(u64::MAX).to_bytes(u64::MAX);
    ::std::assert_eq!(first, u64::MAX, "Bytes(u64::MAX).to_bytes(u64::MAX)");
    for count in EDGES {
        for block_size in [0, 1, 3, 4096, 1 << 32, u64::MAX] {
            ::std::assert_eq!(Num::Bytes(count).to_bytes(block_size), count, "Bytes({count}).to_bytes({block_size})");
        }
    }
    ''',
    'edge_value_products_match_128_bit_multiplication': r'''
    let first = Num::Blocks(1 << 32).to_bytes((1 << 32) - 1);
    ::std::assert_eq!(first, 18_446_744_069_414_584_320, "Blocks(4294967296).to_bytes(4294967295)");
    for count in EDGES {
        for block_size in EDGES {
            ::std::assert_eq!(Num::Blocks(count).to_bytes(block_size), saturated_product(count, block_size),
                "Blocks({count}).to_bytes({block_size})");
        }
    }
    ''',
    'pseudo_random_products_match_128_bit_multiplication': r'''
    let mut state = 0x853c_49e6_748f_ea9b_u64;
    let count = advance(&mut state) >> 32;
    let block_size = advance(&mut state) >> 32;
    let first = Num::Blocks(count).to_bytes(block_size);
    ::std::assert_eq!(first, saturated_product(count, block_size), "Blocks({count}).to_bytes({block_size})");
    for _ in 0..20_000 {
        let left = advance(&mut state);
        let right = advance(&mut state);
        let count = left >> (right % 64);
        let block_size = right >> (left % 64);
        ::std::assert_eq!(Num::Blocks(count).to_bytes(block_size), saturated_product(count, block_size),
            "Blocks({count}).to_bytes({block_size})");
        ::std::assert_eq!(Num::Bytes(count).to_bytes(block_size), count, "Bytes({count}).to_bytes({block_size})");
    }
    ''',
}
