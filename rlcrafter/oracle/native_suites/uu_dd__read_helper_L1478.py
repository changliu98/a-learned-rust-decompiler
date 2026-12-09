"""Supplemental cases for uu_dd::read_helper."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 52116
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::fs::File;
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};

/// Lowercase ASCII letters become uppercase and '_' becomes a space; every other byte is unchanged.
const fn upper_table() -> [u8; 256] {
    let mut table = [0u8; 256];
    let mut index = 0;
    while index < 256 {
        let byte = index as u8;
        table[index] = if byte == b'_' { b' ' } else { byte.to_ascii_uppercase() };
        index += 1;
    }
    table
}

static UPPER: [u8; 256] = upper_table();

fn helper_settings(ibs: usize, sync: Option<u8>, swab: bool, mode: Option<ConversionMode>) -> Settings {
    Settings { ibs, iconv: IConvFlags { mode, swab, sync, noerror: false }, ..Settings::default() }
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

fn regular(dir: &::tempfile::TempDir, name: &str, bytes: &[u8]) -> File {
    let path = dir.path().join(name);
    ::std::fs::write(&path, bytes).unwrap();
    File::open(&path).unwrap()
}

/// The counts (reads_complete, reads_partial, records_truncated, bytes_total), a copy of the
/// returned bytes and the address the returned bytes start at.
fn helper(input: &mut Input<'_>, aligned: &mut AlignedBuf, scratch: &mut Vec<u8>, bsize: usize, label: &str)
    -> ((u64, u64, u32, u64), Vec<u8>, *const u8) {
    match read_helper(input, aligned, scratch, bsize) {
        Ok((stat, bytes)) => ((stat.reads_complete, stat.reads_partial, stat.records_truncated, stat.bytes_total),
            bytes.to_vec(), bytes.as_ptr()),
        Err(error) => ::std::panic!("{label}: read_helper failed: {error}"),
    }
}
'''
CASES = {
    'plain_reads_return_bytes_of_the_aligned_buffer': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = helper_settings(4, None, false, None);
    let mut input = Input { src: Source::File(regular(&dir, "input", b"hello, world")), settings: &settings };
    let mut aligned = AlignedBuf::new(16).unwrap();
    let mut scratch = ::std::vec![7u8, 7, 7];
    let (counts, bytes, start) = helper(&mut input, &mut aligned, &mut scratch, 12, "first read");
    ::std::assert_eq!(counts, (3, 0, 0, 12), "first read: counts");
    ::std::assert_eq!(bytes, b"hello, world", "first read: bytes");
    ::std::assert_eq!(start, aligned.as_bytes().as_ptr(), "first read: start of the returned bytes");
    ::std::assert_eq!(&aligned.as_bytes()[12..], &[0u8; 4], "aligned bytes past bsize");
    ::std::assert_eq!(scratch, [7, 7, 7], "conversion scratch after the first read");
    let (counts, bytes, _) = helper(&mut input, &mut aligned, &mut scratch, 12, "read at end of file");
    ::std::assert_eq!(counts, (0, 0, 0, 0), "read at end of file: counts");
    ::std::assert_eq!(bytes, b"", "read at end of file: bytes");
    ::std::assert_eq!(scratch, [7, 7, 7], "conversion scratch at end of file");
    ::std::assert_eq!(&aligned.as_bytes()[..12], b"hello, world", "aligned bytes at end of file");
    ''',
    'bsize_bounds_each_read': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = helper_settings(4, None, false, None);
    let mut input = Input { src: Source::File(regular(&dir, "input", b"abcdefghij")), settings: &settings };
    let mut aligned = AlignedBuf::new(16).unwrap();
    let mut scratch = Vec::new();
    let (counts, bytes, start) = helper(&mut input, &mut aligned, &mut scratch, 6, "first read");
    ::std::assert_eq!(counts, (1, 1, 0, 6), "first read: counts");
    ::std::assert_eq!(bytes, b"abcdef", "first read: bytes");
    ::std::assert_eq!(start, aligned.as_bytes().as_ptr(), "first read: start of the returned bytes");
    ::std::assert_eq!(&aligned.as_bytes()[6..], &[0u8; 10], "aligned bytes past bsize after the first read");
    let (counts, bytes, _) = helper(&mut input, &mut aligned, &mut scratch, 6, "second read");
    ::std::assert_eq!(counts, (1, 0, 0, 4), "second read: counts");
    ::std::assert_eq!(bytes, b"ghij", "second read: bytes");
    ::std::assert_eq!(&aligned.as_bytes()[..6], b"ghijef", "aligned bytes after the second read");
    ::std::assert!(scratch.is_empty(), "conversion scratch");
    ''',
    'sync_pads_short_records_with_the_sync_byte': r'''
    let settings = helper_settings(4, Some(b'#'), false, None);
    let mut input = Input { src: Source::File(records(&["ab", "cdef", "g"])), settings: &settings };
    let mut aligned = AlignedBuf::new(12).unwrap();
    let mut scratch = ::std::vec![1u8];
    let (counts, bytes, start) = helper(&mut input, &mut aligned, &mut scratch, 12, "sync read");
    ::std::assert_eq!(counts, (1, 2, 0, 7), "sync read: counts");
    ::std::assert_eq!(bytes, b"ab##cdefg###", "sync read: bytes");
    ::std::assert_eq!(start, aligned.as_bytes().as_ptr(), "sync read: start of the returned bytes");
    ::std::assert_eq!(scratch, [1], "conversion scratch");
    let (counts, bytes, _) = helper(&mut input, &mut aligned, &mut scratch, 12, "sync read at end of file");
    ::std::assert_eq!(counts, (0, 0, 0, 0), "sync read at end of file: counts");
    ::std::assert_eq!(bytes, b"", "sync read at end of file: bytes");
    ::std::assert_eq!(aligned.as_bytes(), b"ab##cdefg###", "aligned bytes at end of file");
    ''',
    'sync_fill_returns_whole_blocks_beyond_bsize': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = helper_settings(4, Some(b'#'), false, None);
    let mut scratch = Vec::new();
    for (label, content, counts, expected) in [
        ("complete final block", &b"abcdefghijklmnopqrst"[..], (3, 0, 0, 10), &b"abcdefghij!!"[..]),
        ("short final block", &b"abcdefghi"[..], (2, 1, 0, 9), &b"abcdefghi#!!"[..]),
    ] {
        let mut input = Input { src: Source::File(regular(&dir, label, content)), settings: &settings };
        let mut aligned = AlignedBuf::new(16).unwrap();
        aligned.as_mut_bytes()[10..].fill(b'!');
        let (seen, bytes, start) = helper(&mut input, &mut aligned, &mut scratch, 10, label);
        ::std::assert_eq!(seen, counts, "{label}: counts");
        ::std::assert_eq!(bytes, expected, "{label}: bytes");
        ::std::assert_eq!(start, aligned.as_bytes().as_ptr(), "{label}: start of the returned bytes");
    }
    ::std::assert!(scratch.is_empty(), "conversion scratch");
    ''',
    'swab_swaps_pairs_of_the_filled_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut scratch = Vec::new();
    for (label, ibs, sync, content, bsize, counts, expected) in [
        ("swab after sync padding", 4, Some(b'_'), &b"abc"[..], 4, (0, 1, 0, 3), &b"ba_c"[..]),
        ("swab of complete records", 3, None, &b"abcdef"[..], 6, (2, 0, 0, 6), &b"badcfe"[..]),
        ("swab of one byte", 4, None, &b"z"[..], 4, (0, 1, 0, 1), &b"z"[..]),
        ("swab of a padded second block", 3, Some(b'.'), &b"abcd"[..], 6, (1, 1, 0, 4), &b"badc.."[..]),
    ] {
        let settings = helper_settings(ibs, sync, true, None);
        let mut input = Input { src: Source::File(regular(&dir, label, content)), settings: &settings };
        let mut aligned = AlignedBuf::new(bsize).unwrap();
        let (seen, bytes, start) = helper(&mut input, &mut aligned, &mut scratch, bsize, label);
        ::std::assert_eq!(seen, counts, "{label}: counts");
        ::std::assert_eq!(bytes, expected, "{label}: bytes");
        ::std::assert_eq!(start, aligned.as_bytes().as_ptr(), "{label}: start of the returned bytes");
    }
    ::std::assert!(scratch.is_empty(), "conversion scratch");
    ''',
    'end_of_input_returns_an_empty_slice_and_keeps_the_scratch': r'''
    let modes: [(&str, Option<u8>, bool, Option<ConversionMode>); 4] = [
        ("plain", None, false, None),
        ("sync and swab", Some(b'#'), true, None),
        ("unblock", None, false, Some(ConversionMode::UnblockOnly(4))),
        ("sync, swab and block", Some(b' '), true, Some(ConversionMode::BlockOnly(4, true))),
    ];
    for (label, sync, swab, mode) in modes {
        let settings = helper_settings(4, sync, swab, mode);
        let mut input = Input { src: Source::File(records(&[])), settings: &settings };
        let mut aligned = AlignedBuf::new(8).unwrap();
        let mut scratch = ::std::vec![1u8, 2, 3];
        let (counts, bytes, _) = helper(&mut input, &mut aligned, &mut scratch, 8, label);
        ::std::assert_eq!(counts, (0, 0, 0, 0), "{label}: counts");
        ::std::assert_eq!(bytes, b"", "{label}: bytes");
        ::std::assert_eq!(scratch, [1, 2, 3], "{label}: conversion scratch");
        ::std::assert_eq!(aligned.as_bytes(), &[0u8; 8], "{label}: aligned bytes");
    }
    ''',
    'zero_bsize_reads_nothing': r'''
    for (label, sync) in [("without sync", None), ("with sync", Some(b'#'))] {
        let settings = helper_settings(4, sync, false, Some(ConversionMode::UnblockOnly(4)));
        let mut input = Input { src: Source::File(records(&["abcd"])), settings: &settings };
        let mut aligned = AlignedBuf::new(8).unwrap();
        let mut scratch = ::std::vec![9u8];
        let (counts, bytes, _) = helper(&mut input, &mut aligned, &mut scratch, 0, label);
        ::std::assert_eq!(counts, (0, 0, 0, 0), "{label}: bsize 0 counts");
        ::std::assert_eq!(bytes, b"", "{label}: bsize 0 bytes");
        ::std::assert_eq!(scratch, [9], "{label}: conversion scratch after bsize 0");
        let (counts, bytes, start) = helper(&mut input, &mut aligned, &mut scratch, 4, label);
        ::std::assert_eq!(counts, (1, 0, 0, 4), "{label}: bsize 4 counts");
        ::std::assert_eq!(bytes, b"abcd\n", "{label}: bsize 4 bytes");
        ::std::assert_eq!(start, scratch.as_ptr(), "{label}: start of the returned bytes");
        ::std::assert_eq!(scratch, b"abcd\n", "{label}: conversion scratch after bsize 4");
    }
    ''',
    'conversion_results_live_in_the_scratch_vector': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = helper_settings(512, None, false, Some(ConversionMode::ConvertOnly(&UPPER)));
    let mut input = Input { src: Source::File(regular(&dir, "input", b"Mixed case_42!")), settings: &settings };
    let mut aligned = AlignedBuf::new(512).unwrap();
    let mut scratch = ::std::vec![5u8; 3];
    let (counts, bytes, start) = helper(&mut input, &mut aligned, &mut scratch, 512, "convert");
    ::std::assert_eq!(counts, (0, 1, 0, 14), "convert: counts");
    ::std::assert_eq!(bytes, b"MIXED CASE 42!", "convert: bytes");
    ::std::assert_eq!(start, scratch.as_ptr(), "convert: start of the returned bytes");
    ::std::assert_eq!(scratch, b"MIXED CASE 42!", "conversion scratch");
    ::std::assert_eq!(&aligned.as_bytes()[..14], b"Mixed case_42!", "aligned bytes keep the bytes read");
    ::std::assert!(aligned.as_bytes()[14..].iter().all(|&byte| byte == 0), "aligned bytes past the bytes read");
    ''',
    'every_conversion_mode_is_applied_to_the_bytes_read': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let cases: [(&str, ConversionMode, &[u8], &[u8], u32); 9] = [
        ("convert only", ConversionMode::ConvertOnly(&UPPER), &b"ab_c\nd"[..], &b"AB C\nD"[..], 0),
        ("block only", ConversionMode::BlockOnly(4, false), &b"abcdef\nxy\n__"[..], &b"abcdxy  __  "[..], 1),
        ("block only, final empty record", ConversionMode::BlockOnly(4, false), &b"ab\n"[..], &b"ab  "[..], 0),
        ("block only with sync, final empty record", ConversionMode::BlockOnly(4, true), &b"ab\n"[..],
            &b"ab      "[..], 0),
        ("block then convert", ConversionMode::BlockThenConvert(&UPPER, 4, false), &b"ab\n__"[..],
            &b"AB      "[..], 0),
        ("convert then block", ConversionMode::ConvertThenBlock(&UPPER, 4, false), &b"ab\n__"[..], &b"AB  "[..], 0),
        ("unblock only", ConversionMode::UnblockOnly(4), &b"ab  cd__"[..], &b"ab\ncd__\n"[..], 0),
        ("unblock then convert", ConversionMode::UnblockThenConvert(&UPPER, 4), &b"ab__"[..], &b"AB  \n"[..], 0),
        ("convert then unblock", ConversionMode::ConvertThenUnblock(&UPPER, 4), &b"ab__"[..], &b"AB\n"[..], 0),
    ];
    for (label, mode, content, expected, truncated) in cases {
        let settings = helper_settings(64, None, false, Some(mode));
        let mut input = Input { src: Source::File(regular(&dir, label, content)), settings: &settings };
        let mut aligned = AlignedBuf::new(64).unwrap();
        let mut scratch = Vec::new();
        let (counts, bytes, start) = helper(&mut input, &mut aligned, &mut scratch, 64, label);
        ::std::assert_eq!(counts, (0, 1, truncated, content.len() as u64), "{label}: counts");
        ::std::assert_eq!(bytes, expected, "{label}: bytes");
        ::std::assert_eq!(start, scratch.as_ptr(), "{label}: start of the returned bytes");
        ::std::assert_eq!(scratch, expected, "{label}: conversion scratch");
        ::std::assert_eq!(&aligned.as_bytes()[..content.len()], content, "{label}: aligned bytes keep the bytes read");
    }
    ''',
    'swab_and_sync_padding_come_before_conversion': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = helper_settings(4, None, true, Some(ConversionMode::ConvertOnly(&UPPER)));
    let mut input = Input { src: Source::File(regular(&dir, "swab", b"ab_d")), settings: &settings };
    let mut aligned = AlignedBuf::new(4).unwrap();
    let mut scratch = Vec::new();
    let (counts, bytes, _) = helper(&mut input, &mut aligned, &mut scratch, 4, "swab then convert");
    ::std::assert_eq!(counts, (1, 0, 0, 4), "swab then convert: counts");
    ::std::assert_eq!(bytes, b"BAD ", "swab then convert: bytes");
    ::std::assert_eq!(aligned.as_bytes(), b"bad_", "swab then convert: aligned bytes");
    let settings = helper_settings(4, Some(b'_'), true, Some(ConversionMode::UnblockThenConvert(&UPPER, 4)));
    let mut input = Input { src: Source::File(regular(&dir, "padded", b"abc")), settings: &settings };
    let mut aligned = AlignedBuf::new(4).unwrap();
    let (counts, bytes, _) = helper(&mut input, &mut aligned, &mut scratch, 4, "pad, swab, unblock then convert");
    ::std::assert_eq!(counts, (0, 1, 0, 3), "pad, swab, unblock then convert: counts");
    ::std::assert_eq!(bytes, b"BA C\n", "pad, swab, unblock then convert: bytes");
    ::std::assert_eq!(aligned.as_bytes(), b"ba_c", "pad, swab, unblock then convert: aligned bytes");
    for (label, mode_sync, expected) in [("block with sync", true, &b"ab      "[..]), ("block without sync", false, &b"ab  "[..])] {
        let settings = helper_settings(4, Some(b' '), false, Some(ConversionMode::BlockOnly(4, mode_sync)));
        let mut input = Input { src: Source::File(records(&["ab\n"])), settings: &settings };
        let mut aligned = AlignedBuf::new(8).unwrap();
        let (counts, bytes, _) = helper(&mut input, &mut aligned, &mut scratch, 8, label);
        ::std::assert_eq!(counts, (0, 1, 0, 3), "{label}: counts");
        ::std::assert_eq!(bytes, expected, "{label}: bytes");
        ::std::assert_eq!(aligned.as_bytes(), b"ab\n \0\0\0\0", "{label}: aligned bytes");
    }
    ''',
    'read_errors_propagate_and_leave_the_scratch': r'''
    let dir = ::tempfile::tempdir().unwrap();
    for (label, sync) in [("without sync", None), ("with sync", Some(b'#'))] {
        let settings = helper_settings(4, sync, true, Some(ConversionMode::UnblockOnly(4)));
        let mut input = Input { src: Source::File(File::open(dir.path()).unwrap()), settings: &settings };
        let mut aligned = AlignedBuf::new(8).unwrap();
        let mut scratch = ::std::vec![4u8, 2];
        let error = match read_helper(&mut input, &mut aligned, &mut scratch, 8) {
            Ok((stat, _)) => ::std::panic!("{label}: read_helper returned Ok after {} bytes", stat.bytes_total),
            Err(error) => error,
        };
        ::std::assert_eq!(error.raw_os_error(), Some(::libc::EISDIR), "{label}: raw OS error");
        ::std::assert_eq!(scratch, [4, 2], "{label}: conversion scratch");
        ::std::assert_eq!(aligned.as_bytes(), &[0u8; 8], "{label}: aligned bytes");
    }
    ''',
}
