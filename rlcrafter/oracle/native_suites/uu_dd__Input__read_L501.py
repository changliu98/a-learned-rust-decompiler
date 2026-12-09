"""Supplemental cases for uu_dd::Input::read (the Read implementation of Input)."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 17052
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

const FILL: u8 = 0xee;

fn read_settings(fullblock: bool, noerror: bool) -> Settings {
    let mut settings = Settings { ibs: 4, ..Settings::default() };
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

fn read_into(input: &mut Input<'_>, buffer: &mut [u8], label: &str) -> usize {
    match input.read(buffer) {
        Ok(count) => count,
        Err(error) => ::std::panic!("{label}: read failed: {error}"),
    }
}

fn read_error(input: &mut Input<'_>, buffer: &mut [u8], label: &str) -> ::std::io::Error {
    match input.read(buffer) {
        Ok(count) => ::std::panic!("{label}: read returned Ok({count})"),
        Err(error) => error,
    }
}
'''
CASES = {
    'plain_reads_return_one_source_read_each': r'''
    let settings = read_settings(false, false);
    let mut input = Input { src: Source::File(records(&["ab", "cdef", "g"])), settings: &settings };
    let mut buffer = [FILL; 8];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "first read"), 2, "first read: count");
    ::std::assert_eq!(&buffer, b"ab\xee\xee\xee\xee\xee\xee", "first read: buffer");
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "second read"), 4, "second read: count");
    ::std::assert_eq!(&buffer, b"cdef\xee\xee\xee\xee", "second read: buffer");
    let mut buffer = [FILL; 8];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "third read"), 1, "third read: count");
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "read at end of file"), 0, "read at end of file: count");
    ::std::assert_eq!(&buffer, b"g\xee\xee\xee\xee\xee\xee\xee", "buffer after end of file");
    ''',
    'fullblock_repeats_reads_until_the_buffer_is_full': r'''
    let settings = read_settings(true, false);
    let mut input = Input { src: Source::File(records(&["ab", "cd", "ef", "gh", "i"])), settings: &settings };
    let mut buffer = [FILL; 6];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "first fullblock read"), 6, "first fullblock read: count");
    ::std::assert_eq!(&buffer, b"abcdef", "first fullblock read: buffer");
    let mut buffer = [FILL; 6];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "second fullblock read"), 3, "second fullblock read: count");
    ::std::assert_eq!(&buffer, b"ghi\xee\xee\xee", "second fullblock read: buffer");
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "read at end of file"), 0, "read at end of file: count");
    ::std::assert_eq!(&buffer, b"ghi\xee\xee\xee", "buffer after end of file");
    ''',
    'zero_byte_records_end_a_fullblock_read': r'''
    let settings = read_settings(true, false);
    let mut input = Input { src: Source::File(records(&["ab", "", "cd", "", "", "ef"])), settings: &settings };
    let mut seen = Vec::new();
    for label in ["read 1", "read 2", "read 3", "read 4", "read 5"] {
        let mut buffer = [FILL; 8];
        let count = read_into(&mut input, &mut buffer, label);
        seen.push((count, buffer[..2].to_vec(), buffer[2..].iter().all(|&byte| byte == FILL)));
    }
    ::std::assert_eq!(seen, [
        (2, b"ab".to_vec(), true),
        (2, b"cd".to_vec(), true),
        (0, ::std::vec![FILL, FILL], true),
        (2, b"ef".to_vec(), true),
        (0, ::std::vec![FILL, FILL], true),
    ], "counts, first two bytes and untouched rest of each read");
    ''',
    'regular_files_read_the_same_with_and_without_fullblock': r'''
    let dir = ::tempfile::tempdir().unwrap();
    for fullblock in [false, true] {
        let settings = read_settings(fullblock, false);
        let mut input = Input { src: Source::File(regular(&dir, b"abcdefghij")), settings: &settings };
        let mut seen = Vec::new();
        for label in ["read 1", "read 2", "read 3", "read 4"] {
            let mut buffer = [FILL; 4];
            let count = read_into(&mut input, &mut buffer, label);
            seen.push((count, buffer));
        }
        ::std::assert_eq!(seen, [(4, *b"abcd"), (4, *b"efgh"), (2, *b"ij\xee\xee"), (0, [FILL; 4])],
            "fullblock={fullblock}: counts and buffers");
    }
    ''',
    'empty_buffers_return_zero_and_leave_the_file_offset': r'''
    let dir = ::tempfile::tempdir().unwrap();
    for (fullblock, noerror) in [(false, false), (true, false), (false, true), (true, true)] {
        let settings = read_settings(fullblock, noerror);
        let label = ::std::format!("fullblock={fullblock} noerror={noerror}");
        let mut input = Input { src: Source::File(regular(&dir, b"abc")), settings: &settings };
        ::std::assert_eq!(read_into(&mut input, &mut [], &label), 0, "{label}: empty buffer");
        let mut buffer = [FILL; 4];
        ::std::assert_eq!(read_into(&mut input, &mut buffer, &label), 3, "{label}: next read");
        ::std::assert_eq!(&buffer, b"abc\xee", "{label}: next read buffer");
    }
    ''',
    'read_errors_are_returned_unchanged_without_noerror': r'''
    let dir = ::tempfile::tempdir().unwrap();
    for fullblock in [false, true] {
        let settings = read_settings(fullblock, false);
        let label = ::std::format!("directory, fullblock={fullblock}");
        let mut input = Input { src: Source::File(File::open(dir.path()).unwrap()), settings: &settings };
        let mut buffer = [FILL; 4];
        let error = read_error(&mut input, &mut buffer, &label);
        ::std::assert_eq!(error.raw_os_error(), Some(::libc::EISDIR), "{label}: raw OS error");
        ::std::assert_eq!(error.kind(), ErrorKind::IsADirectory, "{label}: error kind");
        ::std::assert_eq!(buffer, [FILL; 4], "{label}: buffer");
    }
    ''',
    'noerror_turns_a_failed_first_read_into_zero_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    for fullblock in [false, true] {
        let settings = read_settings(fullblock, true);
        let label = ::std::format!("directory, noerror, fullblock={fullblock}");
        let mut input = Input { src: Source::File(File::open(dir.path()).unwrap()), settings: &settings };
        let mut buffer = [FILL; 4];
        ::std::assert_eq!(read_into(&mut input, &mut buffer, &label), 0, "{label}: first count");
        ::std::assert_eq!(read_into(&mut input, &mut buffer, &label), 0, "{label}: second count");
        ::std::assert_eq!(buffer, [FILL; 4], "{label}: buffer");
    }
    ''',
    'fullblock_noerror_returns_the_bytes_read_before_an_error': r'''
    let settings = read_settings(true, true);
    let mut input = Input { src: Source::File(reset_after(b"abc")), settings: &settings };
    let mut buffer = [FILL; 8];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "read reaching the reset"), 3,
        "read reaching the reset: count");
    ::std::assert_eq!(&buffer, b"abc\xee\xee\xee\xee\xee", "read reaching the reset: buffer");
    let mut buffer = [FILL; 8];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "read after the reset"), 0, "read after the reset: count");
    ::std::assert_eq!(buffer, [FILL; 8], "read after the reset: buffer");
    ''',
    'errors_after_partial_data_are_returned_without_noerror': r'''
    let fullblock = read_settings(true, false);
    let mut input = Input { src: Source::File(reset_after(b"abc")), settings: &fullblock };
    let mut buffer = [FILL; 8];
    let error = read_error(&mut input, &mut buffer, "fullblock read reaching the reset");
    ::std::assert_eq!(error.raw_os_error(), Some(::libc::ECONNRESET), "fullblock: raw OS error");
    ::std::assert_eq!(error.kind(), ErrorKind::ConnectionReset, "fullblock: error kind");
    ::std::assert_eq!(&buffer, b"abc\xee\xee\xee\xee\xee", "fullblock: buffer after the failed read");
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "fullblock read after the reset"), 0,
        "fullblock: read after the reset");
    let plain = read_settings(false, false);
    let mut input = Input { src: Source::File(reset_after(b"abc")), settings: &plain };
    let mut buffer = [FILL; 8];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "plain first read"), 3, "plain: first read count");
    ::std::assert_eq!(&buffer, b"abc\xee\xee\xee\xee\xee", "plain: first read buffer");
    let error = read_error(&mut input, &mut buffer, "plain read reaching the reset");
    ::std::assert_eq!(error.raw_os_error(), Some(::libc::ECONNRESET), "plain: raw OS error");
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "plain read after the reset"), 0,
        "plain: read after the reset");
    ''',
    'noerror_without_fullblock_returns_each_read_then_zero_for_the_error': r'''
    let settings = read_settings(false, true);
    let mut input = Input { src: Source::File(reset_after(b"abcdef")), settings: &settings };
    let mut buffer = [FILL; 4];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "first read"), 4, "first read: count");
    ::std::assert_eq!(&buffer, b"abcd", "first read: buffer");
    let mut buffer = [FILL; 4];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "second read"), 2, "second read: count");
    ::std::assert_eq!(&buffer, b"ef\xee\xee", "second read: buffer");
    let mut buffer = [FILL; 4];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "read reaching the reset"), 0, "read reaching the reset: count");
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "read at end of file"), 0, "read at end of file: count");
    ::std::assert_eq!(buffer, [FILL; 4], "buffer after the reset");
    ''',
    'every_source_variant_is_read_through': r'''
    let settings = read_settings(true, false);
    for (label, source) in [
        ("Source::File", Source::File(records(&["ab", "cd", "e"]))),
        ("Source::StdinFile", Source::StdinFile(records(&["ab", "cd", "e"]))),
        ("Source::Fifo", Source::Fifo(records(&["ab", "cd", "e"]))),
    ] {
        let mut input = Input { src: source, settings: &settings };
        let mut buffer = [FILL; 4];
        ::std::assert_eq!(read_into(&mut input, &mut buffer, label), 4, "{label}: first count");
        ::std::assert_eq!(&buffer, b"abcd", "{label}: first buffer");
        let mut buffer = [FILL; 4];
        ::std::assert_eq!(read_into(&mut input, &mut buffer, label), 1, "{label}: second count");
        ::std::assert_eq!(&buffer, b"e\xee\xee\xee", "{label}: second buffer");
    }
    ''',
    'conversion_and_skip_settings_leave_reads_unchanged': r'''
    let mut settings = read_settings(false, false);
    settings.ibs = 1;
    settings.skip = 2;
    settings.iconv.swab = true;
    settings.iconv.sync = Some(b'#');
    settings.iconv.mode = Some(ConversionMode::UnblockOnly(2));
    settings.iflags.count_bytes = true;
    settings.iflags.skip_bytes = true;
    let mut input = Input { src: Source::File(records(&["abc", "de"])), settings: &settings };
    let mut buffer = [FILL; 8];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "first read"), 3, "first read: count");
    ::std::assert_eq!(&buffer, b"abc\xee\xee\xee\xee\xee", "first read: buffer");
    let mut buffer = [FILL; 8];
    ::std::assert_eq!(read_into(&mut input, &mut buffer, "second read"), 2, "second read: count");
    ::std::assert_eq!(&buffer, b"de\xee\xee\xee\xee\xee\xee", "second read: buffer");
    ''',
}
