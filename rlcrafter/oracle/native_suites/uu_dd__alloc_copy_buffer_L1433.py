"""Supplemental cases for uu_dd::alloc_copy_buffer."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 49985
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

static ZERO_PAGE: [u8; 4096] = [0; 4096];

/// The index of the first nonzero byte, compared a page at a time.
fn first_nonzero(bytes: &[u8]) -> Option<usize> {
    let page = bytes.chunks(4096).position(|chunk| chunk != &ZERO_PAGE[..chunk.len()])?;
    let start = page * 4096;
    bytes[start..].iter().position(|&byte| byte != 0).map(|index| start + index)
}

/// The vector a call returned, or a panic naming the error it returned instead.
fn allocated(result: ::std::io::Result<Vec<u8>>, label: &str) -> Vec<u8> {
    match result {
        Ok(buffer) => buffer,
        Err(error) => ::std::panic!("{label}: returned the error {error:?}"),
    }
}

/// Checks that a call returned `size` zero bytes with a capacity of exactly `size`.
fn assert_zeroed(result: ::std::io::Result<Vec<u8>>, size: usize, label: &str) -> Vec<u8> {
    let buffer = allocated(result, label);
    ::std::assert_eq!(buffer.len(), size, "{label}: length");
    ::std::assert_eq!(buffer.capacity(), size, "{label}: capacity");
    ::std::assert_eq!(first_nonzero(&buffer), None, "{label}: first nonzero byte");
    buffer
}

fn assert_out_of_memory(result: ::std::io::Result<Vec<u8>>, label: &str) {
    let error = match result {
        Ok(buffer) => ::std::panic!("{label}: returned a buffer of {} bytes", buffer.len()),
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
    'every_size_through_4352_bytes_is_exact_and_zeroed': r'''
    assert_zeroed(alloc_copy_buffer(4352), 4352, "alloc_copy_buffer(4352)");
    for size in 0..4352 {
        assert_zeroed(alloc_copy_buffer(size), size, &::std::format!("alloc_copy_buffer({size})"));
    }
    ''',
    'page_multiples_and_allocator_thresholds_are_exact_and_zeroed': r'''
    assert_zeroed(alloc_copy_buffer(131_072), 131_072, "alloc_copy_buffer(131072)");
    for size in [8191, 8192, 8193, 32_768, 65_535, 65_536, 65_537, 131_071, 131_073, 262_144,
                 1 << 20, (1 << 20) + 13, (3 << 20) + 1, 1 << 24] {
        assert_zeroed(alloc_copy_buffer(size), size, &::std::format!("alloc_copy_buffer({size})"));
    }
    ''',
    'a_one_gibibyte_buffer_is_returned_whole': r'''
    let buffer = allocated(alloc_copy_buffer(1 << 30), "alloc_copy_buffer(1073741824)");
    ::std::assert_eq!(buffer.len(), 1 << 30, "length");
    ::std::assert_eq!(buffer.capacity(), 1 << 30, "capacity");
    let nonzero = (0..buffer.len()).step_by(1 << 20).chain([buffer.len() - 1]).find(|&index| buffer[index] != 0);
    ::std::assert_eq!(nonzero, None, "first nonzero byte among every 1048576th and the last");
    ''',
    'memory_reused_after_a_dirty_buffer_is_dropped_is_zeroed': r'''
    let mut dirty = assert_zeroed(alloc_copy_buffer(4096), 4096, "alloc_copy_buffer(4096)");
    dirty.fill(0xA5);
    ::std::mem::drop(dirty);
    assert_zeroed(alloc_copy_buffer(4096), 4096, "alloc_copy_buffer(4096) after dropping a dirty buffer");
    for size in [24, 100, 1000, 4097, 30_000, 70_000, 200_000, 1 << 20] {
        let label = ::std::format!("alloc_copy_buffer({size})");
        let mut dirty = assert_zeroed(alloc_copy_buffer(size), size, &label);
        dirty.fill(0xA5);
        ::std::mem::drop(dirty);
        assert_zeroed(alloc_copy_buffer(size), size, &::std::format!("{label} after dropping a dirty buffer"));
    }
    ''',
    'simultaneous_buffers_are_disjoint_and_independent': r'''
    let mut first = assert_zeroed(alloc_copy_buffer(4096), 4096, "first alloc_copy_buffer(4096)");
    let mut second = assert_zeroed(alloc_copy_buffer(4096), 4096, "second alloc_copy_buffer(4096)");
    let mut third = assert_zeroed(alloc_copy_buffer(1), 1, "alloc_copy_buffer(1)");
    let mut fourth = assert_zeroed(alloc_copy_buffer(300_000), 300_000, "alloc_copy_buffer(300000)");
    let ranges: Vec<(usize, usize)> = [&first, &second, &third, &fourth].iter()
        .map(|buffer| (buffer.as_ptr().addr(), buffer.as_ptr().addr() + buffer.len())).collect();
    for (left, &(left_start, left_end)) in ranges.iter().enumerate() {
        for &(right_start, right_end) in &ranges[left + 1..] {
            ::std::assert!(left_end <= right_start || right_end <= left_start,
                "buffer {left_start:#x}..{left_end:#x} overlaps buffer {right_start:#x}..{right_end:#x}");
        }
    }
    first.fill(1);
    second.fill(2);
    third.fill(3);
    fourth.fill(4);
    for (label, buffer, value) in [("first", &first, 1), ("second", &second, 2), ("third", &third, 3), ("fourth", &fourth, 4)] {
        ::std::assert_eq!(buffer.iter().position(|&byte| byte != value), None,
            "{label} buffer: first byte other than {value} after filling every buffer");
    }
    ''',
    'sizes_beyond_isize_max_report_out_of_memory': r'''
    const LIMIT: usize = isize::MAX as usize;
    assert_out_of_memory(alloc_copy_buffer(LIMIT + 1), "alloc_copy_buffer(isize::MAX + 1)");
    for size in [LIMIT + 2, (1 << 63) + (1 << 62), usize::MAX - 4096, usize::MAX - 1] {
        assert_out_of_memory(alloc_copy_buffer(size), &::std::format!("alloc_copy_buffer({size})"));
    }
    ''',
    'sizes_the_allocator_cannot_provide_report_out_of_memory': r'''
    const LIMIT: usize = isize::MAX as usize;
    assert_out_of_memory(alloc_copy_buffer(LIMIT), "alloc_copy_buffer(isize::MAX)");
    for size in [LIMIT - 4096, 1 << 62, 1 << 56, (1 << 48) + 1, 1 << 48] {
        assert_out_of_memory(alloc_copy_buffer(size), &::std::format!("alloc_copy_buffer({size})"));
    }
    ''',
    'refused_requests_leave_later_requests_working': r'''
    assert_out_of_memory(alloc_copy_buffer(usize::MAX - 1), "alloc_copy_buffer(usize::MAX - 1)");
    assert_zeroed(alloc_copy_buffer(65_536), 65_536, "alloc_copy_buffer(65536) after a refused request");
    assert_out_of_memory(alloc_copy_buffer(1 << 48), "alloc_copy_buffer(1 << 48)");
    assert_zeroed(alloc_copy_buffer(5), 5, "alloc_copy_buffer(5) after a refused request");
    assert_out_of_memory(alloc_copy_buffer(isize::MAX as usize), "alloc_copy_buffer(isize::MAX)");
    assert_zeroed(alloc_copy_buffer(0), 0, "alloc_copy_buffer(0) after a refused request");
    assert_zeroed(alloc_copy_buffer(3 << 20), 3 << 20, "alloc_copy_buffer(3145728) after a refused request");
    ''',
}
