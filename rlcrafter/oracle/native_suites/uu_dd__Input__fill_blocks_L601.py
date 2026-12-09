"""Supplemental cases for uu_dd::Input::fill_blocks."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 20800
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::fs::File;
use ::std::io::{Read, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

const FILL: u8 = 0xee;

fn fill_settings(ibs: usize, fullblock: bool, noerror: bool) -> Settings {
    let mut settings = Settings { ibs, ..Settings::default() };
    settings.iflags.fullblock = fullblock;
    settings.iconv.noerror = noerror;
    settings
}

/// A socket whose reads return the given records, one record per read, and then end of file.
fn records(chunks: &[&str]) -> File {
    let mut fds = [0; 2];
    let status = unsafe {
        ::libc::socketpair(::libc::AF_UNIX, ::libc::SOCK_SEQPACKET | ::libc::SOCK_CLOEXEC, 0, fds.as_mut_ptr())
    };
    ::std::assert_eq!(status, 0, "socketpair");
    let reader = File::from(unsafe { OwnedFd::from_raw_fd(fds[0]) });
    let writer = unsafe { OwnedFd::from_raw_fd(fds[1]) };
    for chunk in chunks {
        let sent = unsafe {
            ::libc::send(writer.as_raw_fd(), chunk.as_ptr().cast(), chunk.len(),
                ::libc::MSG_DONTWAIT | ::libc::MSG_NOSIGNAL)
        };
        ::std::assert_eq!(sent, chunk.len() as isize, "queued record {chunk:?}");
    }
    reader
}

/// A stream socket holding `bytes`: after them one read fails with ECONNRESET, and later reads see end of file.
fn reset_after(bytes: &[u8]) -> File {
    let (reader, mut writer) = ::std::os::unix::net::UnixStream::pair().unwrap();
    writer.write_all(bytes).unwrap();
    (&reader).write_all(b"unread by the peer").unwrap();
    ::std::mem::drop(writer);
    File::from(OwnedFd::from(reader))
}

fn regular(dir: &::tempfile::TempDir, bytes: &[u8]) -> File {
    let path = dir.path().join("input");
    ::std::fs::write(&path, bytes).unwrap();
    File::open(&path).unwrap()
}

/// ((reads_complete, reads_partial, records_truncated, bytes_total), filled length) of one fill.
fn fill(input: &mut Input<'_>, buffer: &mut [u8], pad: u8, label: &str) -> ((u64, u64, u32, u64), usize) {
    match input.fill_blocks(buffer, pad) {
        Ok((stat, size)) => ((stat.reads_complete, stat.reads_partial, stat.records_truncated, stat.bytes_total), size),
        Err(error) => ::std::panic!("{label}: fill_blocks failed: {error}"),
    }
}

fn fill_error(input: &mut Input<'_>, buffer: &mut [u8], pad: u8, label: &str) -> ::std::io::Error {
    match input.fill_blocks(buffer, pad) {
        Ok((stat, size)) => ::std::panic!("{label}: fill_blocks returned Ok after {} bytes, size {size}", stat.bytes_total),
        Err(error) => error,
    }
}

fn remaining(input: &mut Input<'_>) -> Vec<u8> {
    let mut bytes = Vec::new();
    match &mut input.src {
        Source::File(file) => file.read_to_end(&mut bytes).unwrap(),
        _ => ::std::panic!("the source is not Source::File"),
    };
    bytes
}
'''
CASES = {
    'short_records_are_padded_and_the_fill_continues': r'''
    let settings = fill_settings(4, false, false);
    for pad in [b'_', 0x00, 0xff] {
        let label = ::std::format!("pad {pad:#04x}");
        let mut input = Input { src: Source::File(records(&["ab", "cdef", "g"])), settings: &settings };
        let mut buffer = [FILL; 12];
        ::std::assert_eq!(fill(&mut input, &mut buffer, pad, &label), ((1, 2, 0, 7), 12), "{label}: counts and size");
        ::std::assert_eq!(buffer, [b'a', b'b', pad, pad, b'c', b'd', b'e', b'f', b'g', pad, pad, pad],
            "{label}: buffer");
        ::std::assert_eq!(fill(&mut input, &mut buffer, pad, &label), ((0, 0, 0, 0), 0),
            "{label}: fill at end of file");
    }
    ''',
    'a_zero_byte_read_stops_without_padding_the_block': r'''
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(records(&["abcd", "", "efgh", "ij"])), settings: &settings };
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "first fill"), ((1, 0, 0, 4), 4),
        "first fill: counts and size");
    ::std::assert_eq!(&buffer, b"abcd\xee\xee\xee\xee\xee\xee\xee\xee", "first fill: buffer");
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "second fill"), ((1, 1, 0, 6), 8),
        "second fill: counts and size");
    ::std::assert_eq!(&buffer, b"efghij__\xee\xee\xee\xee", "second fill: buffer");
    ''',
    'regular_file_end_pads_the_last_block_and_stops': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(regular(&dir, b"abcdefghij")), settings: &settings };
    let mut buffer = [FILL; 16];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'.', "ten bytes"), ((2, 1, 0, 10), 12),
        "ten bytes: counts and size");
    ::std::assert_eq!(&buffer, b"abcdefghij..\xee\xee\xee\xee", "ten bytes: buffer");
    let mut input = Input { src: Source::File(regular(&dir, b"abcdefgh")), settings: &settings };
    let mut buffer = [FILL; 16];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'.', "eight bytes"), ((2, 0, 0, 8), 8),
        "eight bytes: counts and size");
    ::std::assert_eq!(&buffer, b"abcdefgh\xee\xee\xee\xee\xee\xee\xee\xee", "eight bytes: buffer");
    ''',
    'a_final_block_shorter_than_ibs_counts_complete_and_the_size_passes_the_buffer': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(regular(&dir, b"abcdefghijklmnopqrst")), settings: &settings };
    let mut buffer = [FILL; 10];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "first fill"), ((3, 0, 0, 10), 12),
        "first fill: counts and size");
    ::std::assert_eq!(&buffer, b"abcdefghij", "first fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "second fill"), ((3, 0, 0, 10), 12),
        "second fill: counts and size");
    ::std::assert_eq!(&buffer, b"klmnopqrst", "second fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "third fill"), ((0, 0, 0, 0), 0),
        "third fill: counts and size");
    let mut input = Input { src: Source::File(records(&["abcd", "efgh", "i"])), settings: &settings };
    let mut buffer = [FILL; 10];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "short final record"), ((2, 1, 0, 9), 12),
        "short final record: counts and size");
    ::std::assert_eq!(&buffer, b"abcdefghi_", "short final record: buffer");
    ''',
    'ibs_larger_than_the_buffer_fills_one_block': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(8, false, false);
    let mut input = Input { src: Source::File(regular(&dir, b"abcdefgh")), settings: &settings };
    let mut buffer = [FILL; 5];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "first fill"), ((1, 0, 0, 5), 8),
        "first fill: counts and size");
    ::std::assert_eq!(&buffer, b"abcde", "first fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "second fill"), ((0, 1, 0, 3), 8),
        "second fill: counts and size");
    ::std::assert_eq!(&buffer, b"fgh__", "second fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "third fill"), ((0, 0, 0, 0), 0),
        "third fill: counts and size");
    ::std::assert_eq!(&buffer, b"fgh__", "third fill: buffer");
    ''',
    'an_empty_buffer_reads_nothing': r'''
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(records(&["abcd"])), settings: &settings };
    ::std::assert_eq!(fill(&mut input, &mut [], b'_', "empty buffer"), ((0, 0, 0, 0), 0),
        "empty buffer: counts and size");
    let mut buffer = [FILL; 4];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "next fill"), ((1, 0, 0, 4), 4),
        "next fill: counts and size");
    ::std::assert_eq!(&buffer, b"abcd", "next fill: buffer");
    let dir = ::tempfile::tempdir().unwrap();
    let mut input = Input { src: Source::File(regular(&dir, b"xyz")), settings: &settings };
    ::std::assert_eq!(fill(&mut input, &mut [], b'_', "empty buffer on a file"), ((0, 0, 0, 0), 0),
        "empty buffer on a file: counts and size");
    ::std::assert_eq!(remaining(&mut input), b"xyz", "file bytes after the empty fill");
    ''',
    'fullblock_fills_each_block_across_short_reads': r'''
    let settings = fill_settings(4, true, false);
    let mut input = Input { src: Source::File(records(&["a", "bc", "d", "efg"])), settings: &settings };
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'.', "fullblock fill"), ((1, 1, 0, 7), 8),
        "fullblock fill: counts and size");
    ::std::assert_eq!(&buffer, b"abcdefg.\xee\xee\xee\xee", "fullblock fill: buffer");
    ''',
    'ibs_one_never_pads': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(1, false, false);
    let mut input = Input { src: Source::File(regular(&dir, b"xyz")), settings: &settings };
    let mut buffer = [FILL; 5];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "ibs=1 fill"), ((3, 0, 0, 3), 3),
        "ibs=1 fill: counts and size");
    ::std::assert_eq!(&buffer, b"xyz\xee\xee", "ibs=1 fill: buffer");
    ''',
    'read_errors_propagate': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(File::open(dir.path()).unwrap()), settings: &settings };
    let mut buffer = [FILL; 8];
    let error = fill_error(&mut input, &mut buffer, b'_', "directory");
    ::std::assert_eq!(error.raw_os_error(), Some(::libc::EISDIR), "directory: raw OS error");
    ::std::assert_eq!(buffer, [FILL; 8], "directory: buffer");
    let mut input = Input { src: Source::File(reset_after(b"abcd")), settings: &settings };
    let error = fill_error(&mut input, &mut buffer, b'_', "reset after one block");
    ::std::assert_eq!(error.raw_os_error(), Some(::libc::ECONNRESET), "reset after one block: raw OS error");
    ::std::assert_eq!(&buffer, b"abcd\xee\xee\xee\xee", "reset after one block: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'_', "fill after the reset"), ((0, 0, 0, 0), 0),
        "fill after the reset: counts and size");
    ''',
    'noerror_ends_the_fill_at_a_failed_read': r'''
    for (label, fullblock) in [("noerror", false), ("fullblock noerror", true)] {
        let settings = fill_settings(4, fullblock, true);
        let mut input = Input { src: Source::File(reset_after(b"abcdef")), settings: &settings };
        let mut buffer = [FILL; 12];
        ::std::assert_eq!(fill(&mut input, &mut buffer, b'#', label), ((1, 1, 0, 6), 8), "{label}: counts and size");
        ::std::assert_eq!(&buffer, b"abcdef##\xee\xee\xee\xee", "{label}: buffer");
        ::std::assert_eq!(fill(&mut input, &mut buffer, b'#', label), ((0, 0, 0, 0), 0), "{label}: fill at end of file");
    }
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(4, false, true);
    let mut input = Input { src: Source::File(File::open(dir.path()).unwrap()), settings: &settings };
    let mut buffer = [FILL; 8];
    ::std::assert_eq!(fill(&mut input, &mut buffer, b'#', "noerror fill of a directory"), ((0, 0, 0, 0), 0),
        "noerror fill of a directory: counts and size");
    ::std::assert_eq!(buffer, [FILL; 8], "noerror fill of a directory: buffer");
    ''',
}
