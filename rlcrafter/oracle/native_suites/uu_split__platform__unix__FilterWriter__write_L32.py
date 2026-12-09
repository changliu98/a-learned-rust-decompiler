"""Supplemental cases for uu_split::platform::unix::FilterWriter::write."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 915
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

fn set_nonblocking(fd: RawFd) {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    ::std::assert!(flags >= 0, "F_GETFL on descriptor {fd}");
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

fn counted(result: ::std::io::Result<usize>, label: &str) -> usize {
    match result {
        Ok(count) => count,
        Err(error) => ::std::panic!("{label}: returned the error {error}"),
    }
}

fn assert_os_error(result: ::std::io::Result<usize>, errno: i32, kind: ErrorKind, text: &str, label: &str) {
    let error = match result {
        Ok(count) => ::std::panic!("{label}: returned Ok({count})"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.raw_os_error(), Some(errno), "{label}: raw OS error");
    ::std::assert_eq!(error.kind(), kind, "{label}: error kind");
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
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
    'write_sends_the_bytes_to_shell_stdin_and_returns_their_count': r'''
    let (mut reader, stdin) = page_pipe();
    let fd = stdin.as_raw_fd();
    let mut writer = filter_with(Some(stdin));
    let result = writer.write(b"chunk aa\n");
    ::std::assert_eq!(counted(result, "write"), 9, "returned count");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, b"chunk aa\n", "bytes on the pipe");
    ::std::assert!(!closed, "pipe still open after the write");
    ::std::assert_eq!(stdin_fd(&writer), Some(fd), "shell stdin descriptor after the write");
    ''',
    'successive_writes_arrive_in_order_with_every_byte_value': r'''
    let (mut reader, stdin) = page_pipe();
    let mut writer = filter_with(Some(stdin));
    let every: Vec<u8> = (0..=255u8).collect();
    let pieces: [&[u8]; 4] = [b"first,", &every[..128], &every[128..], b",last"];
    let mut expected = Vec::new();
    for (index, piece) in pieces.iter().enumerate() {
        let result = writer.write(piece);
        let label = ::std::format!("write {index} of {} bytes", piece.len());
        ::std::assert_eq!(counted(result, &label), piece.len(), "{label}: returned count");
        expected.extend_from_slice(piece);
    }
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, &expected, "bytes on the pipe");
    ::std::assert!(!closed, "pipe still open after the writes");
    ''',
    'empty_buffers_return_zero_and_send_nothing': r'''
    let (mut reader, stdin) = page_pipe();
    let mut writer = filter_with(Some(stdin));
    let first = writer.write(b"");
    ::std::assert_eq!(counted(first, "empty write"), 0, "empty write: returned count");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, b"", "bytes after the empty write");
    ::std::assert!(!closed, "pipe still open after the empty write");
    ::std::assert_eq!(counted(writer.write(b"x"), "one-byte write"), 1, "one-byte write: returned count");
    ::std::assert_eq!(counted(writer.write(b""), "empty write after one byte"), 0,
        "empty write after one byte: returned count");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, b"x", "bytes after one byte and an empty write");
    ::std::assert!(!closed, "pipe still open after the writes");
    ''',
    'a_buffer_larger_than_the_free_space_is_written_once_and_partially': r'''
    let (mut reader, stdin) = page_pipe();
    let mut writer = filter_with(Some(stdin));
    let data: Vec<u8> = (0..10_000u32).map(|index| (index * 7 % 251) as u8).collect();
    let first = writer.write(&data);
    ::std::assert_eq!(counted(first, "10000 bytes into an empty one-page pipe"), PAGE,
        "10000 bytes into an empty one-page pipe: returned count");
    let (bytes, _) = drain(&mut reader);
    assert_bytes(&bytes, &data[..PAGE], "bytes after the first write");
    ::std::assert_eq!(counted(writer.write(&data[PAGE..]), "remaining 5904 bytes"), PAGE,
        "remaining 5904 bytes: returned count");
    let (bytes, _) = drain(&mut reader);
    assert_bytes(&bytes, &data[PAGE..2 * PAGE], "bytes after the second write");
    ::std::assert_eq!(counted(writer.write(&data[2 * PAGE..]), "remaining 1808 bytes"), 1808,
        "remaining 1808 bytes: returned count");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, &data[2 * PAGE..], "bytes after the third write");
    ::std::assert!(!closed, "pipe still open after the writes");
    ''',
    'a_full_pipe_returns_would_block_and_keeps_the_queued_bytes': r'''
    let (mut reader, stdin) = page_pipe();
    let mut writer = filter_with(Some(stdin));
    let filled = writer.write(&[b'a'; PAGE]);
    ::std::assert_eq!(counted(filled, "one page into the empty pipe"), PAGE, "one page: returned count");
    assert_os_error(writer.write(b"b"), libc::EAGAIN, ErrorKind::WouldBlock,
        "Resource temporarily unavailable (os error 11)", "one byte into the full pipe");
    assert_os_error(writer.write(&[b'c'; 2 * PAGE]), libc::EAGAIN, ErrorKind::WouldBlock,
        "Resource temporarily unavailable (os error 11)", "two pages into the full pipe");
    ::std::assert_eq!(counted(writer.write(b""), "empty write into the full pipe"), 0,
        "empty write into the full pipe: returned count");
    let (bytes, closed) = drain(&mut reader);
    assert_bytes(&bytes, &[b'a'; PAGE], "bytes on the pipe");
    ::std::assert!(!closed, "pipe still open after the writes");
    ''',
    'a_closed_reader_returns_broken_pipe': r'''
    let (reader, stdin) = page_pipe();
    let fd = stdin.as_raw_fd();
    let mut writer = filter_with(Some(stdin));
    ::std::mem::drop(reader);
    let result = writer.write(b"lost bytes");
    assert_os_error(result, libc::EPIPE, ErrorKind::BrokenPipe, "Broken pipe (os error 32)",
        "write after the reader closed");
    ::std::assert_eq!(counted(writer.write(b""), "empty write after the reader closed"), 0,
        "empty write after the reader closed: returned count");
    ::std::assert_eq!(stdin_fd(&writer), Some(fd), "shell stdin descriptor after the writes");
    ''',
    'missing_shell_stdin_panics_with_the_expect_message': r'''
    let mut writer = filter_with(None);
    let outcome = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| writer.write(b"never sent")));
    let payload = match outcome {
        Ok(result) => ::std::panic!("returned {:?} instead of panicking", result.map_err(|error| error.to_string())),
        Err(payload) => payload,
    };
    ::std::assert_eq!(panic_text(payload.as_ref()), STDIN_PANIC, "panic message");
    ::std::assert!(writer.shell_process.stdin.is_none(), "shell stdin after the panic");
    ''',
    'spawned_filter_receives_every_write_in_order': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-aa");
    let mut writer = spawned("cat > \"$FILE\"", &path);
    let pieces: [&[u8]; 3] = [b"alpha\n", b"", b"\x00\xff beta"];
    for (index, piece) in pieces.iter().enumerate() {
        let result = writer.write(piece);
        let label = ::std::format!("write {index} of {} bytes", piece.len());
        ::std::assert_eq!(counted(result, &label), piece.len(), "{label}: returned count");
    }
    let status = finish(&mut writer);
    ::std::assert_eq!(status.code(), Some(0), "shell exit status");
    assert_bytes(&::std::fs::read(&path).unwrap(), b"alpha\n\x00\xff beta", "bytes the shell process wrote");
    ''',
    'write_after_the_spawned_shell_exited_returns_broken_pipe': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let mut writer = spawned("exit 0", &dir.path().join("x-aa"));
    exited_unreaped(&writer);
    let result = writer.write(b"late bytes");
    assert_os_error(result, libc::EPIPE, ErrorKind::BrokenPipe, "Broken pipe (os error 32)",
        "write after the shell exited");
    ::std::assert!(writer.shell_process.stdin.is_some(), "shell stdin after the error");
    let status = finish(&mut writer);
    ::std::assert_eq!(status.code(), Some(0), "shell exit status");
    ''',
    'one_write_larger_than_a_blocking_pipe_is_complete': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("x-ab");
    let mut writer = spawned("cat > \"$FILE\"", &path);
    let data: Vec<u8> = (0..200_000u32).map(|index| (index % 253) as u8).collect();
    let result = writer.write(&data);
    ::std::assert_eq!(counted(result, "200000-byte write"), data.len(), "200000-byte write: returned count");
    let status = finish(&mut writer);
    ::std::assert_eq!(status.code(), Some(0), "shell exit status");
    assert_bytes(&::std::fs::read(&path).unwrap(), &data, "bytes the shell process wrote");
    ''',
}
