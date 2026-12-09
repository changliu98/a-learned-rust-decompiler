"""Supplemental cases for uu_split::ignorable_io_error."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 15164
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::io::{Error as IoError, ErrorKind, Write};
use ::uucore::libc;

/// Error kinds other than `BrokenPipe`.
const OTHER_KINDS: &[ErrorKind] = &[
    ErrorKind::NotFound, ErrorKind::PermissionDenied, ErrorKind::ConnectionRefused, ErrorKind::ConnectionReset,
    ErrorKind::ConnectionAborted, ErrorKind::NotConnected, ErrorKind::AddrInUse, ErrorKind::AddrNotAvailable,
    ErrorKind::AlreadyExists, ErrorKind::WouldBlock, ErrorKind::InvalidInput, ErrorKind::InvalidData,
    ErrorKind::TimedOut, ErrorKind::WriteZero, ErrorKind::Interrupted, ErrorKind::Unsupported,
    ErrorKind::UnexpectedEof, ErrorKind::OutOfMemory, ErrorKind::Other, ErrorKind::IsADirectory,
    ErrorKind::NotADirectory, ErrorKind::StorageFull, ErrorKind::ReadOnlyFilesystem, ErrorKind::ResourceBusy,
    ErrorKind::HostUnreachable, ErrorKind::NetworkDown,
];

/// Settings parsed from `split ARGS...`.
fn parsed(args: &[&str]) -> Settings {
    let matches = uu_app().try_get_matches_from(::std::iter::once("split").chain(args.iter().copied())).unwrap();
    Settings::from(&matches, None).unwrap()
}

/// Settings parsed from `split` alone, with `filter` as their filter command.
fn with_filter(filter: Option<&str>) -> Settings {
    let mut settings = parsed(&[]);
    settings.filter = filter.map(String::from);
    settings
}

/// Variants of a `BrokenPipe` error.
fn broken_pipes() -> [(&'static str, IoError); 4] {
    [
        ("raw EPIPE", IoError::from_raw_os_error(libc::EPIPE)),
        ("BrokenPipe with a message", IoError::new(ErrorKind::BrokenPipe, "the filter closed its input")),
        ("BrokenPipe wrapping another error", IoError::new(ErrorKind::BrokenPipe, IoError::other("inner"))),
        ("BrokenPipe with an empty message", IoError::new(ErrorKind::BrokenPipe, "")),
    ]
}
'''
CASES = {
    'broken_pipe_errors_with_a_filter_are_ignorable': r'''
    let settings = parsed(&["--filter=cat"]);
    let error = IoError::from(ErrorKind::BrokenPipe);
    let ignorable = ignorable_io_error(&error, &settings);
    ::std::assert!(ignorable, "ErrorKind::BrokenPipe with --filter=cat");
    ::std::assert_eq!(settings.filter.as_deref(), Some("cat"), "filter after the call");
    ::std::assert_eq!(error.kind(), ErrorKind::BrokenPipe, "error kind after the call");
    for (label, error) in &broken_pipes() {
        ::std::assert!(ignorable_io_error(error, &settings), "{label} with --filter=cat");
    }
    ''',
    'broken_pipe_errors_without_a_filter_are_not_ignorable': r'''
    let settings = parsed(&[]);
    let error = IoError::from(ErrorKind::BrokenPipe);
    let ignorable = ignorable_io_error(&error, &settings);
    ::std::assert!(!ignorable, "ErrorKind::BrokenPipe without --filter");
    ::std::assert_eq!(settings.filter, None, "filter after the call");
    for (label, error) in &broken_pipes() {
        ::std::assert!(!ignorable_io_error(error, &settings), "{label} without --filter");
    }
    ''',
    'other_error_kinds_with_a_filter_are_not_ignorable': r'''
    let settings = with_filter(Some("cat"));
    let denied = IoError::from(ErrorKind::PermissionDenied);
    let ignorable = ignorable_io_error(&denied, &settings);
    ::std::assert!(!ignorable, "PermissionDenied with a filter");
    for kind in OTHER_KINDS {
        let bare = IoError::from(*kind);
        let described = IoError::new(*kind, "Broken pipe");
        ::std::assert!(!ignorable_io_error(&bare, &settings), "{kind:?} with a filter");
        ::std::assert!(!ignorable_io_error(&described, &settings), "{kind:?} with the message \"Broken pipe\", with a filter");
    }
    ''',
    'other_error_kinds_without_a_filter_are_not_ignorable': r'''
    let settings = with_filter(None);
    let missing = IoError::from(ErrorKind::NotFound);
    let ignorable = ignorable_io_error(&missing, &settings);
    ::std::assert!(!ignorable, "NotFound without a filter");
    for kind in OTHER_KINDS {
        ::std::assert!(!ignorable_io_error(&IoError::from(*kind), &settings), "{kind:?} without a filter");
    }
    ''',
    'raw_os_errors_are_judged_by_their_kind': r'''
    let filtered = with_filter(Some("cat > /dev/null"));
    let plain = with_filter(None);
    let epipe = IoError::from_raw_os_error(libc::EPIPE);
    let ignorable = ignorable_io_error(&epipe, &filtered);
    ::std::assert!(ignorable, "EPIPE with a filter");
    ::std::assert!(!ignorable_io_error(&epipe, &plain), "EPIPE without a filter");
    for (name, code) in [
        ("ECONNRESET", libc::ECONNRESET), ("ECONNABORTED", libc::ECONNABORTED), ("ENOTCONN", libc::ENOTCONN),
        ("ESHUTDOWN", libc::ESHUTDOWN), ("ENOSPC", libc::ENOSPC), ("EIO", libc::EIO), ("EAGAIN", libc::EAGAIN),
        ("EINTR", libc::EINTR), ("EBADF", libc::EBADF), ("EINVAL", libc::EINVAL), ("EACCES", libc::EACCES),
        ("EPERM", libc::EPERM), ("ENOENT", libc::ENOENT), ("EFBIG", libc::EFBIG),
    ] {
        let error = IoError::from_raw_os_error(code);
        ::std::assert!(!ignorable_io_error(&error, &filtered), "{name} with a filter");
        ::std::assert!(!ignorable_io_error(&error, &plain), "{name} without a filter");
    }
    ''',
    'a_failed_write_to_a_pipe_without_a_reader_is_ignorable_only_with_a_filter': r'''
    let (reader, mut writer) = ::std::io::pipe().unwrap();
    ::std::mem::drop(reader);
    let error = writer.write(b"chunk").unwrap_err();
    let settings = with_filter(Some("cat"));
    let ignorable = ignorable_io_error(&error, &settings);
    ::std::assert_eq!(error.raw_os_error(), Some(libc::EPIPE), "write error code");
    ::std::assert!(ignorable, "failed write to a pipe without a reader, with a filter");
    ::std::assert!(!ignorable_io_error(&error, &with_filter(None)), "failed write to a pipe without a reader, without a filter");
    ''',
    'any_filter_command_counts_including_an_empty_one': r'''
    let pipe = IoError::from(ErrorKind::BrokenPipe);
    let empty = with_filter(Some(""));
    let ignorable = ignorable_io_error(&pipe, &empty);
    ::std::assert!(ignorable, "BrokenPipe with an empty filter command");
    let other = IoError::from(ErrorKind::Other);
    ::std::assert!(!ignorable_io_error(&other, &empty), "Other with an empty filter command");
    for command in [" ", "false", "exit 1", "cat > \"$FILE\"", "\u{e9}t\u{e9}"] {
        let settings = with_filter(Some(command));
        ::std::assert!(ignorable_io_error(&pipe, &settings), "BrokenPipe with filter {command:?}");
        ::std::assert!(!ignorable_io_error(&other, &settings), "Other with filter {command:?}");
    }
    ''',
    'errors_are_judged_by_kind_not_by_message': r'''
    let settings = with_filter(Some("cat"));
    let described = IoError::other("Broken pipe");
    let ignorable = ignorable_io_error(&described, &settings);
    ::std::assert!(!ignorable, "ErrorKind::Other with the message \"Broken pipe\"");
    let errors = [
        ("Other wrapping a BrokenPipe error", IoError::other(IoError::from(ErrorKind::BrokenPipe)), false),
        ("Other with the message \"EPIPE (os error 32)\"", IoError::new(ErrorKind::Other, "EPIPE (os error 32)"), false),
        ("ConnectionReset with the message \"Broken pipe\"", IoError::new(ErrorKind::ConnectionReset, "Broken pipe"), false),
        ("BrokenPipe with the message \"not a pipe\"", IoError::new(ErrorKind::BrokenPipe, "not a pipe"), true),
    ];
    for (label, error, expected) in &errors {
        ::std::assert_eq!(ignorable_io_error(error, &settings), *expected, "{label}");
    }
    ''',
    'other_settings_do_not_change_the_answer': r'''
    let pipe = IoError::from(ErrorKind::BrokenPipe);
    let denied = IoError::from(ErrorKind::PermissionDenied);
    let first = parsed(&["--filter=cat", "--verbose"]);
    let ignorable = ignorable_io_error(&pipe, &first);
    ::std::assert!(ignorable, "BrokenPipe with --filter=cat --verbose");
    let argument_sets: [&[&str]; 8] = [
        &["--verbose"], &["-e", "-n", "3"], &["-t", ":", "-b", "10"], &["-d", "-a", "4", "--additional-suffix=.txt"],
        &["--io-blksize=4096", "-C", "100"], &["-x", "input-name", "prefix-"], &["-n", "r/4"], &["-l", "7"],
    ];
    for args in argument_sets {
        let plain = parsed(args);
        let mut filtered_args = args.to_vec();
        filtered_args.insert(0, "--filter=cat");
        let filtered = parsed(&filtered_args);
        ::std::assert!(ignorable_io_error(&pipe, &filtered), "BrokenPipe with --filter=cat {args:?}");
        ::std::assert!(!ignorable_io_error(&pipe, &plain), "BrokenPipe with {args:?}");
        ::std::assert!(!ignorable_io_error(&denied, &filtered), "PermissionDenied with --filter=cat {args:?}");
        ::std::assert!(!ignorable_io_error(&denied, &plain), "PermissionDenied with {args:?}");
    }
    ''',
}
