"""Supplemental cases for uu_dd::Input::fill_consecutive."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 19148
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

/// (reads_complete, reads_partial, records_truncated, bytes_total) of one fill.
fn fill(input: &mut Input<'_>, buffer: &mut [u8], label: &str) -> (u64, u64, u32, u64) {
    match input.fill_consecutive(buffer) {
        Ok(stat) => (stat.reads_complete, stat.reads_partial, stat.records_truncated, stat.bytes_total),
        Err(error) => ::std::panic!("{label}: fill_consecutive failed: {error}"),
    }
}

fn fill_error(input: &mut Input<'_>, buffer: &mut [u8], label: &str) -> ::std::io::Error {
    match input.fill_consecutive(buffer) {
        Ok(stat) => ::std::panic!("{label}: fill_consecutive returned Ok after {} bytes", stat.bytes_total),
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
    'whole_chunks_count_as_complete_records': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(regular(&dir, b"abcdefghijkl")), settings: &settings };
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "first fill"), (3, 0, 0, 12), "first fill: counts");
    ::std::assert_eq!(&buffer, b"abcdefghijkl", "first fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, "fill at end of file"), (0, 0, 0, 0),
        "fill at end of file: counts");
    ::std::assert_eq!(&buffer, b"abcdefghijkl", "fill at end of file: buffer");
    ''',
    'a_last_chunk_shorter_than_ibs_counts_as_partial': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(regular(&dir, b"abcdefghijklmnopqrst")), settings: &settings };
    let mut buffer = [FILL; 10];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "first fill"), (2, 1, 0, 10), "first fill: counts");
    ::std::assert_eq!(&buffer, b"abcdefghij", "first fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, "second fill"), (2, 1, 0, 10), "second fill: counts");
    ::std::assert_eq!(&buffer, b"klmnopqrst", "second fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, "third fill"), (0, 0, 0, 0), "third fill: counts");
    ''',
    'ibs_larger_than_the_buffer_reads_one_partial_record': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(8, false, false);
    let mut input = Input { src: Source::File(regular(&dir, b"abcdefgh")), settings: &settings };
    let mut buffer = [FILL; 5];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "first fill"), (0, 1, 0, 5), "first fill: counts");
    ::std::assert_eq!(&buffer, b"abcde", "first fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, "second fill"), (0, 1, 0, 3), "second fill: counts");
    ::std::assert_eq!(&buffer, b"fghde", "second fill: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, "third fill"), (0, 0, 0, 0), "third fill: counts");
    ''',
    'a_short_read_ends_the_fill_and_leaves_later_records_unread': r'''
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(records(&["abcd", "ef", "ghij", "kl", "mnop"])), settings: &settings };
    let mut buffer = [FILL; 16];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "first fill"), (1, 1, 0, 6), "first fill: counts");
    ::std::assert_eq!(&buffer[..6], b"abcdef", "first fill: bytes read");
    ::std::assert_eq!(buffer[6..], [FILL; 10], "first fill: rest of the buffer");
    let mut buffer = [FILL; 16];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "second fill"), (1, 1, 0, 6), "second fill: counts");
    ::std::assert_eq!(&buffer[..6], b"ghijkl", "second fill: bytes read");
    ::std::assert_eq!(buffer[6..], [FILL; 10], "second fill: rest of the buffer");
    let mut buffer = [FILL; 16];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "third fill"), (1, 0, 0, 4), "third fill: counts");
    ::std::assert_eq!(&buffer[..4], b"mnop", "third fill: bytes read");
    ::std::assert_eq!(buffer[4..], [FILL; 12], "third fill: rest of the buffer");
    ''',
    'a_zero_byte_read_ends_the_fill_before_later_records': r'''
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(records(&["abcd", "", "efgh", "ijkl"])), settings: &settings };
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "first fill"), (1, 0, 0, 4), "first fill: counts");
    ::std::assert_eq!(&buffer[..4], b"abcd", "first fill: bytes read");
    ::std::assert_eq!(buffer[4..], [FILL; 8], "first fill: rest of the buffer");
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "second fill"), (2, 0, 0, 8), "second fill: counts");
    ::std::assert_eq!(&buffer[..8], b"efghijkl", "second fill: bytes read");
    ::std::assert_eq!(buffer[8..], [FILL; 4], "second fill: rest of the buffer");
    ''',
    'an_empty_buffer_reads_nothing': r'''
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(records(&["abcd"])), settings: &settings };
    ::std::assert_eq!(fill(&mut input, &mut [], "empty buffer"), (0, 0, 0, 0), "empty buffer: counts");
    let mut buffer = [FILL; 4];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "next fill"), (1, 0, 0, 4), "next fill: counts");
    ::std::assert_eq!(&buffer, b"abcd", "next fill: buffer");
    let dir = ::tempfile::tempdir().unwrap();
    let mut input = Input { src: Source::File(regular(&dir, b"xyz")), settings: &settings };
    ::std::assert_eq!(fill(&mut input, &mut [], "empty buffer on a file"), (0, 0, 0, 0),
        "empty buffer on a file: counts");
    ::std::assert_eq!(remaining(&mut input), b"xyz", "file bytes after the empty fill");
    ''',
    'fullblock_combines_short_reads_into_complete_records': r'''
    let settings = fill_settings(4, true, false);
    let mut input = Input { src: Source::File(records(&["ab", "cd", "e", "fgh", "ij"])), settings: &settings };
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "fullblock fill"), (2, 1, 0, 10), "fullblock fill: counts");
    ::std::assert_eq!(&buffer[..10], b"abcdefghij", "fullblock fill: bytes read");
    ::std::assert_eq!(buffer[10..], [FILL; 2], "fullblock fill: rest of the buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, "fill at end of file"), (0, 0, 0, 0),
        "fill at end of file: counts");
    ''',
    'ibs_one_counts_every_byte_as_a_record': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(1, false, false);
    let mut input = Input { src: Source::File(regular(&dir, b"xyz")), settings: &settings };
    let mut buffer = [FILL; 5];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "ibs=1 fill"), (3, 0, 0, 3), "ibs=1 fill: counts");
    ::std::assert_eq!(&buffer, b"xyz\xee\xee", "ibs=1 fill: buffer");
    let mut input = Input { src: Source::File(records(&["a", "", "b"])), settings: &settings };
    let mut buffer = [FILL; 3];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "ibs=1 records"), (1, 0, 0, 1), "ibs=1 records: counts");
    ::std::assert_eq!(&buffer, b"a\xee\xee", "ibs=1 records: buffer");
    ''',
    'read_errors_propagate': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = fill_settings(4, false, false);
    let mut input = Input { src: Source::File(File::open(dir.path()).unwrap()), settings: &settings };
    let mut buffer = [FILL; 8];
    let error = fill_error(&mut input, &mut buffer, "directory");
    ::std::assert_eq!(error.raw_os_error(), Some(::libc::EISDIR), "directory: raw OS error");
    ::std::assert_eq!(buffer, [FILL; 8], "directory: buffer");
    let mut input = Input { src: Source::File(reset_after(b"abcd")), settings: &settings };
    let error = fill_error(&mut input, &mut buffer, "reset after one record");
    ::std::assert_eq!(error.raw_os_error(), Some(::libc::ECONNRESET), "reset after one record: raw OS error");
    ::std::assert_eq!(&buffer, b"abcd\xee\xee\xee\xee", "reset after one record: buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, "fill after the reset"), (0, 0, 0, 0),
        "fill after the reset: counts");
    ''',
    'noerror_ends_the_fill_at_a_failed_read': r'''
    let noerror = fill_settings(4, false, true);
    let mut input = Input { src: Source::File(reset_after(b"abcd")), settings: &noerror };
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "noerror fill"), (1, 0, 0, 4), "noerror fill: counts");
    ::std::assert_eq!(&buffer[..4], b"abcd", "noerror fill: bytes read");
    ::std::assert_eq!(buffer[4..], [FILL; 8], "noerror fill: rest of the buffer");
    ::std::assert_eq!(fill(&mut input, &mut buffer, "noerror fill at end of file"), (0, 0, 0, 0),
        "noerror fill at end of file: counts");
    let both = fill_settings(4, true, true);
    let mut input = Input { src: Source::File(reset_after(b"abcdef")), settings: &both };
    let mut buffer = [FILL; 12];
    ::std::assert_eq!(fill(&mut input, &mut buffer, "fullblock noerror fill"), (1, 1, 0, 6),
        "fullblock noerror fill: counts");
    ::std::assert_eq!(&buffer[..6], b"abcdef", "fullblock noerror fill: bytes read");
    ::std::assert_eq!(buffer[6..], [FILL; 6], "fullblock noerror fill: rest of the buffer");
    let dir = ::tempfile::tempdir().unwrap();
    let mut input = Input { src: Source::File(File::open(dir.path()).unwrap()), settings: &noerror };
    ::std::assert_eq!(fill(&mut input, &mut buffer, "noerror fill of a directory"), (0, 0, 0, 0),
        "noerror fill of a directory: counts");
    ''',
}
