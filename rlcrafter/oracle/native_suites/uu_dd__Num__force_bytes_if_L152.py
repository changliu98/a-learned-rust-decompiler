"""Supplemental cases for uu_dd::Num::force_bytes_if."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 4953
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// Counts at power-of-two and integer-width boundaries.
const COUNTS: [u64; 16] = [
    0, 1, 2, 3, 511, 512, 4096, 65_535,
    (1 << 31) - 1, 1 << 31, (1 << 32) - 1, 1 << 32,
    (1 << 63) - 1, 1 << 63, u64::MAX - 1, u64::MAX,
];

/// Counts with mixed byte patterns.
const PATTERNS: [u64; 8] = [
    0x0102_0304_0506_0708, 0x0807_0605_0403_0201, 0xf0e1_d2c3_b4a5_9687, 0x8000_0000_0000_0001,
    0x7fff_ffff_ffff_fffe, 0x5555_5555_aaaa_aaaa, 0x0000_0001_0000_0001, 0x00ff_00ff_00ff_00ff,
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

/// The four results for `count`: Blocks forced, Blocks not forced, Bytes forced, Bytes not forced.
fn all_four(count: u64) -> [Num; 4] {
    [
        Num::Blocks(count).force_bytes_if(true),
        Num::Blocks(count).force_bytes_if(false),
        Num::Bytes(count).force_bytes_if(true),
        Num::Bytes(count).force_bytes_if(false),
    ]
}
'''
CASES = {
    'blocks_become_bytes_of_the_same_count_when_forced': r'''
    let forced = Num::Blocks(u64::MAX).force_bytes_if(true);
    ::std::assert_eq!(forced, Num::Bytes(u64::MAX), "Blocks(u64::MAX).force_bytes_if(true)");
    for count in COUNTS {
        ::std::assert_eq!(Num::Blocks(count).force_bytes_if(true), Num::Bytes(count), "Blocks({count}).force_bytes_if(true)");
    }
    ''',
    'blocks_are_kept_when_not_forced': r'''
    let kept = Num::Blocks(u64::MAX).force_bytes_if(false);
    ::std::assert_eq!(kept, Num::Blocks(u64::MAX), "Blocks(u64::MAX).force_bytes_if(false)");
    for count in COUNTS {
        ::std::assert_eq!(Num::Blocks(count).force_bytes_if(false), Num::Blocks(count), "Blocks({count}).force_bytes_if(false)");
    }
    ''',
    'bytes_are_kept_when_forced': r'''
    let kept = Num::Bytes(u64::MAX).force_bytes_if(true);
    ::std::assert_eq!(kept, Num::Bytes(u64::MAX), "Bytes(u64::MAX).force_bytes_if(true)");
    for count in COUNTS {
        ::std::assert_eq!(Num::Bytes(count).force_bytes_if(true), Num::Bytes(count), "Bytes({count}).force_bytes_if(true)");
    }
    ''',
    'bytes_are_kept_when_not_forced': r'''
    let kept = Num::Bytes(u64::MAX).force_bytes_if(false);
    ::std::assert_eq!(kept, Num::Bytes(u64::MAX), "Bytes(u64::MAX).force_bytes_if(false)");
    for count in COUNTS {
        ::std::assert_eq!(Num::Bytes(count).force_bytes_if(false), Num::Bytes(count), "Bytes({count}).force_bytes_if(false)");
    }
    ''',
    'mixed_byte_patterns_keep_every_bit_in_all_four_combinations': r'''
    let first = Num::Blocks(PATTERNS[0]).force_bytes_if(true);
    ::std::assert_eq!(first, Num::Bytes(PATTERNS[0]), "Blocks({:#018x}).force_bytes_if(true)", PATTERNS[0]);
    for count in PATTERNS {
        ::std::assert_eq!(all_four(count), [Num::Bytes(count), Num::Blocks(count), Num::Bytes(count), Num::Bytes(count)],
            "Blocks({count:#018x}) and Bytes({count:#018x}) with force true and false");
    }
    ''',
    'pseudo_random_counts_keep_every_bit_in_all_four_combinations': r'''
    let mut state = 0x2545_f491_4f6c_dd1d_u64;
    let count = advance(&mut state);
    let first = Num::Bytes(count).force_bytes_if(true);
    ::std::assert_eq!(first, Num::Bytes(count), "Bytes({count}).force_bytes_if(true)");
    for _ in 0..4096 {
        let random = advance(&mut state);
        for count in [random, random >> (random % 64)] {
            ::std::assert_eq!(all_four(count), [Num::Bytes(count), Num::Blocks(count), Num::Bytes(count), Num::Bytes(count)],
                "Blocks({count}) and Bytes({count}) with force true and false");
        }
    }
    ''',
    'repeated_calls_change_blocks_at_most_once': r'''
    let once = Num::Blocks(4096).force_bytes_if(true);
    let chains = [
        once.force_bytes_if(false),
        once.force_bytes_if(true),
        Num::Blocks(4096).force_bytes_if(false).force_bytes_if(true),
        Num::Blocks(4096).force_bytes_if(false).force_bytes_if(false),
    ];
    ::std::assert_eq!(chains, [Num::Bytes(4096), Num::Bytes(4096), Num::Bytes(4096), Num::Blocks(4096)],
        "Blocks(4096) after the force sequences true-false, true-true, false-true and false-false");
    for count in COUNTS {
        let mut value = Num::Blocks(count);
        let mut history = ::std::vec::Vec::new();
        for force in [false, false, true, false, true, true, false] {
            value = value.force_bytes_if(force);
            history.push(value);
        }
        ::std::assert_eq!(history, [Num::Blocks(count), Num::Blocks(count), Num::Bytes(count), Num::Bytes(count),
                                    Num::Bytes(count), Num::Bytes(count), Num::Bytes(count)],
            "Blocks({count}) after each call of the force sequence false, false, true, false, true, true, false");
    }
    ''',
    'forced_counts_convert_to_bytes_without_the_block_size': r'''
    let forced = Num::Blocks(3).force_bytes_if(true);
    ::std::assert_eq!(forced.to_bytes(4096), 3, "Blocks(3).force_bytes_if(true).to_bytes(4096)");
    for count in COUNTS {
        for block_size in [0, 1, 512, 1 << 32, u64::MAX] {
            let forced = Num::Blocks(count).force_bytes_if(true).to_bytes(block_size);
            let kept = Num::Blocks(count).force_bytes_if(false).to_bytes(block_size);
            let bytes = Num::Bytes(count).force_bytes_if(false).to_bytes(block_size);
            ::std::assert_eq!((forced, kept, bytes), (count, saturated_product(count, block_size), count),
                "count {count}, block size {block_size}: forced Blocks, unforced Blocks and unforced Bytes in bytes");
        }
    }
    ''',
}
