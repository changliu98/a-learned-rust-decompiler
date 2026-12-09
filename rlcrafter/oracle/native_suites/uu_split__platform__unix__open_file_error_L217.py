"""Supplemental cases for uu_split::platform::unix::open_file_error."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 7112
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::OsStr;
use ::std::io::{Error, ErrorKind, Read, Write};
use ::std::os::unix::ffi::OsStrExt;
use ::uucore::display::Quotable;

fn call(name: &[u8], error: Error) -> Error {
    open_file_error(OsStr::from_bytes(name), error)
}

/// The text itself, or its length and last 80 bytes when it is longer than 512 bytes.
fn shown(text: &str) -> String {
    if text.len() <= 512 {
        return ::std::format!("{text:?}");
    }
    let mut start = text.len() - 80;
    while !text.is_char_boundary(start) {
        start += 1;
    }
    ::std::format!("<{} bytes ending {:?}>", text.len(), &text[start..])
}

/// The result is an `ErrorKind::Other` error without an OS code whose only content is `expected`.
fn assert_error(actual: Error, expected: &str, label: &str) {
    ::std::assert_eq!(actual.kind(), ErrorKind::Other, "{label}: kind");
    ::std::assert_eq!(actual.raw_os_error(), None, "{label}: raw OS error");
    let text = actual.to_string();
    ::std::assert!(text == expected, "{label}: text {}; expected {}", shown(&text), shown(expected));
    let debug = ::std::format!("{actual:?}");
    let expected_debug = ::std::format!("Custom {{ kind: Other, error: {expected:?} }}");
    ::std::assert!(debug == expected_debug, "{label}: Debug form {}; expected {}", shown(&debug), shown(&expected_debug));
    ::std::assert!(::std::error::Error::source(&actual).is_none(), "{label}: source is present");
    let inner = actual.into_inner().map(|inner| inner.to_string());
    ::std::assert!(inner.as_deref() == Some(expected), "{label}: inner error text {:?}; expected {}",
        inner.as_deref().map(shown), shown(expected));
}
'''
CASES = {
    'os_errors_are_reported_without_the_errno_suffix': r'''
    for (code, text) in [
        (1, "Operation not permitted"), (2, "No such file or directory"), (5, "Input/output error"),
        (6, "No such device or address"), (9, "Bad file descriptor"), (13, "Permission denied"),
        (17, "File exists"), (20, "Not a directory"), (21, "Is a directory"), (22, "Invalid argument"),
        (24, "Too many open files"), (27, "File too large"), (28, "No space left on device"),
        (30, "Read-only file system"), (36, "File name too long"), (40, "Too many levels of symbolic links"),
        (122, "Disk quota exceeded"),
    ] {
        let label = ::std::format!("errno {code}");
        assert_error(call(b"xaa", Error::from_raw_os_error(code)), &::std::format!("'xaa': {text}"), &label);
    }
    ''',
    'unnamed_error_numbers_keep_the_libc_text': r'''
    for (code, text) in [
        (0, "Success"), (4000, "Unknown error 4000"), (-1, "Unknown error -1"),
        (i32::MAX, "Unknown error 2147483647"), (i32::MIN, "Unknown error -2147483648"),
    ] {
        let label = ::std::format!("errno {code}");
        assert_error(call(b"xab", Error::from_raw_os_error(code)), &::std::format!("'xab': {text}"), &label);
    }
    ''',
    'custom_messages_are_kept_whole': r'''
    for (kind, message) in [
        (ErrorKind::PermissionDenied, "denied"),
        (ErrorKind::NotFound, ""),
        (ErrorKind::Other, "first line\nsecond line"),
        (ErrorKind::InvalidInput, "{braces} %s $HOME \\ 'single' \"double\""),
        (ErrorKind::InvalidData, "\u{e9}chec \u{2713} \u{4e16}"),
        (ErrorKind::StorageFull, "  padded  "),
        (ErrorKind::Interrupted, "os error 4"),
        (ErrorKind::AlreadyExists, "(os error 17)"),
    ] {
        let label = ::std::format!("{kind:?} {message:?}");
        assert_error(call(b"part", Error::new(kind, message)), &::std::format!("'part': {message}"), &label);
    }
    ''',
    'text_from_the_first_os_error_marker_on_is_removed': r'''
    for (message, kept) in [
        ("copy failed (os error 5)", "copy failed"),
        ("a (os error 2) then b (os error 3)", "a"),
        (" (os error 1)", ""),
        ("cut here (os error ", "cut here"),
        ("x (os error 99) trailing text", "x"),
        ("x  (os error 2)", "x "),
        ("x (os error  (os error 2)", "x"),
        ("\u{e9}\u{4e16} (os error 7)", "\u{e9}\u{4e16}"),
        ("(os error 2)", "(os error 2)"),
        ("x(os error 2)", "x(os error 2)"),
        ("x (os error2)", "x (os error2)"),
        ("x (OS error 2)", "x (OS error 2)"),
        ("x (os  error 2)", "x (os  error 2)"),
        ("x\t(os error 2)", "x\t(os error 2)"),
        ("x (os error", "x (os error"),
    ] {
        let label = ::std::format!("{message:?}");
        assert_error(call(b"xac", Error::other(message)), &::std::format!("'xac': {kept}"), &label);
    }
    ''',
    'simple_kind_errors_show_the_kind_description': r'''
    for (kind, text) in [
        (ErrorKind::NotFound, "entity not found"),
        (ErrorKind::PermissionDenied, "permission denied"),
        (ErrorKind::AlreadyExists, "entity already exists"),
        (ErrorKind::WouldBlock, "operation would block"),
        (ErrorKind::InvalidInput, "invalid input parameter"),
        (ErrorKind::Interrupted, "operation interrupted"),
        (ErrorKind::UnexpectedEof, "unexpected end of file"),
        (ErrorKind::IsADirectory, "is a directory"),
        (ErrorKind::StorageFull, "no storage space"),
        (ErrorKind::Other, "other error"),
    ] {
        let label = ::std::format!("{kind:?}");
        assert_error(call(b"xad", Error::from(kind)), &::std::format!("'xad': {text}"), &label);
    }
    ''',
    'std_message_errors_keep_their_text': r'''
    let nul = ::std::fs::File::open(OsStr::from_bytes(b"name\0with-nul")).map(::std::mem::drop).unwrap_err();
    let mut short = [0u8; 2];
    let write_zero = (&mut short[..]).write_all(b"abc").unwrap_err();
    let eof = (&b"ab"[..]).read_exact(&mut [0u8; 3]).unwrap_err();
    for (label, error, text) in [
        ("NUL byte in a file name", nul, "file name contained an unexpected NUL byte"),
        ("write_all into a 2-byte slice", write_zero, "failed to write whole buffer"),
        ("read_exact from a 2-byte slice", eof, "failed to fill whole buffer"),
    ] {
        assert_error(call(b"xae", error), &::std::format!("'xae': {text}"), label);
    }
    ''',
    'wrapped_errors_show_their_inner_text': r'''
    for (label, error, text) in [
        ("Other wrapping errno 13", Error::new(ErrorKind::Other, Error::from_raw_os_error(13)), "Permission denied"),
        ("NotFound wrapping errno 2", Error::new(ErrorKind::NotFound, Error::from_raw_os_error(2)), "No such file or directory"),
        ("Other wrapping a custom marker text", Error::other(Error::other("inner reason (os error 7) tail")), "inner reason"),
        ("NotFound wrapping a simple kind", Error::new(ErrorKind::NotFound, Error::from(ErrorKind::TimedOut)), "timed out"),
    ] {
        assert_error(call(b"xaf", error), &::std::format!("'xaf': {text}"), label);
    }
    ''',
    'file_names_are_quoted_for_the_shell': r'''
    for (name, quoted) in [
        (&b"xaa"[..], "'xaa'"),
        (&b""[..], "''"),
        (&b"with space"[..], "'with space'"),
        (&b"it's"[..], "\"it's\""),
        (&b"-leading-dash"[..], "'-leading-dash'"),
        (&b"./a/../b"[..], "'./a/../b'"),
        (&b"/"[..], "'/'"),
    ] {
        let label = ::std::format!("{:?}", OsStr::from_bytes(name));
        let error = call(name, Error::from_raw_os_error(2));
        assert_error(error, &::std::format!("{quoted}: No such file or directory"), &label);
    }
    for name in [
        &b"a$b"[..], &b"back\\slash"[..], &b"new\nline"[..], &b"tab\there"[..], &b"byte-\xff"[..],
        &b"\xfe\xff"[..], &b"quote'and\"double"[..], &b"star*?[x]"[..], &b"~home"[..], &b"#hash"[..],
        &b"\xc3\xa9t\xc3\xa9"[..], &b"\x1b[0m"[..],
    ] {
        let os = OsStr::from_bytes(name);
        let label = ::std::format!("{os:?}");
        let error = call(name, Error::from_raw_os_error(21));
        assert_error(error, &::std::format!("{}: Is a directory", os.quote()), &label);
    }
    ''',
    'long_names_and_messages_are_kept_whole': r'''
    let name = "n".repeat(4096);
    let message: String = (0..20000u32).map(|i| char::from(b'a' + (i % 26) as u8)).collect();
    assert_error(call(name.as_bytes(), Error::new(ErrorKind::Other, message.clone())),
        &::std::format!("'{name}': {message}"), "4096-byte name, 20000-byte message");
    let marked = ::std::format!("{message} (os error 2){message}");
    assert_error(call(name.as_bytes(), Error::other(marked)),
        &::std::format!("'{name}': {message}"), "4096-byte name, marker after 20000 bytes");
    ''',
}
