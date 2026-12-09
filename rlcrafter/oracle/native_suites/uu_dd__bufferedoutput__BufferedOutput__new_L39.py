"""Supplemental cases for uu_dd::bufferedoutput::BufferedOutput::new."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/bufferedoutput.rs'
START = 1017
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use crate::{Density, Dest, Settings};
use ::std::fs::File;
use ::std::io::{ErrorKind, Read, Seek, SeekFrom};
use ::std::os::fd::{AsRawFd, OwnedFd, RawFd};
use ::std::path::{Path, PathBuf};

fn obs_settings(obs: usize) -> Settings {
    Settings { obs, ..Default::default() }
}

fn built<'a>(result: ::std::io::Result<BufferedOutput<'a>>, label: &str) -> BufferedOutput<'a> {
    match result {
        Ok(output) => output,
        Err(error) => ::std::panic!("{label}: returned Err({error:?})"),
    }
}

fn refused(result: ::std::io::Result<BufferedOutput<'_>>, label: &str) -> ::std::io::Error {
    match result {
        Ok(output) => ::std::panic!("{label}: returned Ok with {} buffered bytes and capacity {}",
            output.buf.len(), output.buf.capacity()),
        Err(error) => error,
    }
}

fn assert_out_of_memory(error: &::std::io::Error, label: &str) {
    ::std::assert_eq!(error.kind(), ErrorKind::OutOfMemory, "{label}: error kind");
    ::std::assert_eq!(error.to_string(), "out of memory", "{label}: error text");
    ::std::assert_eq!(error.raw_os_error(), None, "{label}: raw OS error");
    ::std::assert!(error.get_ref().is_none(), "{label}: inner error {:?}", error.get_ref());
}

/// The destination's variant and descriptor.
fn destination(dst: &Dest) -> (&'static str, Option<RawFd>) {
    match dst {
        Dest::Stdout(file) => ("Stdout", Some(file.as_raw_fd())),
        Dest::File(file, Density::Dense) => ("File Dense", Some(file.as_raw_fd())),
        Dest::File(file, Density::Sparse) => ("File Sparse", Some(file.as_raw_fd())),
        Dest::Fifo(file) => ("Fifo", Some(file.as_raw_fd())),
        Dest::Sink => ("Sink", None),
    }
}

fn assert_fresh(output: &BufferedOutput<'_>, settings: &Settings, dst: (&'static str, Option<RawFd>), label: &str) {
    ::std::assert!(::std::ptr::eq(output.inner.settings, settings), "{label}: settings reference");
    ::std::assert_eq!(destination(&output.inner.dst), dst, "{label}: destination");
    ::std::assert_eq!(output.buf.len(), 0, "{label}: buffered bytes");
    ::std::assert!(output.buf.capacity() >= settings.obs, "{label}: capacity {} for obs {}",
        output.buf.capacity(), settings.obs);
}

fn counts(stat: &WriteStat) -> (u64, u64, u128) {
    (stat.writes_complete, stat.writes_partial, stat.bytes_total)
}

/// A read-write file holding `bytes`.
fn file_with(dir: &Path, name: &str, bytes: &[u8]) -> (PathBuf, File) {
    let path = dir.join(name);
    ::std::fs::write(&path, bytes).unwrap();
    let file = ::std::fs::OpenOptions::new().read(true).write(true).open(&path).unwrap();
    (path, file)
}

/// A second descriptor sharing the file's offset.
fn probe(file: &File) -> File {
    file.try_clone().unwrap()
}

fn offset(probe: &mut File) -> u64 {
    probe.stream_position().unwrap()
}

fn contents(path: &Path) -> Vec<u8> {
    ::std::fs::read(path).unwrap()
}

fn descriptor_open(fd: RawFd) -> bool {
    unsafe { ::libc::fcntl(fd, ::libc::F_GETFD) != -1 }
}

/// A pipe of one 4096-byte page as (read end, write end), both non-blocking.
fn one_page_pipe() -> (File, File) {
    let (reader, writer) = ::std::io::pipe().unwrap();
    let reader = File::from(OwnedFd::from(reader));
    let writer = File::from(OwnedFd::from(writer));
    ::std::assert_eq!(unsafe { ::libc::fcntl(writer.as_raw_fd(), ::libc::F_SETPIPE_SZ, 4096) }, 4096, "F_SETPIPE_SZ");
    for end in [&reader, &writer] {
        let flags = unsafe { ::libc::fcntl(end.as_raw_fd(), ::libc::F_GETFL) };
        ::std::assert!(flags >= 0, "F_GETFL");
        ::std::assert_eq!(unsafe { ::libc::fcntl(end.as_raw_fd(), ::libc::F_SETFL, flags | ::libc::O_NONBLOCK) }, 0,
            "F_SETFL O_NONBLOCK");
    }
    (reader, writer)
}

/// The bytes the pipe holds now, and whether its write end is closed.
fn take(reader: &mut File) -> (Vec<u8>, bool) {
    let mut bytes = Vec::new();
    let mut chunk = [0u8; 1024];
    loop {
        match reader.read(&mut chunk) {
            Ok(0) => return (bytes, true),
            Ok(count) => bytes.extend_from_slice(&chunk[..count]),
            Err(error) if error.kind() == ErrorKind::WouldBlock => return (bytes, false),
            Err(error) => ::std::panic!("reading the pipe: {error}"),
        }
    }
}
'''
CASES = {
    'sink_outputs_hold_no_bytes_and_reserve_obs_bytes': r'''
    let sizes: Vec<usize> = (0..=64).chain([127, 128, 129, 511, 512, 513, 4095, 4096, 4097, 65536, 1 << 20, 1 << 24]).collect();
    for obs in sizes {
        let settings = obs_settings(obs);
        let result = BufferedOutput::new(Output { dst: Dest::Sink, settings: &settings });
        let label = ::std::format!("obs {obs}");
        let output = built(result, &label);
        assert_fresh(&output, &settings, ("Sink", None), &label);
    }
    ''',
    'only_obs_sets_the_reservation': r'''
    let small_obs = Settings { ibs: usize::MAX, obs: 16, ..Default::default() };
    let huge_obs = Settings { ibs: 16, obs: usize::MAX, ..Default::default() };
    let accepted = BufferedOutput::new(Output { dst: Dest::Sink, settings: &small_obs });
    let rejected = BufferedOutput::new(Output { dst: Dest::Sink, settings: &huge_obs });
    let output = built(accepted, "ibs usize::MAX, obs 16");
    assert_fresh(&output, &small_obs, ("Sink", None), "ibs usize::MAX, obs 16");
    assert_out_of_memory(&refused(rejected, "ibs 16, obs usize::MAX"), "ibs 16, obs usize::MAX");
    ''',
    'dense_file_destination_keeps_its_descriptor_offset_and_bytes': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, mut file) = file_with(dir.path(), "output", b"0123456789");
    file.seek(SeekFrom::Start(3)).unwrap();
    let mut probe = probe(&file);
    let fd = file.as_raw_fd();
    let settings = obs_settings(4);
    let result = BufferedOutput::new(Output { dst: Dest::File(file, Density::Dense), settings: &settings });
    let mut output = built(result, "dense file");
    assert_fresh(&output, &settings, ("File Dense", Some(fd)), "dense file");
    ::std::assert_eq!(offset(&mut probe), 3, "file offset after new");
    ::std::assert_eq!(contents(&path), b"0123456789", "file bytes after new");
    let stat = output.write_blocks(b"abcdef").unwrap();
    ::std::assert_eq!(counts(&stat), (1, 0, 4), "write_blocks of 6 bytes at obs 4: counts");
    ::std::assert_eq!(output.buf, b"ef", "write_blocks of 6 bytes at obs 4: held bytes");
    ::std::assert_eq!(contents(&path), b"012abcd789", "file bytes after write_blocks");
    ::std::assert_eq!(offset(&mut probe), 7, "file offset after write_blocks");
    ''',
    'sparse_file_destination_keeps_its_density': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, file) = file_with(dir.path(), "sparse", b"");
    let mut probe = probe(&file);
    let fd = file.as_raw_fd();
    let settings = obs_settings(4);
    let result = BufferedOutput::new(Output { dst: Dest::File(file, Density::Sparse), settings: &settings });
    let mut output = built(result, "sparse file");
    assert_fresh(&output, &settings, ("File Sparse", Some(fd)), "sparse file");
    let stat = output.write_blocks(&[0, 0, 0, 0, 0, 0, 0, 0, b'x']).unwrap();
    ::std::assert_eq!(counts(&stat), (2, 0, 8), "write_blocks of two zero blocks and x: counts");
    ::std::assert_eq!(output.buf, b"x", "write_blocks of two zero blocks and x: held bytes");
    ::std::assert_eq!(::std::fs::metadata(&path).unwrap().len(), 0, "file length after two zero blocks");
    ::std::assert_eq!(offset(&mut probe), 8, "file offset after two zero blocks");
    ''',
    'fifo_destination_keeps_its_descriptor_and_receives_whole_blocks': r'''
    let (mut reader, writer) = one_page_pipe();
    let fd = writer.as_raw_fd();
    let settings = obs_settings(3);
    let result = BufferedOutput::new(Output { dst: Dest::Fifo(writer), settings: &settings });
    let mut output = built(result, "fifo");
    assert_fresh(&output, &settings, ("Fifo", Some(fd)), "fifo");
    ::std::assert_eq!(take(&mut reader), (Vec::new(), false), "pipe bytes and end-of-file after new");
    let stat = output.write_blocks(b"abcdefgh").unwrap();
    ::std::assert_eq!(counts(&stat), (2, 0, 6), "write_blocks of 8 bytes at obs 3: counts");
    ::std::assert_eq!(output.buf, b"gh", "write_blocks of 8 bytes at obs 3: held bytes");
    ::std::assert_eq!(take(&mut reader), (b"abcdef".to_vec(), false), "pipe bytes and end-of-file after write_blocks");
    ''',
    'stdout_destination_keeps_its_descriptor_and_receives_every_byte': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, file) = file_with(dir.path(), "stdout", b"");
    let mut probe = probe(&file);
    let fd = file.as_raw_fd();
    let settings = obs_settings(5);
    let result = BufferedOutput::new(Output { dst: Dest::Stdout(file), settings: &settings });
    let mut output = built(result, "stdout");
    assert_fresh(&output, &settings, ("Stdout", Some(fd)), "stdout");
    ::std::assert_eq!(contents(&path), b"", "file bytes after new");
    let stat = output.write_blocks(b"abcdefghijkl").unwrap();
    ::std::assert_eq!(counts(&stat), (2, 0, 10), "write_blocks of 12 bytes at obs 5: counts");
    ::std::assert_eq!(output.buf, b"kl", "write_blocks of 12 bytes at obs 5: held bytes");
    ::std::assert_eq!(contents(&path), b"abcdefghij", "file bytes after write_blocks");
    let stat = output.flush().unwrap();
    ::std::assert_eq!(counts(&stat), (0, 1, 2), "flush of 2 held bytes: counts");
    ::std::assert_eq!(output.buf, b"", "held bytes after flush");
    ::std::assert_eq!(contents(&path), b"abcdefghijkl", "file bytes after flush");
    ::std::assert_eq!(offset(&mut probe), 12, "file offset after flush");
    ''',
    'oversized_obs_reports_out_of_memory': r'''
    let sizes = [usize::MAX, usize::MAX - 1, isize::MAX as usize + 1, isize::MAX as usize, isize::MAX as usize - 1, 1 << 62];
    for obs in sizes {
        let settings = obs_settings(obs);
        let result = BufferedOutput::new(Output { dst: Dest::Sink, settings: &settings });
        let label = ::std::format!("obs {obs}");
        let error = refused(result, &label);
        assert_out_of_memory(&error, &label);
    }
    ''',
    'oversized_obs_closes_the_file_destination': r'''
    let dir = ::tempfile::tempdir().unwrap();
    let (path, mut file) = file_with(dir.path(), "output", b"kept bytes");
    file.seek(SeekFrom::Start(4)).unwrap();
    let mut probe = probe(&file);
    let fd = file.as_raw_fd();
    let settings = obs_settings(usize::MAX);
    let result = BufferedOutput::new(Output { dst: Dest::File(file, Density::Dense), settings: &settings });
    let open_after = descriptor_open(fd);
    let error = refused(result, "obs usize::MAX, dense file");
    assert_out_of_memory(&error, "obs usize::MAX, dense file");
    ::std::assert!(!open_after, "descriptor {fd} open after the error");
    ::std::assert_eq!(contents(&path), b"kept bytes", "file bytes after the error");
    ::std::assert_eq!(offset(&mut probe), 4, "file offset after the error");
    ''',
    'oversized_obs_closes_the_pipe_write_end': r'''
    let (mut reader, writer) = one_page_pipe();
    let settings = obs_settings(isize::MAX as usize + 1);
    let result = BufferedOutput::new(Output { dst: Dest::Fifo(writer), settings: &settings });
    let error = refused(result, "obs isize::MAX + 1, fifo");
    assert_out_of_memory(&error, "obs isize::MAX + 1, fifo");
    ::std::assert_eq!(take(&mut reader), (Vec::new(), true), "pipe bytes and end-of-file after the error");
    ''',
}
