"""Supplemental cases for uu_dd::AlignedBuf::as_mut_bytes."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 6819
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const ADD_OVERFLOW: &str = "panicked: attempt to add with overflow";

/// Bytes whose value is their index modulo 251.
fn pattern(length: usize) -> Vec<u8> {
    (0..length).map(|index| (index % 251) as u8).collect()
}

fn buffer(storage: Vec<u8>, offset: usize, len: usize) -> AlignedBuf {
    AlignedBuf { storage, offset, len }
}

/// The first index where two byte strings differ, with the byte each holds there.
fn first_difference(actual: &[u8], expected: &[u8]) -> Option<(usize, Option<u8>, Option<u8>)> {
    let index = actual.iter().zip(expected).position(|(left, right)| left != right)
        .unwrap_or(actual.len().min(expected.len()));
    if index == actual.len() && index == expected.len() {
        return None;
    }
    Some((index, actual.get(index).copied(), expected.get(index).copied()))
}

/// Calls `as_mut_bytes`, checks that the view is `storage[offset..offset + len]` in place,
/// complements every viewed byte through it, and checks the whole storage afterwards.
fn assert_mut_window(buf: &mut AlignedBuf, label: &str) {
    let before = buf.storage.clone();
    let (start, offset, len) = (buf.storage.as_ptr().addr(), buf.offset, buf.len);
    let view = buf.as_mut_bytes();
    let (address, length) = (view.as_mut_ptr().addr(), view.len());
    ::std::assert_eq!(address.wrapping_sub(start), offset, "{label}: view address minus storage address");
    ::std::assert_eq!(length, len, "{label}: view length");
    ::std::assert_eq!(first_difference(view, &before[offset..offset + len]), None,
        "{label}: first differing viewed byte (index, view, storage)");
    for byte in view.iter_mut() {
        *byte = !*byte;
    }
    let mut expected = before;
    for byte in &mut expected[offset..offset + len] {
        *byte = !*byte;
    }
    ::std::assert_eq!(first_difference(&buf.storage, &expected), None,
        "{label}: first differing storage byte after complementing the view (index, storage, expected)");
    ::std::assert_eq!((buf.offset, buf.len), (offset, len), "{label}: offset and len after the call");
}

/// Writes through `as_mut_bytes` of `AlignedBuf::new(size)` and checks where the bytes landed.
fn assert_new_buffer_writes(size: usize) {
    let mut buf = AlignedBuf::new(size).unwrap();
    let (start, offset) = (buf.storage.as_ptr().addr(), buf.offset);
    let label = ::std::format!("AlignedBuf::new({size})");
    let view = buf.as_mut_bytes();
    let (address, length) = (view.as_mut_ptr().addr(), view.len());
    ::std::assert_eq!(address.wrapping_sub(start), offset, "{label}: view address minus storage address");
    ::std::assert_eq!(length, size, "{label}: view length");
    ::std::assert_eq!(address % 4096, 0, "{label}: view address modulo 4096");
    ::std::assert_eq!(view.iter().position(|&byte| byte != 0), None, "{label}: first nonzero viewed byte");
    for (index, byte) in view.iter_mut().enumerate() {
        *byte = (index % 251) as u8 + 1;
    }
    let written: Vec<u8> = (0..size).map(|index| (index % 251) as u8 + 1).collect();
    ::std::assert_eq!(buf.storage[..offset].iter().position(|&byte| byte != 0), None,
        "{label}: first nonzero storage byte before the window");
    ::std::assert_eq!(first_difference(&buf.storage[offset..offset + size], &written), None,
        "{label}: first differing window byte (index, storage, written)");
    ::std::assert_eq!(buf.storage[offset + size..].iter().position(|&byte| byte != 0), None,
        "{label}: first nonzero storage byte after the window");
}

/// What a call did: "returned VALUE" or "panicked: MESSAGE".
fn outcome<T: ::std::fmt::Debug>(call: impl FnOnce() -> T) -> String {
    match ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(call)) {
        Ok(value) => ::std::format!("returned {value:?}"),
        Err(payload) => match payload.downcast::<String>() {
            Ok(text) => ::std::format!("panicked: {text}"),
            Err(payload) => match payload.downcast::<&'static str>() {
                Ok(text) => ::std::format!("panicked: {text}"),
                Err(_) => String::from("panicked with a payload that is not text"),
            },
        },
    }
}

fn start_out_of_range(start: usize, length: usize) -> String {
    ::std::format!("panicked: range start index {start} out of range for slice of length {length}")
}

fn end_out_of_range(end: usize, length: usize) -> String {
    ::std::format!("panicked: range end index {end} out of range for slice of length {length}")
}

fn start_after_end(start: usize, end: usize) -> String {
    ::std::format!("panicked: slice index starts at {start} but ends at {end}")
}
'''
CASES = {
    'every_window_of_twelve_bytes_is_viewed_and_written_in_place': r'''
    let mut buf = buffer(pattern(12), 3, 5);
    assert_mut_window(&mut buf, "offset 3, length 5 of 12 bytes");
    for offset in 0..=12 {
        for len in 0..=12 - offset {
            buf.offset = offset;
            buf.len = len;
            assert_mut_window(&mut buf, &::std::format!("offset {offset}, length {len} of 12 bytes"));
        }
    }
    ''',
    'long_windows_are_viewed_and_written_in_place': r'''
    let mut buf = buffer(pattern(70_000), 4096, 65_536);
    assert_mut_window(&mut buf, "offset 4096, length 65536 of 70000 bytes");
    for (offset, len) in [(0, 70_000), (1, 69_999), (69_999, 1), (250, 251), (251, 4096), (4095, 65_905), (65_536, 4464)] {
        buf.offset = offset;
        buf.len = len;
        assert_mut_window(&mut buf, &::std::format!("offset {offset}, length {len} of 70000 bytes"));
    }
    ''',
    'writes_through_new_buffers_land_at_their_aligned_offset': r'''
    assert_new_buffer_writes(4097);
    for size in [0, 2, 17, 4095, 8191, 8193, 12_289, 65_537, 200_000] {
        assert_new_buffer_writes(size);
    }
    ''',
    'empty_mutable_windows_view_their_offset_and_change_nothing': r'''
    let mut buf = buffer(pattern(9), 9, 0);
    assert_mut_window(&mut buf, "offset 9, length 0 of 9 bytes");
    for offset in 0..9 {
        buf.offset = offset;
        assert_mut_window(&mut buf, &::std::format!("offset {offset}, length 0 of 9 bytes"));
    }
    ::std::assert_eq!(buf.storage, pattern(9), "storage after the calls");
    let mut empty = buffer(Vec::new(), 0, 0);
    let start = empty.storage.as_ptr().addr();
    let view = empty.as_mut_bytes();
    ::std::assert_eq!((view.as_mut_ptr().addr(), view.len()), (start, 0), "empty storage: view address and length");
    ''',
    'mutable_windows_may_end_at_the_length_but_not_in_spare_capacity': r'''
    let mut storage: Vec<u8> = Vec::with_capacity(64);
    storage.extend_from_slice(&pattern(10));
    let mut buf = buffer(storage, 4, 6);
    assert_mut_window(&mut buf, "offset 4, length 6 of 10 bytes with capacity 64");
    for (offset, len) in [(0, 10), (9, 1), (10, 0)] {
        buf.offset = offset;
        buf.len = len;
        assert_mut_window(&mut buf, &::std::format!("offset {offset}, length {len} of 10 bytes with capacity 64"));
    }
    let written = buf.storage.clone();
    for (offset, len) in [(4, 7), (0, 11), (9, 2), (10, 1), (0, 64)] {
        buf.offset = offset;
        buf.len = len;
        ::std::assert_eq!(outcome(|| buf.as_mut_bytes().len()), end_out_of_range(offset + len, 10),
            "offset {offset}, length {len} of 10 bytes with capacity 64");
    }
    ::std::assert_eq!(buf.storage, written, "storage after the refused calls");
    ''',
    'mutable_windows_ending_past_the_length_panic': r'''
    let mut buf = buffer(pattern(4), 0, 5);
    let first = outcome(|| buf.as_mut_bytes().len());
    ::std::assert_eq!(first, end_out_of_range(5, 4), "offset 0, length 5 of 4 bytes");
    for (offset, len) in [(1, 4), (2, 3), (3, 2), (4, 1), (0, 4096), (3, 1 << 40)] {
        buf.offset = offset;
        buf.len = len;
        ::std::assert_eq!(outcome(|| buf.as_mut_bytes().len()), end_out_of_range(offset + len, 4),
            "offset {offset}, length {len} of 4 bytes");
    }
    ::std::assert_eq!(buf.storage, pattern(4), "storage after the calls");
    ''',
    'mutable_windows_starting_past_the_length_panic': r'''
    let mut buf = buffer(pattern(4), 5, 0);
    let first = outcome(|| buf.as_mut_bytes().len());
    ::std::assert_eq!(first, start_out_of_range(5, 4), "offset 5, length 0 of 4 bytes");
    for (offset, len) in [(5, 1), (6, 0), (4097, 3), (1 << 40, 0), (1 << 40, 1 << 40)] {
        buf.offset = offset;
        buf.len = len;
        ::std::assert_eq!(outcome(|| buf.as_mut_bytes().len()), start_out_of_range(offset, 4),
            "offset {offset}, length {len} of 4 bytes");
    }
    ::std::assert_eq!(buf.storage, pattern(4), "storage after the calls");
    ''',
    'extreme_mutable_windows_that_do_not_overflow_panic': r'''
    let mut buf = buffer(pattern(3), usize::MAX / 2, usize::MAX / 2);
    let first = outcome(|| buf.as_mut_bytes().len());
    ::std::assert_eq!(first, start_out_of_range(usize::MAX / 2, 3), "offset usize::MAX / 2, length usize::MAX / 2 of 3 bytes");
    for (offset, len, expected) in [
        (usize::MAX, 0, start_out_of_range(usize::MAX, 3)),
        (0, usize::MAX, end_out_of_range(usize::MAX, 3)),
        (1, usize::MAX - 1, end_out_of_range(usize::MAX, 3)),
        (3, 1 << 63, end_out_of_range((1 << 63) + 3, 3)),
        (1 << 63, (1 << 63) - 1, start_out_of_range(1 << 63, 3)),
    ] {
        buf.offset = offset;
        buf.len = len;
        ::std::assert_eq!(outcome(|| buf.as_mut_bytes().len()), expected, "offset {offset}, length {len} of 3 bytes");
    }
    ::std::assert_eq!(buf.storage, pattern(3), "storage after the calls");
    ''',
    'mutable_windows_whose_end_overflows_panic': r'''
    let mut buf = buffer(pattern(4), usize::MAX, 1);
    let first = outcome(|| buf.as_mut_bytes().len());
    let debug = ::std::cfg!(debug_assertions);
    let expected_first = if debug { ADD_OVERFLOW.to_string() } else { start_out_of_range(usize::MAX, 4) };
    ::std::assert_eq!(first, expected_first, "offset usize::MAX, length 1 of 4 bytes, debug assertions {debug}");
    for (offset, len, wrapped) in [
        (2, usize::MAX, start_after_end(2, 1)),
        (4, usize::MAX - 3, start_after_end(4, 0)),
        (usize::MAX, usize::MAX, start_out_of_range(usize::MAX, 4)),
        (1 << 63, 1 << 63, start_out_of_range(1 << 63, 4)),
    ] {
        buf.offset = offset;
        buf.len = len;
        let expected = if debug { ADD_OVERFLOW.to_string() } else { wrapped };
        ::std::assert_eq!(outcome(|| buf.as_mut_bytes().len()), expected,
            "offset {offset}, length {len} of 4 bytes, debug assertions {debug}");
    }
    ::std::assert_eq!(buf.storage, pattern(4), "storage after the calls");
    ''',
    'mutable_views_follow_the_current_storage_and_fields': r'''
    let mut buf = buffer(pattern(32), 8, 8);
    let start = buf.storage.as_ptr().addr();
    let capacity = buf.storage.capacity();
    let first = buf.as_mut_bytes();
    let first_view = (first.as_mut_ptr().addr(), first.len());
    first[0] = 0xEE;
    first[7] = 0xDD;
    ::std::assert_eq!(first_view, (start + 8, 8), "offset 8, length 8 of 32 bytes: view address and length");
    let second = buf.as_mut_bytes();
    ::std::assert_eq!((second.as_mut_ptr().addr(), second.len()), first_view, "repeated call: view address and length");
    ::std::assert_eq!(&second[..], &[0xEE, 9, 10, 11, 12, 13, 14, 0xDD][..], "repeated call: bytes written through the first view");
    buf.offset = 16;
    buf.len = 16;
    buf.as_mut_bytes().fill(0x11);
    let mut expected = pattern(32);
    expected[8] = 0xEE;
    expected[15] = 0xDD;
    expected[16..].fill(0x11);
    ::std::assert_eq!(first_difference(&buf.storage, &expected), None, "storage after filling offset 16, length 16");
    buf.storage.truncate(20);
    ::std::assert_eq!(outcome(|| buf.as_mut_bytes().len()), end_out_of_range(32, 20),
        "offset 16, length 16 after truncating the storage to 20 bytes");
    ::std::assert_eq!(first_difference(&buf.storage, &expected[..20]), None, "storage after the refused call");
    ::std::assert_eq!((buf.offset, buf.len), (16, 16), "offset and len after the calls");
    ::std::assert_eq!((buf.storage.as_ptr().addr(), buf.storage.capacity()), (start, capacity),
        "storage address and capacity after the calls");
    ''',
}
