"""Supplemental cases for uu_dd::progress::ProgUpdate::write_prog_line."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/progress.rs'
START = 3406
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::time::Duration;

const OUT_OF_BOUNDS: &str = "index out of bounds: the len is 9 but the index is 9";

/// A periodic update with no reads and `bytes` written in `duration`.
fn progress(bytes: u128, duration: Duration) -> ProgUpdate {
    ProgUpdate {
        read_stat: ReadStat::default(),
        write_stat: WriteStat { writes_complete: 0, writes_partial: 0, bytes_total: bytes },
        duration,
        update_type: ProgUpdateType::Periodic,
    }
}

/// The result, as error text, and the text `write_prog_line` leaves in an empty vector.
fn rendered(update: &ProgUpdate, rewrite: bool) -> (Result<(), String>, String) {
    let mut out: Vec<u8> = Vec::new();
    let result = update.write_prog_line(&mut out, rewrite).map_err(|error| error.to_string());
    (result, String::from_utf8_lossy(&out).into_owned())
}

fn written(text: &str) -> (Result<(), String>, String) {
    (Ok(()), text.to_string())
}

/// The panic message of `write_prog_line`, if it panics, and the text it wrote first.
fn panicked(update: &ProgUpdate, rewrite: bool) -> (Option<String>, String) {
    let mut out: Vec<u8> = Vec::new();
    let outcome = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| update.write_prog_line(&mut out, rewrite)));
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
    'message_form_follows_the_byte_total': r'''
    let localized = english();
    let first = rendered(&progress(2, Duration::from_secs(2)), false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(first, written("2 bytes copied, 2 s, 1.0 B/s\n"), "2 bytes in 2000 ms");
    for (bytes, millis, expected) in [
        (3u128, 1500u64, "3 bytes copied, 1.5 s, 2.0 B/s\n"),
        (998, 4000, "998 bytes copied, 4 s, 249 B/s\n"),
        (1001, 250, "1001 bytes (1.0 kB) copied, 0.25 s, 4.0 kB/s\n"),
        (1022, 3000, "1022 bytes (1.0 kB) copied, 3 s, 340 B/s\n"),
        (1025, 2000, "1025 bytes (1.0 kB, 1.0 KiB) copied, 2 s, 512 B/s\n"),
        (1050, 500, "1050 bytes (1.1 kB, 1.0 KiB) copied, 0.5 s, 2.1 kB/s\n"),
        (1500, 750, "1500 bytes (1.5 kB, 1.5 KiB) copied, 0.75 s, 2.0 kB/s\n"),
        (9999, 1250, "9999 bytes (10.0 kB, 9.8 KiB) copied, 1.25 s, 8.0 kB/s\n"),
        (10000, 8000, "10000 bytes (10 kB, 9.8 KiB) copied, 8 s, 1.2 kB/s\n"),
        (10239, 100, "10239 bytes (10 kB, 10.0 KiB) copied, 0.1 s, 102 kB/s\n"),
        (10240, 64, "10240 bytes (10 kB, 10 KiB) copied, 0.064 s, 160 kB/s\n"),
        (99999, 9999, "99999 bytes (100 kB, 98 KiB) copied, 9.999 s, 10 kB/s\n"),
        (999000, 1000, "999000 bytes (999 kB, 976 KiB) copied, 1 s, 999 kB/s\n"),
        (999001, 333, "999001 bytes (1.0 MB, 976 KiB) copied, 0.333 s, 3.0 MB/s\n"),
        (1048575, 4096, "1048575 bytes (1.0 MB, 1.0 MiB) copied, 4.096 s, 256 kB/s\n"),
        (1048576, 1048, "1048576 bytes (1.0 MB, 1.0 MiB) copied, 1.048 s, 1.0 MB/s\n"),
        (5_000_000_000, 60_000, "5000000000 bytes (5.0 GB, 4.7 GiB) copied, 60 s, 83 MB/s\n"),
        (123_456_789_012, 86_400_000, "123456789012 bytes (123 GB, 115 GiB) copied, 86400 s, 1.4 MB/s\n"),
    ] {
        ::std::assert_eq!(rendered(&progress(bytes, Duration::from_millis(millis)), false), written(expected),
            "{bytes} bytes in {millis} ms");
    }
    ''',
    'rewrite_starts_with_a_carriage_return_and_ends_without_a_newline': r'''
    let localized = english();
    let first = rendered(&progress(1, Duration::from_millis(250)), true);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(first, written("\r1 byte copied, 0.25 s, 4.0 B/s"), "1 byte in 250 ms");
    for (bytes, millis, expected) in [
        (2u128, 500u64, "\r2 bytes copied, 0.5 s, 4.0 B/s"),
        (999, 999, "\r999 bytes copied, 0.999 s, 1.0 kB/s"),
        (1000, 1000, "\r1000 bytes (1.0 kB) copied, 1 s, 1.0 kB/s"),
        (1023, 1, "\r1023 bytes (1.0 kB) copied, 0.001 s, 1.0 MB/s"),
        (1024, 3, "\r1024 bytes (1.0 kB, 1.0 KiB) copied, 0.003 s, 341 kB/s"),
        (7_340_032, 2048, "\r7340032 bytes (7.3 MB, 7.0 MiB) copied, 2.048 s, 3.6 MB/s"),
    ] {
        ::std::assert_eq!(rendered(&progress(bytes, Duration::from_millis(millis)), true), written(expected),
            "{bytes} bytes in {millis} ms");
    }
    ''',
    'rate_divides_by_whole_milliseconds_with_a_one_millisecond_floor': r'''
    let localized = english();
    let first = rendered(&progress(1000, Duration::ZERO), false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(first, written("1000 bytes (1.0 kB) copied, 0 s, 1.0 MB/s\n"), "1000 bytes in 0 ns");
    for (bytes, nanos, expected) in [
        (1000u128, 1u64, "1000 bytes (1.0 kB) copied, 0.000000001 s, 1.0 MB/s\n"),
        (1000, 999_999, "1000 bytes (1.0 kB) copied, 0.000999999 s, 1.0 MB/s\n"),
        (1000, 1_000_000, "1000 bytes (1.0 kB) copied, 0.001 s, 1.0 MB/s\n"),
        (1000, 1_999_999, "1000 bytes (1.0 kB) copied, 0.002 s, 1.0 MB/s\n"),
        (1000, 2_000_000, "1000 bytes (1.0 kB) copied, 0.002 s, 500 kB/s\n"),
        (1000, 3_000_000, "1000 bytes (1.0 kB) copied, 0.003 s, 333 kB/s\n"),
        (1000, 999_000_000, "1000 bytes (1.0 kB) copied, 0.999 s, 1.0 kB/s\n"),
        (1000, 1_001_000_000, "1000 bytes (1.0 kB) copied, 1.001 s, 999 B/s\n"),
        (1000, 1_500_000_000, "1000 bytes (1.0 kB) copied, 1.5 s, 666 B/s\n"),
        (1000, 7_000_000_000, "1000 bytes (1.0 kB) copied, 7 s, 142 B/s\n"),
        (1000, 60_000_000_000, "1000 bytes (1.0 kB) copied, 60 s, 16 B/s\n"),
        (7, 3_000_000, "7 bytes copied, 0.003 s, 2.3 kB/s\n"),
        (999_999, 7_000_000, "999999 bytes (1.0 MB, 977 KiB) copied, 0.007 s, 143 MB/s\n"),
    ] {
        ::std::assert_eq!(rendered(&progress(bytes, Duration::from_nanos(nanos)), false), written(expected),
            "{bytes} bytes in {nanos} ns");
    }
    ''',
    'durations_print_with_six_significant_digits': r'''
    let localized = english();
    let first = rendered(&progress(0, Duration::from_millis(100)), false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(first, written("0 bytes copied, 0.1 s, 0.0 B/s\n"), "100 ms");
    for (duration, shown) in [
        (Duration::from_millis(300), "0.3"),
        (Duration::from_micros(100), "0.0001"),
        (Duration::from_micros(10), "0.00001"),
        (Duration::from_nanos(1), "0.000000001"),
        (Duration::from_nanos(12_345), "0.000012345"),
        (Duration::from_nanos(123_456_789), "0.123457"),
        (Duration::from_nanos(999_999_999), "1"),
        (Duration::new(1, 999_999_999), "2"),
        (Duration::from_secs(3), "3"),
        (Duration::from_micros(9_999_995), "10"),
        (Duration::new(12_345, 678_901_234), "12345.7"),
        (Duration::from_secs(86_400), "86400"),
        (Duration::new(123_456, 789_000_000), "123457"),
        (Duration::from_secs(999_999), "999999"),
        (Duration::from_secs(1_000_000), "1000000"),
        (Duration::from_secs(1_234_567), "1234570"),
        (Duration::MAX, "18446700000000000000"),
    ] {
        ::std::assert_eq!(rendered(&progress(0, duration), false),
            written(&::std::format!("0 bytes copied, {shown} s, 0.0 B/s\n")), "{duration:?}");
    }
    ''',
    'byte_totals_beyond_2_pow_53_keep_every_digit': r'''
    let localized = english();
    let first = rendered(&progress((1 << 53) - 1, Duration::from_secs(1)), false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(first, written("9007199254740991 bytes (9.0 PB, 8.0 PiB) copied, 1 s, 9.0 PB/s\n"),
        "2^53 - 1 bytes in 1000 ms");
    for (bytes, millis, expected) in [
        (1u128 << 53, 1000u64, "9007199254740992 bytes (9.0 PB, 8.0 PiB) copied, 1 s, 9.0 PB/s\n"),
        ((1 << 53) + 1, 4000, "9007199254740993 bytes (9.0 PB, 8.0 PiB) copied, 4 s, 2.3 PB/s\n"),
        (u64::MAX as u128, 1000, "18446744073709551615 bytes (18 EB, 16 EiB) copied, 1 s, 18 EB/s\n"),
        (u64::MAX as u128 + 1, 1000, "18446744073709551616 bytes (18 EB, 16 EiB) copied, 1 s, 18 EB/s\n"),
        (10u128.pow(24), 1000, "1000000000000000000000000 bytes (1.0 YB, 847 ZiB) copied, 1 s, 1.0 YB/s\n"),
        (999 * 10u128.pow(24), 1000, "999000000000000000000000000 bytes (999 YB, 826 YiB) copied, 1 s, 999 YB/s\n"),
        (999 * 10u128.pow(24), 3700, "999000000000000000000000000 bytes (999 YB, 826 YiB) copied, 3.7 s, 270 YB/s\n"),
        (999 * 10u128.pow(24), 1_000_000, "999000000000000000000000000 bytes (999 YB, 826 YiB) copied, 1000 s, 999 ZB/s\n"),
    ] {
        ::std::assert_eq!(rendered(&progress(bytes, Duration::from_millis(millis)), false), written(expected),
            "{bytes} bytes in {millis} ms");
    }
    ''',
    'totals_or_rates_beyond_999_yottabytes_panic_before_writing': r'''
    let first = panicked(&progress(999 * 10u128.pow(24) + 1, Duration::from_secs(1)), false);
    ::std::assert_eq!(first, (Some(OUT_OF_BOUNDS.to_string()), String::new()), "999 YB + 1 byte in 1 s");
    for (bytes, nanos, rewrite, label) in [
        (u128::MAX, 1_000_000_000u64, false, "u128::MAX bytes in 1 s"),
        (10u128.pow(24), 1_000_000, true, "1 YB in 1 ms"),
        (10u128.pow(24), 0, false, "1 YB in 0 ns"),
        (999 * 10u128.pow(24), 999_000_000, true, "999 YB in 999 ms"),
    ] {
        ::std::assert_eq!(panicked(&progress(bytes, Duration::from_nanos(nanos)), rewrite),
            (Some(OUT_OF_BOUNDS.to_string()), String::new()), "{label}");
    }
    ''',
    'write_errors_become_io_errors_at_every_byte': r'''
    let localized = english();
    let update = progress(1024, Duration::from_secs(2));
    let mut sink = Sink::limited(0, usize::MAX, sink_full);
    let result = update.write_prog_line(&mut sink, false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    expect_io_error(result, "sink full", "capacity 0");
    ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (String::new(), 1, 0), "capacity 0: sink");
    let line ="1024 bytes (1.0 kB, 1.0 KiB) copied, 2 s, 512 B/s";
    for (rewrite, expected) in [(false, ::std::format!("{line}\n")), (true, ::std::format!("\r{line}"))] {
        for capacity in 0..expected.len() {
            let label = ::std::format!("rewrite {rewrite}, capacity {capacity}");
            let mut sink = Sink::limited(capacity, usize::MAX, sink_full);
            let result = update.write_prog_line(&mut sink, rewrite);
            expect_io_error(result, "sink full", &label);
            ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (expected[..capacity].to_string(), 1, 0),
                "{label}: sink");
        }
        let mut sink = Sink::limited(expected.len(), usize::MAX, sink_full);
        let result = update.write_prog_line(&mut sink, rewrite).map_err(|error| error.to_string());
        ::std::assert_eq!(result, Ok(()), "rewrite {rewrite}, exact capacity: result");
        ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (expected, 0, 0),
            "rewrite {rewrite}, exact capacity: sink");
    }
    ''',
    'os_write_errors_show_their_short_text': r'''
    let localized = english();
    let update = progress(1024, Duration::from_secs(2));
    let mut sink = Sink::limited(0, usize::MAX, broken_pipe);
    let result = update.write_prog_line(&mut sink, false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    expect_io_error(result, "Broken pipe", "EPIPE at the first byte");
    ::std::assert_eq!((sink.text(), sink.failed_calls), (String::new(), 1), "EPIPE at the first byte: sink");
    let mut sink = Sink::limited(1, usize::MAX, broken_pipe);
    let result = update.write_prog_line(&mut sink, true);
    expect_io_error(result, "Broken pipe", "EPIPE after the carriage return");
    ::std::assert_eq!((sink.text(), sink.failed_calls), ("\r".to_string(), 1), "EPIPE after the carriage return: sink");
    let mut sink = Sink::limited(10, usize::MAX, no_space);
    let result = update.write_prog_line(&mut sink, false);
    expect_io_error(result, "No space left on device", "ENOSPC after 10 bytes");
    ::std::assert_eq!((sink.text(), sink.failed_calls), ("1024 bytes".to_string(), 1), "ENOSPC after 10 bytes: sink");
    let full = "1024 bytes (1.0 kB, 1.0 KiB) copied, 2 s, 512 B/s";
    let mut sink = Sink::limited(full.len(), usize::MAX, no_space);
    let result = update.write_prog_line(&mut sink, false);
    expect_io_error(result, "No space left on device", "ENOSPC at the newline");
    ::std::assert_eq!((sink.text(), sink.failed_calls), (full.to_string(), 1), "ENOSPC at the newline: sink");
    ''',
    'short_writes_are_completed_without_flushing': r'''
    let localized = english();
    let update = progress(123_456, Duration::from_millis(789));
    let expected = "123456 bytes (123 kB, 121 KiB) copied, 0.789 s, 156 kB/s\n";
    let mut sink = Sink::limited(usize::MAX, 1, sink_full);
    let result = update.write_prog_line(&mut sink, false).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(result, Ok(()), "1 byte per write: result");
    ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (expected.to_string(), 0, 0), "1 byte per write: sink");
    for (chunk, rewrite) in [(2usize, true), (3, false), (7, true), (64, false)] {
        let mut sink = Sink::limited(usize::MAX, chunk, sink_full);
        let result = update.write_prog_line(&mut sink, rewrite).map_err(|error| error.to_string());
        let text = if rewrite { ::std::format!("\r{}", expected.trim_end_matches('\n')) } else { expected.to_string() };
        ::std::assert_eq!(result, Ok(()), "{chunk} bytes per write, rewrite {rewrite}: result");
        ::std::assert_eq!((sink.text(), sink.failed_calls, sink.flushes), (text, 0, 0),
            "{chunk} bytes per write, rewrite {rewrite}: sink");
    }
    ''',
    'read_statistics_write_counts_and_update_type_leave_the_line_unchanged': r'''
    let localized = english();
    let expected = written("5000 bytes (5.0 kB, 4.9 KiB) copied, 3 s, 1.7 kB/s\n");
    let first = rendered(&progress(5000, Duration::from_secs(3)), false);
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!(first, expected, "no reads, periodic");
    for (read, writes, update_type, label) in [
        (ReadStat { reads_complete: u64::MAX, reads_partial: u64::MAX, records_truncated: u32::MAX, bytes_total: u64::MAX },
         (0u64, 0u64), ProgUpdateType::Final, "maximum read statistics, final"),
        (ReadStat { reads_complete: 5, reads_partial: 1, records_truncated: 1, bytes_total: 5000 },
         (4, 2), ProgUpdateType::Signal, "matching reads, signal"),
        (ReadStat::default(), (u64::MAX, u64::MAX), ProgUpdateType::Periodic, "maximum write counts, periodic"),
    ] {
        let update = ProgUpdate {
            read_stat: read,
            write_stat: WriteStat { writes_complete: writes.0, writes_partial: writes.1, bytes_total: 5000 },
            duration: Duration::from_secs(3),
            update_type,
        };
        ::std::assert_eq!(rendered(&update, false), expected, "{label}");
    }
    ''',
    'without_a_localizer_the_message_ids_are_written': r'''
    let first = rendered(&progress(0, Duration::from_secs(1)), false);
    ::std::assert_eq!(first, written("dd-progress-bytes-copied\n"), "0 bytes");
    for (bytes, rewrite, expected) in [
        (1u128, false, "dd-progress-byte-copied\n"),
        (1, true, "\rdd-progress-byte-copied"),
        (2, false, "dd-progress-bytes-copied\n"),
        (999, true, "\rdd-progress-bytes-copied"),
        (1000, false, "dd-progress-bytes-copied-si\n"),
        (1023, true, "\rdd-progress-bytes-copied-si"),
        (1024, false, "dd-progress-bytes-copied-si-iec\n"),
        (u64::MAX as u128 + 1, true, "\rdd-progress-bytes-copied-si-iec"),
    ] {
        ::std::assert_eq!(rendered(&progress(bytes, Duration::from_secs(1)), rewrite), written(expected),
            "{bytes} bytes, rewrite {rewrite}");
    }
    ''',
    'line_is_appended_after_existing_output': r'''
    let localized = english();
    let update = progress(64, Duration::from_millis(16));
    let mut out: Vec<u8> = b"earlier output\n".to_vec();
    let first = update.write_prog_line(&mut out, false).map_err(|error| error.to_string());
    let second = update.write_prog_line(&mut out, true).map_err(|error| error.to_string());
    ::std::assert!(localized, "setup_localization(\"dd\")");
    ::std::assert_eq!((first, second), (Ok(()), Ok(())), "results");
    ::std::assert_eq!(String::from_utf8_lossy(&out),
        "earlier output\n64 bytes copied, 0.016 s, 4.0 kB/s\n\r64 bytes copied, 0.016 s, 4.0 kB/s", "vector contents");
    ''',
}
