"""Supplemental cases for uu_split::platform::unix::paths_refer_to_same_file."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/platform/unix.rs'
START = 7809
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::fs::File;
use ::std::io::{Read, Write};
use ::std::os::fd::{AsRawFd, OwnedFd};
use ::std::os::unix::ffi::OsStrExt;
use ::std::os::unix::fs::PermissionsExt;
use ::std::path::{Path, PathBuf};
use ::uucore::libc;

fn check(p1: impl AsRef<OsStr>, p2: impl AsRef<OsStr>, expected: bool, label: &str) {
    let (p1, p2) = (p1.as_ref(), p2.as_ref());
    let actual = paths_refer_to_same_file(p1, p2);
    ::std::assert_eq!(actual, expected, "{label}: {} and {}", shown(p1), shown(p2));
}

/// The name itself, or its length and last 60 bytes when it is longer than 300 bytes.
fn shown(name: &OsStr) -> String {
    let bytes = name.as_bytes();
    if bytes.len() <= 300 {
        return ::std::format!("{name:?}");
    }
    ::std::format!("<{} bytes ending {:?}>", bytes.len(), OsStr::from_bytes(&bytes[bytes.len() - 60..]))
}

fn write_file(path: impl AsRef<Path>, bytes: &[u8]) {
    ::std::fs::write(path, bytes).unwrap();
}

fn symlink(target: impl AsRef<Path>, link: impl AsRef<Path>) {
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

/// A pipe whose read end is non-blocking: reading it while the write end is open returns at once.
fn nonblocking_pipe() -> (::std::io::PipeReader, ::std::io::PipeWriter) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let flags = unsafe { libc::fcntl(reader.as_raw_fd(), libc::F_GETFL) };
    ::std::assert!(flags >= 0, "fcntl(F_GETFL) on the pipe");
    ::std::assert_eq!(unsafe { libc::fcntl(reader.as_raw_fd(), libc::F_SETFL, flags | libc::O_NONBLOCK) }, 0,
        "fcntl(F_SETFL) on the pipe");
    (reader, writer)
}

fn open_fd_count() -> usize {
    ::std::fs::read_dir("/proc/self/fd").unwrap().count()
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
    'a_path_itself_and_its_hard_links_are_the_same_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("path");
    let hard = dir.path().join("hard-link");
    let second = dir.path().join("second-hard-link");
    write_file(&path, b"path bytes");
    ::std::fs::hard_link(&path, &hard).unwrap();
    ::std::fs::hard_link(&path, &second).unwrap();
    check(&path, &path, true, "the same path twice");
    check(&path, &hard, true, "path and its hard link");
    check(&hard, &path, true, "hard link and its path");
    check(&hard, &second, true, "two hard links");
    let empty = dir.path().join("empty");
    write_file(&empty, b"");
    check(&empty, &empty, true, "an empty file twice");
    check(dir.path(), dir.path(), true, "a directory twice");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"path bytes", "path bytes");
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
    write_file(&empty_a, b"");
    write_file(&empty_b, b"");
    check(&first, &second, false, "files with identical bytes");
    check(&second, &first, false, "files with identical bytes, swapped");
    check(&first, &copy, false, "file and its copy");
    check(&empty_a, &empty_b, false, "two empty files");
    check(&first, dir.path(), false, "file and its directory");
    check(dir.path(), &first, false, "directory and a file in it");
    ''',
    'symbolic_links_are_followed_on_both_sides': r'''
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
    check(&absolute, &target, true, "absolute link first");
    check(&target, &absolute, true, "absolute link second");
    check(&relative, &chain, true, "relative link and a chain to the same target");
    check(&chain, &target, true, "chain first");
    check(&target, &chain, true, "chain second");
    check(to_dir.join("target"), &target, true, "target reached through a directory link");
    check(&to_dir, dir.path(), true, "directory link and its directory");
    check(&to_other, &target, false, "link to another file");
    check(&target, &to_other, false, "link to another file, second");
    check(&to_dir, &target, false, "directory link and a file");
    ::std::assert_eq!(::std::fs::read(&target).unwrap(), b"target bytes", "target bytes");
    ''',
    'spellings_of_one_path_resolve_alike': r'''
    let dir = ::tempfile::tempdir().unwrap();
    ::std::fs::create_dir(dir.path().join("sub")).unwrap();
    write_file(dir.path().join("in"), b"input bytes");
    let _cwd = CwdGuard::enter(dir.path());
    check("in", dir.path().join("in"), true, "relative and absolute");
    check("./in", "sub/../in", true, "./in and sub/../in");
    check("in", ".//in", true, "in and .//in");
    check(".", dir.path(), true, ". and the absolute directory");
    check("sub", "sub/", true, "sub and sub/");
    check("sub/.", "./sub//", true, "sub/. and ./sub//");
    check("/", "/..", true, "/ and /..");
    check("//", "/", true, "// and /");
    check("in", "in/", false, "in and in/");
    check("sub", "in", false, "sub and in");
    ''',
    'unresolvable_paths_are_never_the_same_file': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let file = dir.path().join("file");
    write_file(&file, b"file bytes");
    let dangling = dir.path().join("dangling-link");
    let self_loop = dir.path().join("self-loop");
    symlink(dir.path().join("missing-target"), &dangling);
    symlink("self-loop", &self_loop);
    let missing = dir.path().join("missing");
    let unresolvable: [(&str, OsString); 10] = [
        ("missing path", missing.clone().into_os_string()),
        ("dangling symbolic link", dangling.clone().into_os_string()),
        ("self-referencing symbolic link", self_loop.clone().into_os_string()),
        ("empty path", OsString::new()),
        ("file path followed by a NUL byte", joined(&file, b"\0suffix")),
        ("one NUL byte", OsStr::from_bytes(b"\0").to_os_string()),
        ("file path with a trailing slash", joined(&file, b"/")),
        ("path below a regular file", file.join("x").into_os_string()),
        ("256-byte component", dir.path().join("c".repeat(256)).into_os_string()),
        ("file path padded with /. to 4096 bytes or more", padded(dir.path(), "file", 4096)),
    ];
    for (label, path) in &unresolvable {
        check(path, path, false, &::std::format!("{label}, twice"));
        check(path, &file, false, &::std::format!("{label}, then an existing file"));
        check(&file, path, false, &::std::format!("an existing file, then {label}"));
    }
    check(padded(dir.path(), "file", 4000), &file, true, "file path padded with /. to under 4096 bytes");
    ''',
    'resolution_needs_search_permission_but_not_read_permission': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let locked = dir.path().join("locked");
    let inner = locked.join("inner");
    let outside = dir.path().join("outside-hard-link");
    let secret = dir.path().join("secret");
    ::std::fs::create_dir(&locked).unwrap();
    write_file(&inner, b"inner bytes");
    ::std::fs::hard_link(&inner, &outside).unwrap();
    write_file(&secret, b"secret bytes");
    {
        let _mode = ModeGuard::set(&locked, 0o000);
        check(&inner, &inner, false, "path below a 0000 directory, twice");
        check(&outside, &inner, false, "hard link outside, then the path below a 0000 directory");
        check(&inner, &outside, false, "path below a 0000 directory, then its hard link outside");
    }
    {
        let _mode = ModeGuard::set(&locked, 0o100);
        check(&inner, &outside, true, "path below a search-only 0100 directory and its hard link");
    }
    let _mode = ModeGuard::set(&secret, 0o000);
    check(&secret, &secret, true, "0000 file twice");
    ''',
    'dash_as_the_first_path_is_standard_input': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let target = dir.path().join("target");
    let hard = dir.path().join("target-hard-link");
    let other = dir.path().join("other");
    write_file(&target, b"target bytes");
    write_file(&other, b"other bytes");
    ::std::fs::hard_link(&target, &hard).unwrap();
    let target_reader = File::open(&target).unwrap();
    let null_reader = File::open("/dev/null").unwrap();
    let (pipe_reader, pipe_writer) = nonblocking_pipe();
    {
        let _stdin = StdinGuard::set(Some(target_reader.as_raw_fd()));
        check("-", &target, true, "standard input on the file");
        check("-", &hard, true, "standard input on the file, its hard link");
        check("-", &other, false, "standard input on the file, another file");
        check("-", "/proc/self/fd/0", true, "standard input on the file, /proc/self/fd/0");
    }
    {
        let _stdin = StdinGuard::set(Some(null_reader.as_raw_fd()));
        check("-", "/dev/null", true, "standard input /dev/null, /dev/null");
        check("-", &target, false, "standard input /dev/null, a regular file");
    }
    {
        let _stdin = StdinGuard::set(Some(pipe_reader.as_raw_fd()));
        check("-", "/proc/self/fd/0", true, "standard input on a pipe, /proc/self/fd/0");
        check("-", proc_fd(pipe_writer.as_raw_fd()), true, "standard input on a pipe, the write end");
        check("-", &target, false, "standard input on a pipe, a regular file");
    }
    ''',
    'dash_as_the_second_path_is_the_file_named_dash': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let elsewhere = ::tempfile::tempdir().unwrap();
    let other = dir.path().join("other");
    write_file(&other, b"other bytes");
    write_file(dir.path().join("-"), b"dash file bytes");
    ::std::fs::hard_link(dir.path().join("-"), dir.path().join("dash-hard-link")).unwrap();
    let other_reader = File::open(&other).unwrap();
    let dash_reader = File::open(dir.path().join("-")).unwrap();
    {
        let _cwd = CwdGuard::enter(dir.path());
        let _stdin = StdinGuard::set(Some(other_reader.as_raw_fd()));
        check(&other, "-", false, "the file on standard input, then -");
        check("dash-hard-link", "-", true, "hard link of the file named -, then -");
        check("-", "-", false, "standard input on another file, then -");
        check("-", &other, true, "-, then the file on standard input");
        check("./-", "-", true, "./-, then -");
    }
    {
        let _cwd = CwdGuard::enter(dir.path());
        let _stdin = StdinGuard::set(Some(dash_reader.as_raw_fd()));
        check("-", "-", true, "standard input on the file named -, then -");
    }
    {
        let _cwd = CwdGuard::enter(elsewhere.path());
        let _stdin = StdinGuard::set(Some(other_reader.as_raw_fd()));
        check("-", &other, true, "no file named - here: -, then the file on standard input");
        check(&other, "-", false, "no file named - here: the file on standard input, then -");
        check("-", "-", false, "no file named - here: - twice");
    }
    ''',
    'closed_standard_input_matches_nothing_until_its_descriptor_is_reused': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("file");
    write_file(&path, b"file bytes");
    let _stdin = StdinGuard::set(None);
    check("-", &path, false, "descriptor 0 closed, a file");
    check("-", "/proc/self/fd/0", false, "descriptor 0 closed, /proc/self/fd/0");
    check(&path, &path, true, "descriptor 0 closed, a file twice");
    let reopened = File::open(&path).unwrap();
    ::std::assert_eq!(reopened.as_raw_fd(), 0, "descriptor of the handle opened while descriptor 0 was closed");
    check("-", &path, true, "the file now on descriptor 0");
    ::std::mem::drop(reopened);
    check("-", &path, false, "descriptor 0 closed again");
    ''',
    'non_utf8_paths_are_resolved_byte_for_byte': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let name = dir.path().join(OsStr::from_bytes(b"in-\xff"));
    let hard = dir.path().join(OsStr::from_bytes(b"\xfe\xff-hard"));
    write_file(&name, b"non-UTF-8 name");
    ::std::fs::hard_link(&name, &hard).unwrap();
    check(&name, &hard, true, "non-UTF-8 name and its hard link");
    check(&hard, &name, true, "hard link and the non-UTF-8 name");
    check(&name, dir.path().join(OsStr::from_bytes(b"in-\xfe")), false, "name differing in its last byte");
    check(dir.path().join("in-\u{fffd}"), &name, false, "name with U+FFFD in place of the byte");
    ''',
    'devices_and_proc_aliases_are_compared_by_identity': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("file");
    let other_path = dir.path().join("other");
    write_file(&path, b"file bytes");
    write_file(&other_path, b"other bytes");
    let handle = File::open(&path).unwrap();
    let other = File::open(&other_path).unwrap();
    let (reader, writer) = ::std::io::pipe().unwrap();
    let writer = File::from(OwnedFd::from(writer));
    check("/dev/null", "/dev/null", true, "/dev/null twice");
    check("/dev/null", "/dev/./null", true, "/dev/null and /dev/./null");
    check("/dev/null", "/dev/zero", false, "/dev/null and /dev/zero");
    check(proc_fd(handle.as_raw_fd()), &path, true, "/proc/self/fd alias and its path");
    check(&path, proc_fd(handle.as_raw_fd()), true, "path and its /proc/self/fd alias");
    check(proc_fd(other.as_raw_fd()), &path, false, "alias of another file");
    check(proc_fd(reader.as_raw_fd()), proc_fd(writer.as_raw_fd()), true, "the two ends of one pipe");
    check(proc_fd(reader.as_raw_fd()), &path, false, "a pipe and a file");
    ''',
    'calls_leave_standard_input_descriptors_and_the_directory_unchanged': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let path = dir.path().join("file");
    write_file(&path, b"file bytes");
    let (mut pipe_reader, mut pipe_writer) = ::std::io::pipe().unwrap();
    pipe_writer.write_all(b"pending standard input").unwrap();
    ::std::mem::drop(pipe_writer);
    let cwd = ::std::env::current_dir().unwrap();
    {
        let _stdin = StdinGuard::set(Some(pipe_reader.as_raw_fd()));
        let descriptors = open_fd_count();
        check("-", &path, false, "standard input on a pipe, a file");
        check("-", "/proc/self/fd/0", true, "standard input on a pipe, /proc/self/fd/0");
        check(&path, &path, true, "a file twice");
        check(dir.path().join("missing"), &path, false, "a missing path");
        ::std::assert_eq!(open_fd_count(), descriptors, "open descriptors after the calls");
    }
    ::std::assert_eq!(::std::env::current_dir().unwrap(), cwd, "current directory after the calls");
    let mut pending = Vec::new();
    pipe_reader.read_to_end(&mut pending).unwrap();
    ::std::assert_eq!(pending, b"pending standard input", "standard input bytes after the calls");
    ::std::assert_eq!(::std::fs::read(&path).unwrap(), b"file bytes", "file bytes after the calls");
    ''',
}
