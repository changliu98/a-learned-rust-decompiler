"""Supplemental cases for uu_dd::AlignedBuf::new."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 6209
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const ALIGNMENT: usize = 4096;
static ZERO_PAGE: [u8; ALIGNMENT] = [0; ALIGNMENT];

/// The index of the first nonzero byte, compared a page at a time.
fn first_nonzero(bytes: &[u8]) -> Option<usize> {
    let page = bytes.chunks(ALIGNMENT).position(|chunk| chunk != &ZERO_PAGE[..chunk.len()])?;
    let start = page * ALIGNMENT;
    bytes[start..].iter().position(|&byte| byte != 0).map(|index| start + index)
}

/// The buffer a call returned, or a panic naming the error it returned instead.
fn created(result: ::std::io::Result<AlignedBuf>, label: &str) -> AlignedBuf {
    match result {
        Ok(buf) => buf,
        Err(error) => ::std::panic!("{label}: returned the error {error:?}"),
    }
}

/// Checks the fields of `AlignedBuf::new(size)`: `size + 4096` storage bytes of exact capacity,
/// the distance from the storage address to the next multiple of 4096 as `offset`, and `size` as `len`.
fn assert_layout(buf: &AlignedBuf, size: usize, label: &str) {
    let start = buf.storage.as_ptr().addr();
    ::std::assert_eq!(buf.len, size, "{label}: len");
    ::std::assert_eq!(buf.storage.len(), size + ALIGNMENT, "{label}: storage length");
    ::std::assert_eq!(buf.storage.capacity(), size + ALIGNMENT, "{label}: storage capacity");
    ::std::assert_eq!(buf.offset, (ALIGNMENT - start % ALIGNMENT) % ALIGNMENT,
        "{label}: offset for storage address {start:#x}");
    ::std::assert_eq!(start.wrapping_add(buf.offset) % ALIGNMENT, 0, "{label}: window address modulo 4096");
}

/// Checks a successful `AlignedBuf::new(size)`, including every storage byte being zero.
fn assert_zeroed_layout(result: ::std::io::Result<AlignedBuf>, size: usize, label: &str) -> AlignedBuf {
    let buf = created(result, label);
    assert_layout(&buf, size, label);
    ::std::assert_eq!(first_nonzero(&buf.storage), None, "{label}: first nonzero storage byte");
    buf
}

fn assert_out_of_memory(result: ::std::io::Result<AlignedBuf>, label: &str) {
    let error = match result {
        Ok(buf) => ::std::panic!("{label}: returned a buffer of {} storage bytes", buf.storage.len()),
        Err(error) => error,
    };
    ::std::assert_eq!(error.kind(), ::std::io::ErrorKind::OutOfMemory, "{label}: error kind");
    ::std::assert_eq!(error.to_string(), "out of memory", "{label}: error text");
    ::std::assert_eq!(::std::format!("{error:?}"), "Kind(OutOfMemory)", "{label}: error debug text");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    ::std::assert!(error.get_ref().is_none(), "{label}: inner error {:?}", error.get_ref());
}
'''
CASES = {
    'every_size_through_4200_bytes_has_the_layout_and_zero_storage': r'''
    assert_zeroed_layout(AlignedBuf::new(4200), 4200, "AlignedBuf::new(4200)");
    for size in 0..4200 {
        assert_zeroed_layout(AlignedBuf::new(size), size, &::std::format!("AlignedBuf::new({size})"));
    }
    ''',
    'page_multiples_and_allocator_thresholds_have_the_layout_and_zero_storage': r'''
    assert_zeroed_layout(AlignedBuf::new(126_976), 126_976, "AlignedBuf::new(126976)");
    for size in [8191, 8192, 8193, 12_288, 61_440, 65_535, 65_536, 126_975, 126_977, 131_072, 262_144,
                 1 << 20, (1 << 20) + 13, (3 << 20) + 1] {
        assert_zeroed_layout(AlignedBuf::new(size), size, &::std::format!("AlignedBuf::new({size})"));
    }
    ''',
    'large_sizes_have_the_layout_and_sampled_zero_storage': r'''
    let first = created(AlignedBuf::new(1 << 24), "AlignedBuf::new(16777216)");
    assert_layout(&first, 1 << 24, "AlignedBuf::new(16777216)");
    ::std::mem::drop(first);
    for size in [(1 << 26) + 1, 1 << 28] {
        let label = ::std::format!("AlignedBuf::new({size})");
        let buf = created(AlignedBuf::new(size), &label);
        assert_layout(&buf, size, &label);
        let last = buf.storage.len() - 1;
        let nonzero = (0..buf.storage.len()).step_by(1 << 16).chain([buf.offset, buf.offset + size - 1, last])
            .find(|&index| buf.storage[index] != 0);
        ::std::assert_eq!(nonzero, None, "{label}: first nonzero byte among every 65536th, the window ends and the last");
    }
    ''',
    'sizes_whose_total_overflows_return_out_of_memory': r'''
    assert_out_of_memory(AlignedBuf::new(usize::MAX - 4095), "AlignedBuf::new(usize::MAX - 4095)");
    for below in [0, 1, 2, 2048, 4094] {
        assert_out_of_memory(AlignedBuf::new(usize::MAX - below), &::std::format!("AlignedBuf::new(usize::MAX - {below})"));
    }
    ''',
    'totals_beyond_isize_max_return_out_of_memory': r'''
    const LIMIT: usize = isize::MAX as usize;
    assert_out_of_memory(AlignedBuf::new(LIMIT - 4095), "AlignedBuf::new(isize::MAX - 4095)");
    for size in [LIMIT - 4094, LIMIT, LIMIT + 1, (1 << 63) + (1 << 62), usize::MAX - 8192, usize::MAX - 4096] {
        assert_out_of_memory(AlignedBuf::new(size), &::std::format!("AlignedBuf::new({size})"));
    }
    ''',
    'totals_the_allocator_cannot_provide_return_out_of_memory': r'''
    const LIMIT: usize = isize::MAX as usize;
    assert_out_of_memory(AlignedBuf::new(LIMIT - 4096), "AlignedBuf::new(isize::MAX - 4096)");
    for size in [(1 << 62) - 4096, 1 << 62, 1 << 56, (1 << 48) - 4096, 1 << 48] {
        assert_out_of_memory(AlignedBuf::new(size), &::std::format!("AlignedBuf::new({size})"));
    }
    ''',
    'buffers_created_after_a_dirty_buffer_is_dropped_are_zeroed': r'''
    let mut dirty = assert_zeroed_layout(AlignedBuf::new(4096), 4096, "AlignedBuf::new(4096)");
    dirty.storage.fill(0xA5);
    ::std::mem::drop(dirty);
    assert_zeroed_layout(AlignedBuf::new(4096), 4096, "AlignedBuf::new(4096) after dropping a dirty buffer");
    for size in [0, 100, 30_000, 200_000, 1 << 20] {
        let label = ::std::format!("AlignedBuf::new({size})");
        let mut dirty = assert_zeroed_layout(AlignedBuf::new(size), size, &label);
        dirty.storage.fill(0xA5);
        ::std::mem::drop(dirty);
        assert_zeroed_layout(AlignedBuf::new(size), size, &::std::format!("{label} after dropping a dirty buffer"));
    }
    ''',
    'simultaneous_buffers_have_disjoint_storage': r'''
    let mut first = assert_zeroed_layout(AlignedBuf::new(4096), 4096, "first AlignedBuf::new(4096)");
    let mut second = assert_zeroed_layout(AlignedBuf::new(4096), 4096, "second AlignedBuf::new(4096)");
    let mut third = assert_zeroed_layout(AlignedBuf::new(1), 1, "AlignedBuf::new(1)");
    let mut fourth = assert_zeroed_layout(AlignedBuf::new(300_000), 300_000, "AlignedBuf::new(300000)");
    let ranges: Vec<(usize, usize)> = [&first, &second, &third, &fourth].iter()
        .map(|buf| (buf.storage.as_ptr().addr(), buf.storage.as_ptr().addr() + buf.storage.len())).collect();
    for (left, &(left_start, left_end)) in ranges.iter().enumerate() {
        for &(right_start, right_end) in &ranges[left + 1..] {
            ::std::assert!(left_end <= right_start || right_end <= left_start,
                "storage {left_start:#x}..{left_end:#x} overlaps storage {right_start:#x}..{right_end:#x}");
        }
    }
    first.storage.fill(1);
    second.storage.fill(2);
    third.storage.fill(3);
    fourth.storage.fill(4);
    for (label, buf, value) in [("first", &first, 1), ("second", &second, 2), ("third", &third, 3), ("fourth", &fourth, 4)] {
        ::std::assert_eq!(buf.storage.iter().position(|&byte| byte != value), None,
            "{label} buffer: first byte other than {value} after filling every buffer");
    }
    ''',
}
