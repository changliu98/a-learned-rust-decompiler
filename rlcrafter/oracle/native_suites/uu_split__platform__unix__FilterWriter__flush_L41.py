"""Supplemental cases for uu_split::platform::unix::FilterWriter::flush."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 1215
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::io::{ErrorKind, PipeReader, Read, Write};
use ::std::os::fd::{AsRawFd, OwnedFd, RawFd};
use ::std::path::Path;
use ::std::process::{ChildStdin, ExitStatus, Stdio};
use ::uucore::libc;

const PAGE: usize = 4096;
const STDIN_PANIC: &str = "failed to get shell stdin";

fn fd_flags(fd: RawFd, command: libc::c_int) -> libc::c_int {
    let value = unsafe { libc::fcntl(fd, command) };
    ::std::assert!(value >= 0, "fcntl({fd}, {command})");
    value
}

fn set_nonblocking(fd: RawFd) {
    let flags = fd_flags(fd, libc::F_GETFL);
    ::std::assert_eq!(unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) }, 0,
        "F_SETFL on descriptor {fd}");
}

/// A pipe holding at most one page, with both ends non-blocking.
fn page_pipe() -> (PipeReader, OwnedFd) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let capacity = unsafe { libc::fcntl(writer.as_raw_fd(), libc::F_SETPIPE_SZ, PAGE as libc::c_int) };
    ::std::assert_eq!(capacity, PAGE as libc::c_int, "pipe capacity");
    set_nonblocking(reader.as_raw_fd());
    set_nonblocking(writer.as_raw_fd());
    (reader, OwnedFd::from(writer))
}

/// A filter whose shell process runs `exit 0` with null standard streams; `stdin` is its shell stdin.
fn filter_with(stdin: Option<OwnedFd>) -> FilterWriter {
    let mut shell_process = ::std::process::Command::new("/bin/sh")
        .args(["-c", "exit 0"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    shell_process.stdin = stdin.map(ChildStdin::from);
    FilterWriter { shell_process }
}

fn stdin_fd(writer: &FilterWriter) -> Option<RawFd> {
    writer.shell_process.stdin.as_ref().map(|stdin| stdin.as_raw_fd())
}

/// The bytes available on a non-blocking reader, and whether it reported end of file.
fn drain(reader: &mut PipeReader) -> (Vec<u8>, bool) {
    let mut bytes = Vec::new();
    let mut chunk = [0u8; 8192];
    loop {
        match reader.read(&mut chunk) {
            Ok(0) => return (bytes, true),
            Ok(count) => bytes.extend_from_slice(&chunk[..count]),
            Err(error) if error.kind() == ErrorKind::WouldBlock => return (bytes, false),
            Err(error) => ::std::panic!("reading the pipe: {error}"),
        }
    }
}

fn shown(bytes: &[u8]) -> String {
    if bytes.len() <= 200 {
        bytes.escape_ascii().to_string()
    } else {
        ::std::format!("<{} bytes starting \"{}\">", bytes.len(), bytes[..48].escape_ascii())
    }
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    ::std::assert!(actual == expected, "{label}: \"{}\"; expected \"{}\"", shown(actual), shown(expected));
}

fn flushed(result: ::std::io::Result<()>) -> ::std::result::Result<(), String> {
    result.map_err(|error| error.to_string())
}

fn panic_text(payload: &(dyn ::std::any::Any + Send)) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        (*text).to_string()
    } else if let Some(text) = payload.downcast_ref::<String>() {
        text.clone()
    } else {
        "<panic payload that is not text>".to_string()
    }
}

/// Sets one environment variable until dropped, then restores its previous state.
struct EnvGuard {
    key: &'static str,
    previous: Option<OsString>,
}

impl EnvGuard {
    fn set(key: &'static str, value: impl AsRef<OsStr>) -> Self {
        let previous = ::std::env::var_os(key);
        unsafe { ::std::env::set_var(key, value) };
        Self { key, previous }
    }
}

impl Drop for EnvGuard {
    fn drop(&mut self) {
        match self.previous.take() {
            Some(value) => unsafe { ::std::env::set_var(self.key, value) },
            None => unsafe { ::std::env::remove_var(self.key) },
        }
    }
}

/// A filter from `FilterWriter::new` with SHELL=/bin/sh and `path` as FILE.
fn spawned(command: &str, path: &Path) -> FilterWriter {
    let _shell = EnvGuard::set("SHELL", "/bin/sh");
    FilterWriter::new(command, path.as_os_str()).unwrap()
}

/// Closes the shell stdin and waits for the shell process.
fn finish(writer: &mut FilterWriter) -> ExitStatus {
    ::std::mem::drop(writer.shell_process.stdin.take());
    writer.shell_process.wait().unwrap()
}

/// Waits until the shell process has exited, leaving it unreaped for `wait`.
fn exited_unreaped(writer: &FilterWriter) {
    let mut info: libc::siginfo_t = unsafe { ::std::mem::zeroed() };
    let status = unsafe {
        libc::waitid(libc::P_PID, writer.shell_process.id(), &mut info, libc::WEXITED | libc::WNOWAIT)
    };
    ::std::assert_eq!(status, 0, "waitid on the shell process");
}
'''
CASES = {
    'flush_returns_ok_and_sends_nothing': r'''
    let (mut reader, stdin) = page_pipe();
    let fd = stdin.as_raw_fd();
    let mut writer = filter_with(Some(stdin));
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, b"", "bytes on the pipe after the flush");
    ::std::assert!(!closed, "pipe still open after the flush");
    ::std::assert_eq!(stdin_fd(&writer), Some(fd), "shell stdin descriptor after the flush");
    ''',
    'flush_keeps_the_bytes_queued_before_it': r'''
    let (mut reader, stdin) = page_pipe();
    let mut queue = ::std::fs::File::from(stdin);
    let queued = queue.write(b"queued before the flush").map_err(|error| error.to_string());
    let mut writer = filter_with(Some(OwnedFd::from(queue)));
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result");
    ::std::assert_eq!(queued, Ok(23), "bytes queued on the pipe before the flush");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, b"queued before the flush", "bytes on the pipe after the flush");
    ::std::assert!(!closed, "pipe still open after the flush");
    ''',
    'flush_after_the_shell_stdin_was_taken_panics_with_the_expect_message': r'''
    let (mut reader, stdin) = page_pipe();
    let mut writer = filter_with(Some(stdin));
    ::std::mem::drop(writer.shell_process.stdin.take());
    let outcome = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| writer.flush()));
    let payload = match outcome {
        Ok(result) => ::std::panic!("returned {:?} instead of panicking", flushed(result)),
        Err(payload) => payload,
    };
    ::std::assert_eq!(panic_text(payload.as_ref()), STDIN_PANIC, "panic message");
    ::std::assert!(writer.shell_process.stdin.is_none(), "shell stdin after the panic");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, b"", "bytes on the pipe");
    ::std::assert!(closed, "pipe closed once the shell stdin was taken");
    ''',
    'flush_with_a_closed_reader_returns_ok': r'''
    let (reader, stdin) = page_pipe();
    let fd = stdin.as_raw_fd();
    let mut writer = filter_with(Some(stdin));
    ::std::mem::drop(reader);
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result after the reader closed");
    ::std::assert_eq!(stdin_fd(&writer), Some(fd), "shell stdin descriptor after the flush");
    let after = writer.shell_process.stdin.as_mut()
        .map(|stdin| stdin.write(b"x").map_err(|error| error.raw_os_error()));
    ::std::assert_eq!(after, Some(Err(Some(libc::EPIPE))), "write through the shell stdin after the flush");
    ''',
    'flush_with_a_full_pipe_returns_ok_and_keeps_its_bytes': r'''
    let (mut reader, stdin) = page_pipe();
    let mut queue = ::std::fs::File::from(stdin);
    let queued = queue.write(&[b'q'; PAGE]).map_err(|error| error.to_string());
    let mut writer = filter_with(Some(OwnedFd::from(queue)));
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush result on the full pipe");
    ::std::assert_eq!(queued, Ok(PAGE), "bytes queued on the pipe before the flush");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, &[b'q'; PAGE], "bytes on the pipe after the flush");
    ::std::assert!(!closed, "pipe still open after the flush");
    ''',
    'repeated_flushes_keep_the_descriptor_and_its_flags': r'''
    let (mut reader, stdin) = page_pipe();
    let fd = stdin.as_raw_fd();
    let status_before = fd_flags(fd, libc::F_GETFL);
    let descriptor_before = fd_flags(fd, libc::F_GETFD);
    let mut writer = filter_with(Some(stdin));
    let first = writer.flush();
    let second = writer.flush();
    let third = writer.flush();
    ::std::assert_eq!([flushed(first), flushed(second), flushed(third)], [Ok(()), Ok(()), Ok(())],
        "results of three flushes");
    ::std::assert_eq!(stdin_fd(&writer), Some(fd), "shell stdin descriptor after the flushes");
    ::std::assert_eq!(fd_flags(fd, libc::F_GETFL), status_before, "status flags of the shell stdin");
    ::std::assert_eq!(fd_flags(fd, libc::F_GETFD), descriptor_before, "descriptor flags of the shell stdin");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, b"", "bytes on the pipe after the flushes");
    ::std::assert!(!closed, "pipe still open after the flushes");
    ''',
    'flush_keeps_a_spawned_shell_running_and_receiving': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-aa");
    let mut writer = spawned("cat > \"$FILE\"", &path);
    let first = writer.flush();
    ::std::assert_eq!(flushed(first), Ok(()), "flush before any bytes");
    let running = writer.shell_process.try_wait().map_err(|error| error.to_string());
    ::std::assert_eq!(running, Ok(None), "shell process state after the flush");
    let sent = writer.shell_process.stdin.as_mut()
        .map(|stdin| stdin.write_all(b"between flushes|").map_err(|error| error.to_string()));
    ::std::assert_eq!(sent, Some(Ok(())), "bytes sent after the first flush");
    ::std::assert_eq!(flushed(writer.flush()), Ok(()), "flush after bytes");
    let sent = writer.shell_process.stdin.as_mut()
        .map(|stdin| stdin.write_all(b"after").map_err(|error| error.to_string()));
    ::std::assert_eq!(sent, Some(Ok(())), "bytes sent after the second flush");
    let status = finish(&mut writer);
    ::std::assert_eq!(status.code(), Some(0), "shell exit status");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"between flushes|after", "bytes the shell process wrote");
    ''',
    'flush_after_the_spawned_shell_exited_returns_ok': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut writer = spawned("exit 0", &dir.path().join("x-aa"));
    exited_unreaped(&writer);
    let result = writer.flush();
    ::std::assert_eq!(flushed(result), Ok(()), "flush after the shell exited");
    ::std::assert!(writer.shell_process.stdin.is_some(), "shell stdin after the flush");
    let after = writer.shell_process.stdin.as_mut()
        .map(|stdin| stdin.write(b"x").map_err(|error| error.raw_os_error()));
    ::std::assert_eq!(after, Some(Err(Some(libc::EPIPE))), "write through the shell stdin after the flush");
    let status = finish(&mut writer);
    ::std::assert_eq!(status.code(), Some(0), "shell exit status");
    ''',
}
