"""Supplemental cases for uu_dd::is_sparse."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 25717
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// `len` zero bytes with `value` at index `position`.
fn with_byte(len: usize, position: usize, value: u8) -> Vec<u8> {
    let mut bytes = ::std::vec![0u8; len];
    bytes[position] = value;
    bytes
}
'''
CASES = {
    'every_nonzero_byte_value_makes_a_buffer_dense': r'''
    ::std::assert!(!is_sparse(&[1]), "[0x01]");
    for value in 1..=u8::MAX {
        ::std::assert!(!is_sparse(&[value]), "[{value:#04x}]");
        ::std::assert!(!is_sparse(&[0, 0, 0, value]), "[0, 0, 0, {value:#04x}]");
        ::std::assert!(!is_sparse(&with_byte(8, 0, value)), "{value:#04x} then 7 zero bytes");
        ::std::assert!(!is_sparse(&with_byte(64, 37, value)), "{value:#04x} at index 37 of 64 bytes");
        ::std::assert!(!is_sparse(&with_byte(4096, 4095, value)), "{value:#04x} at index 4095 of 4096 bytes");
    }
    ''',
    'every_one_and_two_byte_buffer_is_sparse_only_when_all_zero': r'''
    ::std::assert!(!is_sparse(&[0, 1]), "[0, 0x01]");
    for first in 0..=u8::MAX {
        ::std::assert_eq!(is_sparse(&[first]), first == 0, "[{first:#04x}]");
        for second in 0..=u8::MAX {
            ::std::assert_eq!(is_sparse(&[first, second]), first == 0 && second == 0,
                "[{first:#04x}, {second:#04x}]");
        }
    }
    ''',
    'one_set_bit_at_any_index_makes_a_buffer_dense': r'''
    ::std::assert!(!is_sparse(&[0, 0x80]), "[0, 0x80]");
    for len in [1usize, 2, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129] {
        for position in 0..len {
            for bit in 0..8u32 {
                ::std::assert!(!is_sparse(&with_byte(len, position, 1 << bit)),
                    "bit {bit} of index {position} of {len} bytes");
            }
        }
    }
    ''',
    'bytes_that_cancel_under_sum_xor_or_and_are_dense': r'''
    ::std::assert!(!is_sparse(&[0x80, 0x80]), "[0x80, 0x80]");
    let patterns: [&[u8]; 12] = [
        &[0x01, 0xff],
        &[0xff, 0x01],
        &[0x02, 0xfe],
        &[0x5a, 0x5a],
        &[0xff, 0xff],
        &[0x0f, 0xf0],
        &[0x55, 0xaa],
        &[0x80, 0x80, 0x00, 0x00],
        &[0x40, 0x40, 0x40, 0x40],
        &[0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0xff],
        &[0x00, 0x00, 0x00, 0x80, 0x00, 0x00, 0x00, 0x80],
        &[0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff],
    ];
    for bytes in patterns {
        ::std::assert!(!is_sparse(bytes), "{bytes:02x?}");
    }
    ''',
    'zero_buffers_of_every_length_up_to_1100_are_sparse': r'''
    ::std::assert!(is_sparse(&[0, 0]), "[0, 0]");
    let zeros = ::std::vec![0u8; 1100];
    for len in 0..=zeros.len() {
        ::std::assert!(is_sparse(&zeros[..len]), "the first {len} of 1100 zero bytes");
        ::std::assert!(is_sparse(&zeros[zeros.len() - len..]), "the last {len} of 1100 zero bytes");
    }
    for len in [2047, 2048, 2049, 4095, 4096, 4097, 65_535, 65_536, 65_537] {
        ::std::assert!(is_sparse(&::std::vec![0u8; len]), "{len} zero bytes");
    }
    ''',
    'slices_ignore_dense_bytes_outside_their_bounds': r'''
    let mut buffer = ::std::vec![0xffu8; 160];
    buffer[40..120].fill(0);
    ::std::assert!(is_sparse(&buffer[40..120]), "bytes 40..120 of 160, zero from 40 to 120, 0xff elsewhere");
    for start in 0..=buffer.len() {
        for end in start..=buffer.len() {
            let expected = start == end || (start >= 40 && end <= 120);
            ::std::assert_eq!(is_sparse(&buffer[start..end]), expected,
                "bytes {start}..{end} of 160, zero from 40 to 120, 0xff elsewhere");
        }
    }
    ''',
    'large_buffers_are_checked_to_the_last_byte': r'''
    let len = (1 << 18) + 7;
    let mut bytes = ::std::vec![0u8; len];
    ::std::assert!(is_sparse(&bytes), "2^18 + 7 zero bytes");
    for position in [0, 1, 7, 8, 4095, 4096, 1 << 17, (1 << 18) - 1, 1 << 18, len - 2, len - 1] {
        bytes[position] = 1;
        ::std::assert!(!is_sparse(&bytes), "0x01 at index {position} of 2^18 + 7 bytes");
        bytes[position] = 0;
    }
    ::std::assert!(is_sparse(&bytes), "2^18 + 7 zero bytes after the probes");
    ''',
    'a_nonzero_byte_at_each_index_of_lengths_up_to_96_is_dense': r'''
    ::std::assert!(!is_sparse(&[0, 0, 1]), "[0, 0, 0x01]");
    for len in 1..=96 {
        for position in 0..len {
            for value in [0x01, 0x7f, 0x80] {
                ::std::assert!(!is_sparse(&with_byte(len, position, value)),
                    "{value:#04x} at index {position} of {len} bytes");
            }
        }
    }
    ''',
}
