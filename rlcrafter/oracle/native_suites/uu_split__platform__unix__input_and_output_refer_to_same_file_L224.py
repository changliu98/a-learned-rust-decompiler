"""Supplemental cases for uu_split::platform::unix::input_and_output_refer_to_same_file."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 7358
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::{File, OpenOptions};
use ::std::io::{Read, Seek, SeekFrom, Write};
use ::std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use ::std::os::unix::ffi::OsStrExt;
use ::std::os::unix::fs::PermissionsExt;
use ::std::path::{Path, PathBuf};
use ::uucore::libc;

fn check(input: impl AsRef<OsStr>, output: &File, expected: bool, label: &str) {
    let input = input.as_ref();
    let actual = input_and_output_refer_to_same_file(input, output);
    ::std::assert_eq!(actual, expected, "{label}: input {:?}", shown(input));
}

/// The name itself, or its length and last 60 bytes when it is longer than 300 bytes.
fn shown(name: &OsStr) -> String {
    let bytes = name.as_bytes();
    if bytes.len() <= 300 {
        return ::std::format!("{name:?}");
    }
    ::std::format!("<{} bytes ending {:?}>", bytes.len(), OsStr::from_bytes(&bytes[bytes.len() - 60..]))
}

fn write_file(path: &Path, bytes: &[u8]) {
    ::std::fs::write(path, bytes).unwrap();
}

fn symlink(target: impl AsRef<Path>, link: &Path) {
    ::std::os::unix::fs::symlink(target, link).unwrap();
}

fn joined(base: &Path, suffix: &[u8]) -> OsString {
    let mut name = base.as_os_str().to_os_string();
    name.push(OsStr::from_bytes(suffix));
    name
}

/// `dir` followed by "/." components and then "/" and `name`, at least `minimum` bytes long.
fn padded(dir: &Path, name: &str, minimum: usize) -> OsString {
    let mut path = dir.as_os_str().to_os_string();
    while path.len() + 1 + name.len() < minimum {
        path.push("/.");
    }
    path.push("/");
    path.push(name);
    path
}

fn proc_fd(fd: i32) -> String {
    ::std::format!("/proc/self/fd/{fd}")
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
}

fn status_flags(file: &File) -> i32 {
    let flags = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFL) };
    ::std::assert!(flags >= 0, "fcntl(F_GETFL)");
    flags
}

/// A pipe whose read end is non-blocking: reading it while the write end is open returns at once.
fn nonblocking_pipe() -> (::std::io::PipeReader, ::std::io::PipeWriter) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let flags = unsafe { libc::fcntl(reader.as_raw_fd(), libc::F_GETFL) };
    ::std::assert!(flags >= 0, "fcntl(F_GETFL) on the pipe");
    ::std::assert_eq!(unsafe { libc::fcntl(reader.as_raw_fd(), libc::F_SETFL, flags | libc::O_NONBLOCK) }, 0,
        "fcntl(F_SETFL) on the pipe");
    (reader, writer)
}

fn memfd(bytes: &[u8]) -> File {
    let fd = unsafe { libc::memfd_create(c"rlcrafter-same-file".as_ptr(), libc::MFD_CLOEXEC) };
    ::std::assert!(fd >= 0, "memfd_create");
    let mut file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
    file.write_all(bytes).unwrap();
    file
}

/// Puts `fd` on descriptor 0 (or closes descriptor 0) until dropped.
struct StdinGuard(i32);

impl StdinGuard {
    fn set(fd: Option<i32>) -> Self {
        let saved = unsafe { libc::fcntl(0, libc::F_DUPFD_CLOEXEC, 3) };
        ::std::assert!(saved >= 0, "duplicating descriptor 0");
        let status = match fd {
            Some(fd) => unsafe { libc::dup2(fd, 0) },
            None => unsafe { libc::close(0) },
        };
        ::std::assert!(status >= 0, "replacing descriptor 0");
        Self(saved)
    }
}

impl Drop for StdinGuard {
    fn drop(&mut self) {
        unsafe {
            libc::dup2(self.0, 0);
            libc::close(self.0);
        }
    }
}

struct CwdGuard(PathBuf);

impl CwdGuard {
    fn enter(dir: &Path) -> Self {
        let previous = ::std::env::current_dir().unwrap();
        ::std::env::set_current_dir(dir).unwrap();
        Self(previous)
    }
}

impl Drop for CwdGuard {
    fn drop(&mut self) {
        let _ = ::std::env::set_current_dir(&self.0);
    }
}

struct ModeGuard {
    path: PathBuf,
    mode: u32,
}

impl ModeGuard {
    fn set(path: &Path, mode: u32) -> Self {
        let previous = ::std::fs::symlink_metadata(path).unwrap().permissions().mode() & 0o7777;
        ::std::fs::set_permissions(path, ::std::fs::Permissions::from_mode(mode)).unwrap();
        Self { path: path.to_path_buf(), mode: previous }
    }
}

impl Drop for ModeGuard {
    fn drop(&mut self) {
        let _ = ::std::fs::set_permissions(&self.path, ::std::fs::Permissions::from_mode(self.mode));
    }
}
'''
CASES = {
    'handles_on_the_input_path_and_its_hard_links_are_the_same_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join("input");
    let hard = dir.path().join("hard-link");
    write_file(&input, b"input bytes");
    ::std::fs::hard_link(&input, &hard).unwrap();
    let handles = [
        ("read-only handle", File::open(&input).unwrap()),
        ("write-only handle", OpenOptions::new().write(true).open(&input).unwrap()),
        ("read-write handle", OpenOptions::new().read(true).write(true).open(&input).unwrap()),
        ("append handle", OpenOptions::new().append(true).open(&input).unwrap()),
        ("read-only handle opened through the hard link", File::open(&hard).unwrap()),
    ];
    for (label, handle) in &handles {
        check(&input, handle, true, label);
        check(&hard, handle, true, &::std::format!("{label}, hard-link input"));
    }
    ::std::assert_eq!(::std::fs::read(&input).unwrap(), b"input bytes", "input bytes");
    ''',
    'distinct_files_are_not_the_same_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let first = dir.path().join("first");
    let second = dir.path().join("second");
    let copy = dir.path().join("copy");
    let empty_a = dir.path().join("empty-a");
    let empty_b = dir.path().join("empty-b");
    write_file(&first, b"same bytes");
    write_file(&second, b"same bytes");
    ::std::fs::copy(&first, &copy).unwrap();
    let first_handle = File::open(&first).unwrap();
    check(&second, &first_handle, false, "file with identical bytes");
    check(&copy, &first_handle, false, "copy");
    check(dir.path(), &first_handle, false, "parent directory");
    check(&first, &File::open(&second).unwrap(), false, "handle on the other file");
    let empty = File::create(&empty_a).unwrap();
    write_file(&empty_b, b"");
    check(&empty_b, &empty, false, "two empty files");
    check(&empty_a, &empty, true, "the empty file itself");
    ''',
    'symlinked_inputs_are_followed': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let target = dir.path().join("target");
    let other = dir.path().join("other");
    write_file(&target, b"target bytes");
    write_file(&other, b"other bytes");
    let absolute = dir.path().join("absolute-link");
    let relative = dir.path().join("relative-link");
    let chain = dir.path().join("chain-link");
    let to_other = dir.path().join("other-link");
    let to_dir = dir.path().join("directory-link");
    symlink(&target, &absolute);
    symlink("target", &relative);
    symlink("relative-link", &chain);
    symlink("other", &to_other);
    symlink(".", &to_dir);
    let output = OpenOptions::new().write(true).open(&target).unwrap();
    check(&absolute, &output, true, "absolute symbolic link to the output");
    check(&relative, &output, true, "relative symbolic link to the output");
    check(&chain, &output, true, "chain of symbolic links to the output");
    check(to_dir.join("target"), &output, true, "output reached through a directory link");
    check(to_dir.join("chain-link"), &output, true, "chain reached through a directory link");
    check(&to_other, &output, false, "symbolic link to another file");
    check(&to_dir, &output, false, "symbolic link to the directory");
    ::std::assert_eq!(::std::fs::read(&target).unwrap(), b"target bytes", "target bytes");
    ''',
    'handles_opened_through_symlinks_identify_their_targets': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let target = dir.path().join("target");
    let other = dir.path().join("other");
    let link = dir.path().join("link");
    write_file(&target, b"target bytes");
    write_file(&other, b"other bytes");
    symlink("target", &link);
    let output = File::open(&link).unwrap();
    check(&target, &output, true, "target of the link the handle was opened through");
    check(&link, &output, true, "the link the handle was opened through");
    check(&other, &output, false, "another file");
    ::std::assert!(::std::fs::symlink_metadata(&link).unwrap().file_type().is_symlink(), "link kept");
    ''',
    'inputs_that_cannot_be_resolved_are_not_the_same_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let output_path = dir.path().join("output");
    let plain = dir.path().join("plain");
    write_file(&output_path, b"output bytes");
    write_file(&plain, b"plain bytes");
    let dangling = dir.path().join("dangling-link");
    let self_loop = dir.path().join("self-loop");
    symlink(dir.path().join("missing-target"), &dangling);
    symlink("self-loop", &self_loop);
    let output = File::open(&output_path).unwrap();
    let inputs: [(&str, OsString); 12] = [
        ("missing path", dir.path().join("missing").into_os_string()),
        ("dangling symbolic link", dangling.clone().into_os_string()),
        ("self-referencing symbolic link", self_loop.clone().into_os_string()),
        ("empty path", OsString::new()),
        ("output path followed by a NUL byte", joined(&output_path, b"\0suffix")),
        ("output path with a NUL byte inside", OsStr::from_bytes(b"out\0put").to_os_string()),
        ("one NUL byte", OsStr::from_bytes(b"\0").to_os_string()),
        ("output path with a trailing slash", joined(&output_path, b"/")),
        ("output path followed by /.", joined(&output_path, b"/.")),
        ("path below a regular file", plain.join("x").into_os_string()),
        ("256-byte component", dir.path().join("c".repeat(256)).into_os_string()),
        ("output path padded with /. to 4096 bytes or more", padded(dir.path(), "output", 4096)),
    ];
    for (label, input) in &inputs {
        check(input, &output, false, label);
    }
    let barely = padded(dir.path(), "output", 4000);
    check(&barely, &output, true, "output path padded with /. to under 4096 bytes");
    ''',
    'resolution_needs_search_permission_but_not_read_permission': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let locked = dir.path().join("locked");
    let inner = locked.join("inner");
    let secret = dir.path().join("secret");
    ::std::fs::create_dir(&locked).unwrap();
    write_file(&inner, b"inner bytes");
    write_file(&secret, b"secret bytes");
    let inner_handle = File::open(&inner).unwrap();
    let secret_handle = File::open(&secret).unwrap();
    {
        let _mode = ModeGuard::set(&locked, 0o000);
        check(&inner, &inner_handle, false, "input below a 0000 directory");
    }
    {
        let _mode = ModeGuard::set(&locked, 0o100);
        check(&inner, &inner_handle, true, "input below a search-only 0100 directory");
    }
    let _mode = ModeGuard::set(&secret, 0o000);
    check(&secret, &secret_handle, true, "0000 input opened before its mode changed");
    ''',
    'dash_input_is_standard_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let target = dir.path().join("target");
    let hard = dir.path().join("target-hard-link");
    let other = dir.path().join("other");
    write_file(&target, b"target bytes");
    write_file(&other, b"other bytes");
    ::std::fs::hard_link(&target, &hard).unwrap();
    let output = OpenOptions::new().write(true).open(&hard).unwrap();
    let target_reader = File::open(&target).unwrap();
    let other_reader = File::open(&other).unwrap();
    let null_reader = File::open("/dev/null").unwrap();
    let null_writer = OpenOptions::new().write(true).open("/dev/null").unwrap();
    let (pipe_reader, pipe_writer) = nonblocking_pipe();
    let pipe_output = File::from(OwnedFd::from(pipe_writer));
    {
        let _stdin = StdinGuard::set(Some(target_reader.as_raw_fd()));
        check("-", &output, true, "standard input on the output's file");
    }
    {
        let _stdin = StdinGuard::set(Some(other_reader.as_raw_fd()));
        check("-", &output, false, "standard input on another file");
    }
    {
        let _stdin = StdinGuard::set(Some(null_reader.as_raw_fd()));
        check("-", &null_writer, true, "standard input and the output on /dev/null");
        check("-", &output, false, "standard input /dev/null, output a regular file");
    }
    {
        let _stdin = StdinGuard::set(Some(pipe_reader.as_raw_fd()));
        check("-", &pipe_output, true, "standard input on the read end of the output pipe");
        check("-", &output, false, "standard input on a pipe, output a regular file");
    }
    ''',
    'only_the_exact_name_dash_means_standard_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let _cwd = CwdGuard::enter(dir.path());
    write_file(Path::new("-"), b"dash file bytes");
    for alias in ["--", "- ", " -", "-\n"] {
        ::std::fs::hard_link("-", alias).unwrap();
    }
    let output = File::open("-").unwrap();
    let null = File::open("/dev/null").unwrap();
    let _stdin = StdinGuard::set(Some(null.as_raw_fd()));
    check("-", &output, false, "- with standard input on /dev/null");
    check("./-", &output, true, "./-");
    check(dir.path().join("-"), &output, true, "absolute path of the file named -");
    for alias in ["--", "- ", " -", "-\n"] {
        check(alias, &output, true, &::std::format!("hard link {alias:?}"));
    }
    check("-/", &output, false, "-/");
    ''',
    'closed_standard_input_matches_no_handle_until_its_descriptor_is_reused': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("output");
    write_file(&path, b"output bytes");
    let output = File::open(&path).unwrap();
    let _stdin = StdinGuard::set(None);
    check("-", &output, false, "descriptor 0 closed");
    let reopened = File::open(&path).unwrap();
    ::std::assert_eq!(reopened.as_raw_fd(), 0, "descriptor of the handle opened while descriptor 0 was closed");
    check("-", &reopened, true, "output handle on descriptor 0");
    check("-", &output, true, "another handle on the file now on descriptor 0");
    check(&path, &reopened, true, "output path with the handle on descriptor 0");
    ::std::mem::drop(reopened);
    check("-", &output, false, "descriptor 0 closed again");
    ''',
    'directories_and_devices_are_compared_by_identity': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let sub = dir.path().join("sub");
    ::std::fs::create_dir_all(sub.join("inner")).unwrap();
    let directory = File::open(&sub).unwrap();
    check(&sub, &directory, true, "directory path");
    check(joined(&sub, b"/"), &directory, true, "directory path with a trailing slash");
    check(sub.join("."), &directory, true, "directory path followed by /.");
    check(sub.join("inner").join(".."), &directory, true, "directory reached through inner/..");
    check(dir.path(), &directory, false, "parent directory");
    check(sub.join("inner"), &directory, false, "child directory");
    let null = OpenOptions::new().write(true).open("/dev/null").unwrap();
    check("/dev/null", &null, true, "/dev/null");
    check("/dev/./null", &null, true, "/dev/./null");
    check("/dev/zero", &null, false, "/dev/zero");
    ''',
    'proc_self_fd_aliases_are_followed': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("file");
    let other_path = dir.path().join("other");
    write_file(&path, b"file bytes");
    write_file(&other_path, b"other bytes");
    let output = File::open(&path).unwrap();
    let other = File::open(&other_path).unwrap();
    check(proc_fd(output.as_raw_fd()), &output, true, "/proc/self/fd alias of the output");
    check(proc_fd(other.as_raw_fd()), &output, false, "/proc/self/fd alias of another file");
    let anonymous = memfd(b"anonymous bytes");
    check(proc_fd(anonymous.as_raw_fd()), &anonymous, true, "/proc/self/fd alias of a memfd");
    check(proc_fd(anonymous.as_raw_fd()), &output, false, "memfd alias with a regular output");
    let (reader, writer) = ::std::io::pipe().unwrap();
    let pipe_output = File::from(OwnedFd::from(writer));
    check(proc_fd(reader.as_raw_fd()), &pipe_output, true, "alias of the read end with the write end as output");
    check(proc_fd(pipe_output.as_raw_fd()), &output, false, "pipe alias with a regular output");
    ''',
    'calls_leave_offsets_handles_and_standard_input_unchanged': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("output");
    write_file(&path, b"0123456789");
    let mut output = OpenOptions::new().read(true).write(true).open(&path).unwrap();
    output.seek(SeekFrom::Start(3)).unwrap();
    let flags = status_flags(&output);
    let (mut pipe_reader, mut pipe_writer) = ::std::io::pipe().unwrap();
    pipe_writer.write_all(b"pending standard input").unwrap();
    ::std::mem::drop(pipe_writer);
    {
        let _stdin = StdinGuard::set(Some(pipe_reader.as_raw_fd()));
        let descriptors = open_fd_count();
        check("-", &output, false, "standard input on a pipe");
        check(&path, &output, true, "output path");
        check(dir.path().join("missing"), &output, false, "missing input");
        ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the calls");
    }
    ::std::assert_eq!(output.stream_position().unwrap(), 3, "output offset after the calls");
    ::std::assert_eq!(status_flags(&output), flags, "output status flags after the calls");
    output.write_all(b"X").unwrap();
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"012X456789", "bytes after writing at the kept offset");
    let mut pending = Vec::new();
    pipe_reader.read_to_end(&mut pending).unwrap();
    ::std::assert_eq!(pending, b"pending standard input", "standard input bytes after the calls");
    ''',
    'non_utf8_input_names_are_resolved_byte_for_byte': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let input = dir.path().join(OsStr::from_bytes(b"in-\xff"));
    let hard = dir.path().join(OsStr::from_bytes(b"\xfe\xff-hard"));
    write_file(&input, b"non-UTF-8 name");
    ::std::fs::hard_link(&input, &hard).unwrap();
    let output = File::open(&hard).unwrap();
    check(&input, &output, true, "non-UTF-8 input name");
    check(&hard, &output, true, "non-UTF-8 hard link");
    check(dir.path().join(OsStr::from_bytes(b"in-\xfe")), &output, false, "name differing in its last byte");
    check(dir.path().join("in-\u{fffd}"), &output, false, "name with U+FFFD in place of the byte");
    ''',
}
