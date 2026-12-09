"""Supplemental cases for uu_dd::blocks::unblock."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/blocks.rs'
START = 1703
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::any::Any;

/// The bytes escaped, or their length and escaped ends when longer than 64 bytes.
fn escaped(bytes: &[u8]) -> String {
    if bytes.len() <= 64 {
        return bytes.escape_ascii().to_string();
    }
    ::std::format!("<{} bytes: \"{}\" ... \"{}\">", bytes.len(), bytes[..24].escape_ascii(),
        bytes[bytes.len() - 24..].escape_ascii())
}

fn assert_bytes(actual: &[u8], expected: &[u8], label: &str) {
    if actual == expected {
        return;
    }
    let index = actual.iter().zip(expected).position(|(a, e)| a != e).unwrap_or(actual.len().min(expected.len()));
    let start = index.saturating_sub(8);
    let around = |bytes: &[u8]| escaped(&bytes[start.min(bytes.len())..(index + 8).min(bytes.len())]);
    ::std::panic!("{label}: got \"{}\" ({} bytes), expected \"{}\" ({} bytes); first difference at byte {index}: \
        got \"{}\", expected \"{}\" from byte {start}",
        escaped(actual), actual.len(), escaped(expected), expected.len(), around(actual), around(expected));
}

fn expect(buf: &[u8], cbs: usize, expected: &[u8]) {
    let actual = unblock(buf, cbs);
    assert_bytes(&actual, expected, &::std::format!("unblock(\"{}\", cbs {cbs})", escaped(buf)));
}

fn panic_text(payload: &(dyn Any + Send)) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        return (*text).to_string();
    }
    payload.downcast_ref::<String>().cloned().unwrap_or_else(|| String::from("<panic payload is not a string>"))
}
'''
CASES = {
    'a_short_final_chunk_is_trimmed_and_terminated': r'''
    expect(b"abcd", 3, b"abc\nd\n");
    expect(b"abcd  ", 4, b"abcd\n\n");
    expect(b"ab c", 3, b"ab\nc\n");
    expect(b"abc d ", 4, b"abc\nd\n");
    expect(b"abcdefg", 3, b"abc\ndef\ng\n");
    expect(b"abcdef ", 3, b"abc\ndef\n\n");
    ''',
    'only_the_space_byte_is_trimmed': r'''
    expect(b"a\t  ", 4, b"a\t\n");
    expect(b"a \x00 ", 4, b"a \x00\n");
    expect(b"a\xa0  ", 4, b"a\xa0\n");
    expect(b"a\r  ", 4, b"a\r\n");
    expect(b"\x0b\x0c\x7f\xff", 4, b"\x0b\x0c\x7f\xff\n");
    expect(b"\x00\x00\x00\x00", 2, b"\x00\x00\n\x00\x00\n");
    expect(b"  \t ", 4, b"  \t\n");
    expect(b"_ _ ", 4, b"_ _\n");
    expect(b" !", 2, b" !\n");
    ''',
    'newline_bytes_inside_a_chunk_are_kept_as_data': r'''
    expect(b"a\n\n", 3, b"a\n\n\n");
    expect(b"\n  ", 3, b"\n\n");
    expect(b"  \n", 3, b"  \n\n");
    expect(b"a\n b\n  ", 3, b"a\n\nb\n\n\n");
    expect(b"\n", 4, b"\n\n");
    ''',
    'cbs_one_gives_one_line_per_byte': r'''
    expect(b"a b", 1, b"a\n\nb\n");
    expect(b"   ", 1, b"\n\n\n");
    expect(b"\n", 1, b"\n\n");
    expect(b"x", 1, b"x\n");
    expect(b"", 1, b"");
    ''',
    'a_cbs_at_least_the_buffer_length_gives_one_line': r'''
    expect(b"ab  ", 100, b"ab\n");
    expect(b"ab  ", usize::MAX, b"ab\n");
    expect(b"    ", usize::MAX, b"\n");
    expect(b" a b ", 5, b" a b\n");
    expect(b" a b ", 6, b" a b\n");
    expect(b"", usize::MAX, b"");
    expect(b"", 7, b"");
    ''',
    'chunks_are_trimmed_independently': r'''
    expect(b"ab  cd  ", 4, b"ab\ncd\n");
    expect(b"ab   cd ", 4, b"ab\n cd\n");
    expect(b"    x   ", 4, b"\nx\n");
    expect(b"   x    ", 4, b"   x\n\n");
    expect(b"a b c d ", 2, b"a\nb\nc\nd\n");
    expect(b" a b c d", 2, b" a\n b\n c\n d\n");
    ''',
    'trailing_space_runs_of_every_length_are_removed': r'''
    expect(b"x", 1, b"x\n");
    for count in 1..=9usize {
        let spaces = b" ".repeat(count);
        let mut trailing = b"x".to_vec();
        trailing.extend_from_slice(&spaces);
        expect(&trailing, count + 1, b"x\n");
        expect(&spaces, count, b"\n");
        let mut leading = spaces.clone();
        leading.push(b'x');
        let mut kept = leading.clone();
        kept.push(b'\n');
        expect(&leading, count + 1, &kept);
        let mut both = leading.clone();
        both.extend_from_slice(&spaces);
        expect(&both, 2 * count + 1, &kept);
    }
    ''',
    'zero_cbs_panics_like_slice_chunks': r'''
    expect(b"ab", 2, b"ab\n");
    for buf in [&b"ab"[..], &b""[..], &b"   "[..]] {
        let label = ::std::format!("unblock(\"{}\", cbs 0)", escaped(buf));
        match ::std::panic::catch_unwind(|| unblock(buf, 0)) {
            Ok(bytes) => ::std::panic!("{label}: returned \"{}\"", escaped(&bytes)),
            Err(payload) => ::std::assert_eq!(panic_text(&*payload), "chunk size must be non-zero", "{label}: panic message"),
        }
    }
    ''',
    'long_buffers_unblock_every_record': r'''
    expect(&b"rec  ".repeat(2000), 5, &b"rec\n".repeat(2000));
    let mut records = Vec::new();
    let mut lines = Vec::new();
    for index in 0..1000 {
        records.extend_from_slice(::std::format!("{:<8}", ::std::format!("r{index}")).as_bytes());
        lines.extend_from_slice(::std::format!("r{index}\n").as_bytes());
    }
    expect(&records, 8, &lines);
    expect(&b" ".repeat(8000), 8, &b"\n".repeat(1000));
    let mut wide = b"a".repeat(70000);
    wide.extend_from_slice(&b" ".repeat(70000));
    let mut wide_lines = b"a".repeat(65536);
    wide_lines.push(b'\n');
    wide_lines.extend_from_slice(&b"a".repeat(70000 - 65536));
    wide_lines.extend_from_slice(b"\n\n");
    expect(&wide, 65536, &wide_lines);
    ''',
}
