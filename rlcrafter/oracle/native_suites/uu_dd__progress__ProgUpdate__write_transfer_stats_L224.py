"""Supplemental cases for uu_dd::progress::ProgUpdate::write_transfer_stats."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 6782
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::time::Duration;

const OUT_OF_BOUNDS: &str = "index out of bounds: the len is 9 but the index is 9";

fn read_stat(complete: u64, partial: u64, truncated: u32, bytes: u64) -> ReadStat {
    ReadStat { reads_complete: complete, reads_partial: partial, records_truncated: truncated, bytes_total: bytes }
}

fn write_stat(complete: u64, partial: u64, bytes: u128) -> WriteStat {
    WriteStat { writes_complete: complete, writes_partial: partial, bytes_total: bytes }
}

/// A periodic update.
fn stats(read: ReadStat, write: WriteStat, duration: Duration) -> ProgUpdate {
    ProgUpdate { read_stat: read, write_stat: write, duration, update_type: ProgUpdateType::Periodic }
}

/// The result, as error text, and the text `write_transfer_stats` leaves in an empty vector.
fn transferred(update: &ProgUpdate, new_line: bool) -> (Result<(), String>, String) {
    let mut out: Vec<u8> = Vec::new();
    let result = update.write_transfer_stats(&mut out, new_line).map_err(|error| error.to_string());
    (result, String::from_utf8_lossy(&out).into_owned())
}

fn written(text: &str) -> (Result<(), String>, String) {
    (Ok(()), text.to_string())
}

/// The panic message of `write_transfer_stats`, if it panics, and the text it wrote first.
fn panicked(update: &ProgUpdate, new_line: bool) -> (Option<String>, String) {
    let mut out: Vec<u8> = Vec::new();
    let outcome = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| update.write_transfer_stats(&mut out, new_line)));
    let message = outcome.err().map(|payload| match payload.downcast::<String>() {
        Ok(text) => *text,
        Err(payload) => payload.downcast_ref::<&str>().map_or_else(String::new, |text| (*text).to_string()),
    });
    (message, String::from_utf8_lossy(&out).into_owned())
}

/// LANG while the dd catalogs load, restored afterwards.
struct LangGuard(Option<::std::ffi::OsString>);

impl LangGuard {
    fn set(value: &str) -> Self {
        let previous = ::std::env::var_os("LANG");
        unsafe { ::std::env::set_var("LANG", value) };
        Self(previous)
    }
}

impl Drop for LangGuard {
    fn drop(&mut self) {
        match self.0.take() {
            Some(value) => unsafe { ::std::env::set_var("LANG", value) },
            None => unsafe { ::std::env::remove_var("LANG") },
        }
    }
}

/// Loads the English dd catalogs for this thread.
fn english() -> bool {
    let _lang = LangGuard::set("C");
    ::uucore::locale::setup_localization("dd").is_ok()
}

/// The error a full `Sink` returns.
#[derive(Debug)]
struct SinkFull;

impl ::std::fmt::Display for SinkFull {
    fn fmt(&self, formatter: &mut ::std::fmt::Formatter<'_>) -> ::std::fmt::Result {
        formatter.write_str("sink full")
    }
}

impl ::std::error::Error for SinkFull {}

fn sink_full() -> ::std::io::Error {
    ::std::io::Error::new(::std::io::ErrorKind::StorageFull, SinkFull)
}

fn broken_pipe() -> ::std::io::Error {
    ::std::io::Error::from_raw_os_error(::libc::EPIPE)
}

fn no_space() -> ::std::io::Error {
    ::std::io::Error::from_raw_os_error(::libc::ENOSPC)
}

/// Keeps the bytes it accepts: at most `chunk` per call and `capacity` in all. A call
/// with bytes to write and no room left fails with `fail()`.
struct Sink {
    bytes: Vec<u8>,
    capacity: usize,
    chunk: usize,
    fail: fn() -> ::std::io::Error,
    failed_calls: usize,
    flushes: usize,
}

impl Sink {
    fn limited(capacity: usize, chunk: usize, fail: fn() -> ::std::io::Error) -> Self {
        Self { bytes: Vec::new(), capacity, chunk, fail, failed_calls: 0, flushes: 0 }
    }

    fn text(&self) -> String {
        String::from_utf8_lossy(&self.bytes).into_owned()
    }
}

impl ::std::io::Write for Sink {
    fn write(&mut self, buf: &[u8]) -> ::std::io::Result<usize> {
        let room = self.capacity - self.bytes.len();
        if room == 0 && !buf.is_empty() {
            self.failed_calls += 1;
            return Err((self.fail)());
        }
        let count = buf.len().min(room).min(self.chunk);
        self.bytes.extend_from_slice(&buf[..count]);
        Ok(count)
    }

    fn flush(&mut self) -> ::std::io::Result<()> {
        self.flushes += 1;
        Ok(())
    }
}

/// An error from `?` on a write: an I/O error showing `text`, exit code 1, no usage line.
fn expect_io_error(result: ::uucore::error::UResult<()>, text: &str, label: &str) {
    let error = match result {
        Ok(()) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    };
    ::std::assert_eq!(error.to_string(), text, "{label}: error text");
    ::std::assert_eq!((error.code(), error.usage()), (1, false), "{label}: exit code and usage flag");
    let error: &(dyn ::std::error::Error + 'static) = &*error;
    ::std::assert!(error.is::<::uucore::error::UIoError>(), "{label}: error type");
}
'''
CASES = {
    'leading_newline_is_written_only_when_requested': r'''
    let localized = english();
    let update = stats(read_stat(3, 1, 0, 0), write_stat(2, 2, 4096), Duration::from_secs(2));
    let plain = transferred(&update, false);
    let after_newline = transferred(&update, true);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    let body = "3+1 records in\n2+2 records out\n4096 bytes (4.1 kB, 4.0 KiB) copied, 2 s, 2.0 kB/s\n";
    ::std::assert_eq!(plain, written(body), "new_line false");
    ::std::assert_eq!(after_newline, written(&::std::format!("\n{body}")), "new_line true");
    ''',
    'truncated_records_line_comes_between_the_records_and_the_progress_line': r'''
    let localized = english();
    let one = transferred(&stats(read_stat(10, 1, 1, 0), write_stat(10, 1, 10_241), Duration::from_secs(1)), false);
    let seven = transferred(&stats(read_stat(0, 5, 7, 0), write_stat(1, 4, 512), Duration::from_millis(128)), true);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(one, written("10+1 records in\n10+1 records out\n1 truncated record\n\
        10241 bytes (10 kB, 10 KiB) copied, 1 s, 10 kB/s\n"), "1 truncated record, new_line false");
    ::std::assert_eq!(seven, written("\n0+5 records in\n1+4 records out\n7 truncated records\n\
        512 bytes copied, 0.128 s, 4.0 kB/s\n"), "7 truncated records, new_line true");
    ''',
    'progress_line_form_follows_the_byte_total': r'''
    let localized = english();
    let first = transferred(&stats(read_stat(1, 1, 0, 0), write_stat(1, 0, 1), Duration::from_millis(3)), false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    let records = "1+1 records in\n1+0 records out\n";
    ::std::assert_eq!(first, written(&::std::format!("{records}1 byte copied, 0.003 s, 333 B/s\n")), "1 byte in 3 ms");
    for (bytes, millis, line) in [
        (2u128, 1999u64, "2 bytes copied, 1.999 s, 1.0 B/s\n"),
        (999, 2, "999 bytes copied, 0.002 s, 500 kB/s\n"),
        (1000, 30_000, "1000 bytes (1.0 kB) copied, 30 s, 33 B/s\n"),
        (1023, 1023, "1023 bytes (1.0 kB) copied, 1.023 s, 1.0 kB/s\n"),
        (1024, 1, "1024 bytes (1.0 kB, 1.0 KiB) copied, 0.001 s, 1.0 MB/s\n"),
    ] {
        let update = stats(read_stat(1, 1, 0, 0), write_stat(1, 0, bytes), Duration::from_millis(millis));
        ::std::assert_eq!(transferred(&update, false), written(&::std::format!("{records}{line}")),
            "{bytes} bytes in {millis} ms");
    }
    ''',
    'large_counters_and_totals_keep_every_digit': r'''
    let localized = english();
    let update = stats(read_stat(u64::MAX, (1 << 53) + 1, u32::MAX, 0),
        write_stat(1 << 53, (1 << 53) - 1, u64::MAX as u128 + 1), Duration::new(3, 500_000_000));
    let output = transferred(&update, true);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(output, written("\n18446744073709551615+9007199254740993 records in\n\
        9007199254740992+9007199254740991 records out\n4294967295 truncated records\n\
        18446744073709551616 bytes (18 EB, 16 EiB) copied, 3.5 s, 5.3 EB/s\n"), "maximum counters");
    ''',
    'write_errors_stop_at_every_byte': r'''
    let localized = english();
    let update = stats(read_stat(12, 3, 2, 0), write_stat(4, 56, 2048), Duration::from_secs(1));
    let expected = "\n12+3 records in\n4+56 records out\n2 truncated records\n\
        2048 bytes (2.0 kB, 2.0 KiB) copied, 1 s, 2.0 kB/s\n";
    let mut sink = Sink::limited(0, usize::MAX, sink_full);
    let result = update.write_transfer_stats(&mut sink, true);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    expect_io_error(result, "sink full", "capacity 0");
    ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (String::new(), 1, 0), "capacity 0: sink");
    for capacity in 1..expected.len() {
        let label = ::std::format!("capacity {capacity}");
        let mut sink = Sink::limited(capacity, usize::MAX, sink_full);
        let result = update.write_transfer_stats(&mut sink, true);
        expect_io_error(result, "sink full", &label);
        ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (expected[..capacity].to_string(), 1, 0),
            "{label}: sink");
    }
    let mut sink = Sink::limited(expected.len(), usize::MAX, sink_full);
    let result = update.write_transfer_stats(&mut sink, true).map_err(|error| error.to_string());
    ::std::assert_eq!(result, Ok(()), "exact capacity: result");
    ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (expected.to_string(), 0, 0), "exact capacity: sink");
    ''',
    'os_write_errors_show_their_short_text': r'''
    let localized = english();
    let update = stats(read_stat(12, 3, 2, 0), write_stat(4, 56, 2048), Duration::from_secs(1));
    let mut sink = Sink::limited(0, usize::MAX, broken_pipe);
    let result = update.write_transfer_stats(&mut sink, true);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    expect_io_error(result, "Broken pipe", "EPIPE at the leading newline");
    ::std::assert_eq!((sink.text(), sink.failed_calls), (String::new(), 1), "EPIPE at the leading newline: sink");
    let mut sink = Sink::limited(5, usize::MAX, no_space);
    let result = update.write_transfer_stats(&mut sink, true);
    expect_io_error(result, "No space left on device", "ENOSPC inside the records-in line");
    ::std::assert_eq!((sink.text(), sink.failed_calls), ("\n12+3".to_string(), 1), "ENOSPC inside the records-in line: sink");
    let records = "\n12+3 records in\n4+56 records out\n2 truncated records\n";
    let mut sink = Sink::limited(records.len(), usize::MAX, no_space);
    let result = update.write_transfer_stats(&mut sink, true);
    expect_io_error(result, "No space left on device", "ENOSPC at the progress line");
    ::std::assert_eq!((sink.text(), sink.failed_calls), (records.to_string(), 1), "ENOSPC at the progress line: sink");
    let mut sink = Sink::limited(records.len() + 4, usize::MAX, broken_pipe);
    let result = update.write_transfer_stats(&mut sink, true);
    expect_io_error(result, "Broken pipe", "EPIPE inside the progress line");
    ::std::assert_eq!((sink.text(), sink.failed_calls), (::std::format!("{records}2048"), 1),
        "EPIPE inside the progress line: sink");
    ''',
    'short_writes_are_completed_without_flushing': r'''
    let localized = english();
    let update = stats(read_stat(65536, 0, 0, 0), write_stat(65536, 0, 33_554_432), Duration::from_millis(1600));
    let body = "65536+0 records in\n65536+0 records out\n33554432 bytes (34 MB, 32 MiB) copied, 1.6 s, 21 MB/s\n";
    let mut sink = Sink::limited(usize::MAX, 1, sink_full);
    let result = update.write_transfer_stats(&mut sink, false).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "1 byte per write: result");
    ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (body.to_string(), 0, 0), "1 byte per write: sink");
    for (chunk, new_line) in [(2usize, true), (3, false), (8, true), (100, false)] {
        let mut sink = Sink::limited(usize::MAX, chunk, sink_full);
        let result = update.write_transfer_stats(&mut sink, new_line).map_err(|error| error.to_string());
        let text = if new_line { ::std::format!("\n{body}") } else { body.to_string() };
        ::std::assert_eq!(result, Ok(()), "{chunk} bytes per write, new_line {new_line}: result");
        ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (text, 0, 0),
            "{chunk} bytes per write, new_line {new_line}: sink");
    }
    ''',
    'byte_totals_beyond_999_yottabytes_panic_after_the_records_lines': r'''
    let localized = english();
    let update = stats(read_stat(1, 0, 0, 0), write_stat(0, 1, 999 * 10u128.pow(24) + 1), Duration::from_secs(1));
    let first = panicked(&update, true);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(first, (Some(OUT_OF_BOUNDS.to_string()), "\n1+0 records in\n0+1 records out\n".to_string()),
        "999 YB + 1 byte, new_line true");
    let update = stats(read_stat(2, 3, 4, 0), write_stat(5, 6, u128::MAX), Duration::from_secs(1));
    ::std::assert_eq!(panicked(&update, false),
        (Some(OUT_OF_BOUNDS.to_string()), "2+3 records in\n5+6 records out\n4 truncated records\n".to_string()),
        "u128::MAX bytes, new_line false");
    let update = stats(read_stat(7, 0, 0, 0), write_stat(7, 0, 10u128.pow(24)), Duration::from_millis(1));
    ::std::assert_eq!(panicked(&update, false), (Some(OUT_OF_BOUNDS.to_string()), "7+0 records in\n7+0 records out\n".to_string()),
        "1 YB in 1 ms, new_line false");
    ''',
    'without_a_localizer_the_message_ids_are_written': r'''
    let first = transferred(&stats(read_stat(1, 2, 3, 4), write_stat(5, 6, 7), Duration::from_secs(1)), true);
    ::std::assert_eq!(first, written("\ndd-progress-records-in\ndd-progress-records-out\ndd-progress-truncated-record\n\
        dd-progress-bytes-copied\n"), "7 bytes, 3 truncated, new_line true");
    for (bytes, line) in [
        (1u128, "dd-progress-byte-copied\n"),
        (1000, "dd-progress-bytes-copied-si\n"),
        (1024, "dd-progress-bytes-copied-si-iec\n"),
    ] {
        let update = stats(read_stat(1, 0, 0, 0), write_stat(1, 0, bytes), Duration::from_secs(1));
        ::std::assert_eq!(transferred(&update, false),
            written(&::std::format!("dd-progress-records-in\ndd-progress-records-out\n{line}")), "{bytes} bytes");
    }
    ''',
    'update_type_and_read_byte_total_leave_the_output_unchanged': r'''
    let localized = english();
    let expected = written("5+6 records in\n7+8 records out\n9000 bytes (9.0 kB, 8.8 KiB) copied, 3 s, 3.0 kB/s\n");
    let first = transferred(&stats(read_stat(5, 6, 0, 0), write_stat(7, 8, 9000), Duration::from_secs(3)), false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(first, expected, "periodic, 0 bytes read");
    for (read_bytes, update_type, label) in [
        (u64::MAX, ProgUpdateType::Final, "final, u64::MAX bytes read"),
        (9000, ProgUpdateType::Signal, "signal, 9000 bytes read"),
        (1, ProgUpdateType::Periodic, "periodic, 1 byte read"),
    ] {
        let update = ProgUpdate { read_stat: read_stat(5, 6, 0, read_bytes), write_stat: write_stat(7, 8, 9000),
                                  duration: Duration::from_secs(3), update_type };
        ::std::assert_eq!(transferred(&update, false), expected, "{label}");
    }
    ''',
    'output_is_appended_after_existing_bytes': r'''
    let localized = english();
    let update = stats(read_stat(0, 1, 0, 0), write_stat(0, 1, 100), Duration::from_millis(10));
    let mut out: Vec<u8> = b"\r100 bytes copied".to_vec();
    let first = update.write_transfer_stats(&mut out, true).map_err(|error| error.to_string());
    let second = update.write_transfer_stats(&mut out, false).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!((first, second), (Ok(()), Ok(())), "results");
    let body = "0+1 records in\n0+1 records out\n100 bytes copied, 0.01 s, 10 kB/s\n";
    ::std::assert_eq!(String::from_utf8_lossy(&out), ::std::format!("\r100 bytes copied\n{body}{body}"), "vector contents");
    ''',
}
