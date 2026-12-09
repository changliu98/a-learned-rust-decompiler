"""Supplemental cases for uu_split::ByteChunkWriter::report_error."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 22847
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::OsString;
use ::std::io::{ErrorKind, Write};
use ::std::os::fd::AsRawFd;
use ::std::os::unix::ffi::OsStringExt;
use ::std::path::{Path, PathBuf};
use ::uucore::libc;

/// Settings parsed from `split DIR/input DIR/part-`.
fn settings_in(dir: &Path) -> Settings {
    let matches = uu_app().try_get_matches_from([
        OsString::from("split"),
        dir.join("input").into_os_string(),
        dir.join("part-").into_os_string(),
    ]).unwrap();
    Settings::from(&matches, None).unwrap()
}

fn part(dir: &Path, suffix: &str) -> OsString {
    dir.join(::std::format!("part-{suffix}")).into_os_string()
}

/// The stderr line naming the chunk shown as `shown` with the error text `text`.
fn line(shown: &str, text: &str) -> Vec<u8> {
    ::std::format!("{}: {}: {}\n", ::uucore::util_name(), shown, text).into_bytes()
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    ::std::assert!(actual == expected, "{label}: \"{}\" != \"{}\"", actual.escape_ascii(), expected.escape_ascii());
}

fn assert_empty_other(error: &::std::io::Error, label: &str) {
    ::std::assert_eq!(error.kind(), ErrorKind::Other, "{label}: error kind");
    ::std::assert_eq!(error.to_string(), "", "{label}: error text");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    ::std::assert_eq!(::std::format!("{error:?}"), "Custom { kind: Other, error: \"\" }", "{label}: debug form");
}

/// Sets the uucore exit code and restores the previous one when dropped.
struct ExitCode(i32);

impl ExitCode {
    fn set(code: i32) -> Self {
        let previous = ::uucore::error::get_exit_code();
        ::uucore::error::set_exit_code(code);
        Self(previous)
    }
}

impl Drop for ExitCode {
    fn drop(&mut self) {
        ::uucore::error::set_exit_code(self.0);
    }
}

/// Descriptor 2 refers to the file `path` until `finish` or drop restores it.
struct StderrCapture {
    saved: i32,
    path: PathBuf,
}

impl StderrCapture {
    fn start(path: PathBuf) -> Self {
        let file = ::std::fs::OpenOptions::new().create(true).append(true).open(&path).unwrap();
        let saved = unsafe { libc::dup(2) };
        ::std::assert!(saved >= 0, "dup(2)");
        ::std::assert_eq!(unsafe { libc::dup2(file.as_raw_fd(), 2) }, 2, "dup2 onto descriptor 2");
        Self { saved, path }
    }

    fn restore(&mut self) {
        if self.saved >= 0 {
            unsafe {
                libc::dup2(self.saved, 2);
                libc::close(self.saved);
            }
            self.saved = -1;
        }
    }

    /// Restores descriptor 2 and returns the bytes written to it meanwhile.
    fn finish(mut self) -> Vec<u8> {
        self.restore();
        ::std::fs::read(&self.path).unwrap()
    }
}

impl Drop for StderrCapture {
    fn drop(&mut self) {
        self.restore();
    }
}
'''
CASES = {
    'first_report_prints_one_line_sets_exit_code_1_and_marks_the_chunk': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let cause = ::std::io::Error::from_raw_os_error(libc::ENOSPC);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let returned = writer.report_error(&cause);
    let printed = stderr.finish();
    let name = part(dir.path(), "aa");
    assert_bytes(&printed, &line(name.to_str().unwrap(), "No space left on device"), "stderr bytes");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 1, "uucore exit code");
    ::std::assert!(writer.error_reported, "error_reported");
    assert_empty_other(&returned, "returned error");
    ::std::assert_eq!(cause.raw_os_error(), Some(libc::ENOSPC), "cause after the report");
    ''',
    'later_reports_for_the_same_chunk_print_nothing_and_keep_the_exit_code': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let first = writer.report_error(&::std::io::Error::from_raw_os_error(libc::EIO));
    let exit_after_first = ::uucore::error::get_exit_code();
    ::uucore::error::set_exit_code(7);
    let second = writer.report_error(&::std::io::Error::from_raw_os_error(libc::ENOSPC));
    let third = writer.report_error(&::std::io::Error::other("third failure"));
    let printed = stderr.finish();
    let name = part(dir.path(), "aa");
    assert_bytes(&printed, &line(name.to_str().unwrap(), "Input/output error"), "stderr bytes");
    ::std::assert_eq!(exit_after_first, 1, "exit code after the first report");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 7, "exit code after the later reports");
    ::std::assert!(writer.error_reported, "error_reported");
    for (label, error) in [("first report", &first), ("second report", &second), ("third report", &third)] {
        assert_empty_other(error, label);
    }
    ''',
    'a_chunk_already_marked_as_reported_stays_silent': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    writer.error_reported = true;
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let first = writer.report_error(&::std::io::Error::from_raw_os_error(libc::EACCES));
    let exit_after_first = ::uucore::error::get_exit_code();
    ::uucore::error::set_exit_code(3);
    let second = writer.report_error(&::std::io::Error::other("ignored"));
    let printed = stderr.finish();
    assert_bytes(&printed, b"", "stderr bytes");
    ::std::assert_eq!(exit_after_first, 0, "exit code after a report on a marked chunk");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 3, "exit code after the second report");
    ::std::assert!(writer.error_reported, "error_reported");
    assert_empty_other(&first, "first returned error");
    assert_empty_other(&second, "second returned error");
    ''',
    'os_errors_are_printed_without_their_errno_suffix': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let codes = [
        (libc::ENOSPC, "No space left on device"),
        (libc::EACCES, "Permission denied"),
        (libc::ENOENT, "No such file or directory"),
        (libc::EPIPE, "Broken pipe"),
        (libc::EIO, "Input/output error"),
        (libc::EBADF, "Bad file descriptor"),
        (libc::EAGAIN, "Resource temporarily unavailable"),
        (libc::EFBIG, "File too large"),
    ];
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let mut after = Vec::new();
    for (code, _) in codes {
        writer.error_reported = false;
        ::uucore::error::set_exit_code(0);
        let returned = writer.report_error(&::std::io::Error::from_raw_os_error(code));
        after.push((::uucore::error::get_exit_code(), writer.error_reported, returned.to_string()));
    }
    let printed = stderr.finish();
    let name = part(dir.path(), "aa");
    let expected: Vec<u8> = codes.iter().flat_map(|(_, text)| line(name.to_str().unwrap(), text)).collect();
    assert_bytes(&printed, &expected, "stderr bytes");
    ::std::assert_eq!(after, ::std::vec![(1, true, String::new()); codes.len()],
        "exit code, mark and returned text after each report");
    ''',
    'other_errors_are_printed_with_their_display_text': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let causes = [
        (::std::io::Error::other("disk exploded"), "disk exploded"),
        (::std::io::Error::new(ErrorKind::WriteZero, "failed to write whole buffer"), "failed to write whole buffer"),
        (::std::io::Error::from(ErrorKind::PermissionDenied), "permission denied"),
        (::std::io::Error::from(ErrorKind::BrokenPipe), "broken pipe"),
        (::std::io::Error::from(ErrorKind::Other), "other error"),
        (::std::io::Error::other("two\nlines"), "two\nlines"),
        (::std::io::Error::other(""), ""),
    ];
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let mut returned = Vec::new();
    for (cause, _) in &causes {
        writer.error_reported = false;
        returned.push(writer.report_error(cause).to_string());
    }
    let printed = stderr.finish();
    let name = part(dir.path(), "aa");
    let expected: Vec<u8> = causes.iter().flat_map(|(_, text)| line(name.to_str().unwrap(), text)).collect();
    assert_bytes(&printed, &expected, "stderr bytes");
    ::std::assert_eq!(returned, ::std::vec![String::new(); causes.len()], "returned error texts");
    ::std::assert_eq!(::uucore::error::get_exit_code(), 1, "uucore exit code");
    ''',
    'only_the_text_before_the_first_os_error_marker_is_printed': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let messages = [
        ("short write (os error 5) after a retry", "short write"),
        (" (os error 28)", ""),
        ("a (os error 1) b (os error 2)", "a"),
        ("no marker (os error)", "no marker (os error)"),
        ("(os error 3) at the start", "(os error 3) at the start"),
        ("tab\t(os error 4)", "tab\t(os error 4)"),
        ("upper case (OS error 6)", "upper case (OS error 6)"),
    ];
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    for (message, _) in messages {
        writer.error_reported = false;
        let _ = writer.report_error(&::std::io::Error::other(message));
    }
    let printed = stderr.finish();
    let name = part(dir.path(), "aa");
    let expected: Vec<u8> = messages.iter().flat_map(|(_, text)| line(name.to_str().unwrap(), text)).collect();
    assert_bytes(&printed, &expected, "stderr bytes");
    ''',
    'chunk_names_are_displayed_lossily_and_without_quotes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let names: [(OsString, &str); 6] = [
        (OsString::from("plain"), "plain"),
        (OsString::from("with space 'single' \"double\""), "with space 'single' \"double\""),
        (OsString::from_vec(b"bad-\xff\xfe".to_vec()), "bad-\u{fffd}\u{fffd}"),
        (OsString::from_vec(b"cut-\xe2\x82".to_vec()), "cut-\u{fffd}"),
        (OsString::from("line\nbreak"), "line\nbreak"),
        (OsString::new(), ""),
    ];
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    for (name, _) in &names {
        writer.error_reported = false;
        writer.current_filename = name.clone();
        let _ = writer.report_error(&::std::io::Error::other("failed"));
    }
    let printed = stderr.finish();
    let expected: Vec<u8> = names.iter().flat_map(|(_, shown)| line(shown, "failed")).collect();
    assert_bytes(&printed, &expected, "stderr bytes");
    ''',
    'reporting_leaves_the_rest_of_the_writer_as_it_was': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(5, &settings).unwrap();
    writer.num_bytes_remaining_in_current_chunk = 2;
    writer.num_chunks_written = 4;
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let returned = writer.report_error(&::std::io::Error::from_raw_os_error(libc::ENOSPC));
    let printed = stderr.finish();
    assert_empty_other(&returned, "returned error");
    ::std::assert_eq!(printed.iter().filter(|byte| **byte == b'\n').count(), 1, "stderr lines");
    ::std::assert!(::std::ptr::eq(writer.settings, &settings), "settings reference");
    ::std::assert_eq!(writer.chunk_size, 5, "chunk_size");
    ::std::assert_eq!(writer.num_bytes_remaining_in_current_chunk, 2, "bytes remaining");
    ::std::assert_eq!(writer.num_chunks_written, 4, "chunks written");
    ::std::assert_eq!(writer.current_filename, part(dir.path(), "aa"), "current file name");
    ::std::assert_eq!(writer.filename_iterator.next(), Some(part(dir.path(), "ab")), "next chunk name");
    writer.inner.write_all(b"still open").unwrap();
    writer.inner.flush().unwrap();
    ::std::assert_eq!(::std::fs::read(part(dir.path(), "aa")).unwrap(), b"still open", "bytes written after the report");
    ''',
    'clearing_the_mark_lets_the_next_chunk_report_again': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let _ = writer.report_error(&::std::io::Error::from_raw_os_error(libc::ENOSPC));
    let exit_after_first = ::uucore::error::get_exit_code();
    ::uucore::error::set_exit_code(0);
    writer.error_reported = false;
    writer.current_filename = part(dir.path(), "ab");
    let _ = writer.report_error(&::std::io::Error::from_raw_os_error(libc::EIO));
    let exit_after_second = ::uucore::error::get_exit_code();
    let _ = writer.report_error(&::std::io::Error::from_raw_os_error(libc::EPIPE));
    let printed = stderr.finish();
    let first = part(dir.path(), "aa");
    let second = part(dir.path(), "ab");
    let expected = [
        line(first.to_str().unwrap(), "No space left on device"),
        line(second.to_str().unwrap(), "Input/output error"),
    ].concat();
    assert_bytes(&printed, &expected, "stderr bytes");
    ::std::assert_eq!((exit_after_first, exit_after_second), (1, 1), "exit codes after each report");
    ::std::assert!(writer.error_reported, "error_reported");
    ''',
    'the_exit_code_becomes_1_whatever_it_was': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let settings = settings_in(dir.path());
    let mut writer = ByteChunkWriter::new(3, &settings).unwrap();
    let _exit = ExitCode::set(0);
    let stderr = StderrCapture::start(dir.path().join("stderr"));
    let mut after = Vec::new();
    for previous in [0, 1, 2, 42, -1, i32::MAX] {
        writer.error_reported = false;
        ::uucore::error::set_exit_code(previous);
        let _ = writer.report_error(&::std::io::Error::other("failed"));
        after.push(::uucore::error::get_exit_code());
    }
    let printed = stderr.finish();
    ::std::assert_eq!(after, [1; 6], "exit codes after each report");
    let name = part(dir.path(), "aa");
    assert_bytes(&printed, &line(name.to_str().unwrap(), "failed").repeat(6), "stderr bytes");
    ''',
}
