"""Supplemental cases for uu_split::filenames::FilenameIterator::new."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/filenames.rs'
START = 11853
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::os::unix::ffi::{OsStrExt, OsStringExt};
use ::uucore::error::{UError, UResult};

const START_TOO_LARGE: &str = "split-error-numerical-suffix-start-too-large";

fn suffix_of(stype: SuffixType, length: usize, start: usize, auto_widening: bool, additional: &[u8]) -> Suffix {
    Suffix { stype, length, start, auto_widening, additional: OsStr::from_bytes(additional).to_os_string() }
}

fn kind(stype: SuffixType) -> &'static str {
    match stype {
        SuffixType::Alphabetic => "alphabetic",
        SuffixType::Decimal => "decimal",
        SuffixType::Hexadecimal => "hexadecimal",
    }
}

fn accepted<'a>(result: UResult<FilenameIterator<'a>>, label: &str) -> FilenameIterator<'a> {
    match result {
        Ok(iterator) => iterator,
        Err(error) => ::std::panic!("{label}: returned Err({error:?})"),
    }
}

fn rejected(result: UResult<FilenameIterator<'_>>, label: &str) -> Box<dyn UError> {
    match result {
        Ok(_) => ::std::panic!("{label}: returned Ok"),
        Err(error) => error,
    }
}

/// The exit code, usage flag, text and value of a start-too-large error.
fn assert_start_too_large(error: &dyn UError, message: &str, label: &str) {
    ::std::assert_eq!(error.code(), 1, "{label}: exit code");
    ::std::assert!(!error.usage(), "{label}: usage flag");
    ::std::assert_eq!(error.to_string(), message, "{label}: error text");
    ::std::assert_eq!(::std::format!("{error:?}"), ::std::format!("USimpleError {{ code: 1, message: {message:?} }}"),
        "{label}: error value");
}

/// Up to `limit` names from the iterator, as bytes.
fn names(iterator: &mut FilenameIterator<'_>, limit: usize) -> Vec<Vec<u8>> {
    iterator.take(limit).map(OsString::into_vec).collect()
}

fn joined(prefix: &[u8], digits: &str, additional: &[u8]) -> Vec<u8> {
    [prefix, digits.as_bytes(), additional].concat()
}

struct EnvGuard {
    key: &'static str,
    previous: Option<OsString>,
}

impl EnvGuard {
    fn set(key: &'static str, value: &str) -> Self {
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
'''
CASES = {
    'fixed_width_start_must_fit_the_length_in_every_radix': r'''
    let rows: [(SuffixType, usize, usize, Option<&str>); 23] = [
        (SuffixType::Alphabetic, 1, 25, Some("z")),
        (SuffixType::Alphabetic, 1, 26, None),
        (SuffixType::Alphabetic, 2, 675, Some("zz")),
        (SuffixType::Alphabetic, 2, 676, None),
        (SuffixType::Alphabetic, 3, 731, Some("bcd")),
        (SuffixType::Alphabetic, 3, 17575, Some("zzz")),
        (SuffixType::Alphabetic, 3, 17576, None),
        (SuffixType::Alphabetic, 14, usize::MAX, Some("hlhxczmxsyumqp")),
        (SuffixType::Alphabetic, 13, usize::MAX, None),
        (SuffixType::Decimal, 1, 9, Some("9")),
        (SuffixType::Decimal, 1, 10, None),
        (SuffixType::Decimal, 4, 9999, Some("9999")),
        (SuffixType::Decimal, 4, 10000, None),
        (SuffixType::Decimal, 5, 42, Some("00042")),
        (SuffixType::Decimal, 20, usize::MAX, Some("18446744073709551615")),
        (SuffixType::Decimal, 19, usize::MAX, None),
        (SuffixType::Hexadecimal, 1, 15, Some("f")),
        (SuffixType::Hexadecimal, 1, 16, None),
        (SuffixType::Hexadecimal, 3, 0xabc, Some("abc")),
        (SuffixType::Hexadecimal, 4, 0xffff, Some("ffff")),
        (SuffixType::Hexadecimal, 4, 0x10000, None),
        (SuffixType::Hexadecimal, 16, usize::MAX, Some("ffffffffffffffff")),
        (SuffixType::Hexadecimal, 15, usize::MAX, None),
    ];
    let mut differences = Vec::new();
    for (stype, length, start, digits) in rows {
        let suffix = suffix_of(stype, length, start, false, b".s");
        let got = match FilenameIterator::new(OsStr::new("p-"), &suffix) {
            Ok(mut iterator) => Ok((iterator.number.to_string(), iterator.next().map(OsString::into_vec))),
            Err(error) => Err(error.to_string()),
        };
        let expected = match digits {
            Some(digits) => Ok((digits.to_string(), Some(joined(b"p-", digits, b".s")))),
            None => Err(START_TOO_LARGE.to_string()),
        };
        if got != expected {
            differences.push(::std::format!("{} width {length} start {start}: got {got:?}, expected {expected:?}",
                kind(stype)));
        }
    }
    ::std::assert!(differences.is_empty(), "{} of {} rows differ:\n{}", differences.len(), rows.len(),
        differences.join("\n"));
    ''',
    'start_too_large_error_is_a_code_1_simple_error_with_the_message_id': r'''
    let rows: [(&str, SuffixType, usize, usize); 4] = [
        ("alphabetic width 1 at 26", SuffixType::Alphabetic, 1, 26),
        ("decimal width 0 at 1", SuffixType::Decimal, 0, 1),
        ("hexadecimal width 15 at usize::MAX", SuffixType::Hexadecimal, 15, usize::MAX),
        ("alphabetic width 13 at usize::MAX", SuffixType::Alphabetic, 13, usize::MAX),
    ];
    for (label, stype, length, start) in rows {
        let suffix = suffix_of(stype, length, start, false, b".txt");
        let error = rejected(FilenameIterator::new(OsStr::new("x"), &suffix), label);
        assert_start_too_large(&*error, START_TOO_LARGE, label);
    }
    ''',
    'start_too_large_error_text_is_the_localized_message': r'''
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let suffix = suffix_of(SuffixType::Alphabetic, 2, 676, false, b"");
    let result = FilenameIterator::new(OsStr::new("x"), &suffix);
    ::std::assert!(localized, "setup_localization(\"split\") failed");
    let expected = ::uucore::translate!("split-error-numerical-suffix-start-too-large");
    ::std::assert_eq!(expected, "numerical suffix start value is too large for the suffix length", "localized message");
    let error = rejected(result, "alphabetic width 2 at 676");
    assert_start_too_large(&*error, &expected, "alphabetic width 2 at 676");
    ''',
    'auto_widening_ignores_the_length_and_accepts_any_start': r'''
    let rows: [(SuffixType, usize, usize, &str); 8] = [
        (SuffixType::Decimal, 0, 0, "00"),
        (SuffixType::Decimal, 1, 100, "9010"),
        (SuffixType::Decimal, usize::MAX, 12345, "99902355"),
        (SuffixType::Decimal, 2, 1_000_000_000_000_000_000, "999999999999999990000000000000000010"),
        (SuffixType::Alphabetic, 5, 0, "aa"),
        (SuffixType::Alphabetic, 1, 1_000_000, "zzzbexio"),
        (SuffixType::Hexadecimal, 4096, 240, "f000"),
        (SuffixType::Hexadecimal, 0, 1 << 40, "fffffffff00000000010"),
    ];
    for (stype, length, start, digits) in rows {
        let suffix = suffix_of(stype, length, start, true, b".x");
        let result = FilenameIterator::new(OsStr::new("w-"), &suffix);
        let label = ::std::format!("{} auto-widening, length {length}, start {start}", kind(stype));
        let mut iterator = accepted(result, &label);
        ::std::assert!(::std::matches!(iterator.number, Number::DynamicWidth(_)), "{label}: number kind");
        ::std::assert!(iterator.first_iteration, "{label}: first_iteration");
        ::std::assert_eq!(iterator.number.to_string(), digits, "{label}: number text");
        ::std::assert_eq!(names(&mut iterator, 1), [joined(b"w-", digits, b".x")], "{label}: first name");
    }
    ''',
    'fixed_width_iterator_borrows_its_prefix_and_additional_suffix': r'''
    let suffix = suffix_of(SuffixType::Hexadecimal, 3, 0x2a, false, b".part");
    let prefix = OsStr::new("chunk-");
    let mut iterator = accepted(FilenameIterator::new(prefix, &suffix), "hexadecimal width 3 at 0x2a");
    ::std::assert!(::std::ptr::eq(iterator.prefix, prefix), "prefix is the given slice");
    ::std::assert!(::std::ptr::eq(iterator.additional_suffix, suffix.additional.as_os_str()),
        "additional suffix is the suffix's own string");
    ::std::assert!(iterator.first_iteration, "first_iteration");
    ::std::assert!(::std::matches!(iterator.number, Number::FixedWidth(_)), "number kind");
    ::std::assert_eq!(iterator.number.to_string(), "02a", "number text");
    ::std::assert_eq!(names(&mut iterator, 2), [b"chunk-02a.part".to_vec(), b"chunk-02b.part".to_vec()], "first names");
    ''',
    'auto_widening_iterator_borrows_its_prefix_and_additional_suffix': r'''
    let suffix = suffix_of(SuffixType::Alphabetic, 3, 649, true, b".part");
    let prefix = OsStr::new("chunk-");
    let mut iterator = accepted(FilenameIterator::new(prefix, &suffix), "alphabetic auto-widening at 649");
    ::std::assert!(::std::ptr::eq(iterator.prefix, prefix), "prefix is the given slice");
    ::std::assert!(::std::ptr::eq(iterator.additional_suffix, suffix.additional.as_os_str()),
        "additional suffix is the suffix's own string");
    ::std::assert!(iterator.first_iteration, "first_iteration");
    ::std::assert!(::std::matches!(iterator.number, Number::DynamicWidth(_)), "number kind");
    ::std::assert_eq!(iterator.number.to_string(), "yz", "number text");
    ::std::assert_eq!(names(&mut iterator, 2), [b"chunk-yz.part".to_vec(), b"chunk-zaaa.part".to_vec()], "first names");
    ''',
    'zero_length_fixed_width_yields_one_name_without_digits': r'''
    let rows: [(&str, SuffixType); 3] = [
        ("alphabetic", SuffixType::Alphabetic),
        ("decimal", SuffixType::Decimal),
        ("hexadecimal", SuffixType::Hexadecimal),
    ];
    for (label, stype) in rows {
        let fits = suffix_of(stype, 0, 0, false, b".x");
        let mut iterator = accepted(FilenameIterator::new(OsStr::new("p"), &fits), label);
        ::std::assert!(::std::matches!(iterator.number, Number::FixedWidth(_)), "{label} width 0 at 0: number kind");
        ::std::assert_eq!(iterator.number.to_string(), "", "{label} width 0 at 0: number text");
        ::std::assert_eq!(names(&mut iterator, 3), [b"p.x".to_vec()], "{label} width 0 at 0: names");
        let too_large = suffix_of(stype, 0, 1, false, b".x");
        let error = rejected(FilenameIterator::new(OsStr::new("p"), &too_large), label);
        assert_start_too_large(&*error, START_TOO_LARGE, &::std::format!("{label} width 0 at 1"));
    }
    ''',
    'iterators_made_from_one_suffix_are_independent': r'''
    let suffix = suffix_of(SuffixType::Alphabetic, 2, 24, false, b"");
    let mut first = accepted(FilenameIterator::new(OsStr::new("a-"), &suffix), "first iterator");
    let mut second = accepted(FilenameIterator::new(OsStr::new("b-"), &suffix), "second iterator");
    ::std::assert_eq!(names(&mut first, 3), [b"a-ay".to_vec(), b"a-az".to_vec(), b"a-ba".to_vec()], "first iterator");
    ::std::assert_eq!(names(&mut second, 1), [b"b-ay".to_vec()], "second iterator after the first advanced");
    let mut third = accepted(FilenameIterator::new(OsStr::new("a-"), &suffix), "third iterator");
    ::std::assert_eq!(names(&mut third, 1), [b"a-ay".to_vec()], "third iterator after the others advanced");
    ::std::assert_eq!((suffix.length, suffix.start, suffix.auto_widening), (2, 24, false), "suffix fields");
    ''',
    'prefix_and_additional_suffix_bytes_are_used_verbatim': r'''
    let pairs: [(&[u8], &[u8]); 7] = [
        (b"", b""),
        (b"dir/sub/", b".tar.gz"),
        (b"with space ", b" end"),
        (b"\xff\xfe", b"\x80"),
        ("\u{65e5}\u{672c}-".as_bytes(), ".\u{fc}".as_bytes()),
        (b"-", b"-"),
        (b"x", b"/"),
    ];
    for (prefix, additional) in pairs {
        let fixed = suffix_of(SuffixType::Decimal, 2, 7, false, additional);
        let widening = suffix_of(SuffixType::Hexadecimal, 2, 239, true, additional);
        let mut fixed_names = accepted(FilenameIterator::new(OsStr::from_bytes(prefix), &fixed), "decimal width 2 at 7");
        let mut widening_names = accepted(FilenameIterator::new(OsStr::from_bytes(prefix), &widening),
            "hexadecimal auto-widening at 239");
        let label = ::std::format!("prefix {:?}, additional suffix {:?}", OsStr::from_bytes(prefix),
            OsStr::from_bytes(additional));
        ::std::assert_eq!(names(&mut fixed_names, 2), [joined(prefix, "07", additional), joined(prefix, "08", additional)],
            "{label}: decimal width 2 names");
        ::std::assert_eq!(names(&mut widening_names, 2),
            [joined(prefix, "ef", additional), joined(prefix, "f000", additional)],
            "{label}: hexadecimal auto-widening names");
    }
    ''',
    'start_errors_do_not_depend_on_prefix_or_additional_suffix': r'''
    let pairs: [(&[u8], &[u8]); 4] = [(b"", b""), (b"\xff", b"\xfe"), (b"a/b", b"/c"), (b"p", b".txt")];
    for (prefix, additional) in pairs {
        let alphabetic = suffix_of(SuffixType::Alphabetic, 3, 17576, false, additional);
        let hexadecimal = suffix_of(SuffixType::Hexadecimal, 1, 16, false, additional);
        let first = rejected(FilenameIterator::new(OsStr::from_bytes(prefix), &alphabetic), "alphabetic width 3 at 17576");
        let second = rejected(FilenameIterator::new(OsStr::from_bytes(prefix), &hexadecimal), "hexadecimal width 1 at 16");
        let label = ::std::format!("prefix {:?}, additional suffix {:?}", OsStr::from_bytes(prefix),
            OsStr::from_bytes(additional));
        assert_start_too_large(&*first, START_TOO_LARGE, &::std::format!("{label}: alphabetic width 3 at 17576"));
        assert_start_too_large(&*second, START_TOO_LARGE, &::std::format!("{label}: hexadecimal width 1 at 16"));
    }
    ''',
    'long_fixed_widths_pad_the_start_with_zero_digits': r'''
    let rows: [(SuffixType, usize, usize, char, &str); 4] = [
        (SuffixType::Alphabetic, 4096, 0, 'a', ""),
        (SuffixType::Alphabetic, 40, 27, 'a', "bb"),
        (SuffixType::Decimal, 300, 123, '0', "123"),
        (SuffixType::Hexadecimal, 64, 255, '0', "ff"),
    ];
    for (stype, length, start, zero, tail) in rows {
        let suffix = suffix_of(stype, length, start, false, b"");
        let result = FilenameIterator::new(OsStr::new("L"), &suffix);
        let label = ::std::format!("{} width {length} at {start}", kind(stype));
        let mut iterator = accepted(result, &label);
        let digits: String = ::std::iter::repeat_n(zero, length - tail.len()).chain(tail.chars()).collect();
        ::std::assert_eq!(iterator.number.to_string(), digits, "{label}: number text");
        ::std::assert_eq!(names(&mut iterator, 1), [joined(b"L", &digits, b"")], "{label}: first name");
    }
    let unbounded = suffix_of(SuffixType::Decimal, usize::MAX, 5, false, b"");
    let iterator = accepted(FilenameIterator::new(OsStr::new("L"), &unbounded), "decimal width usize::MAX at 5");
    ::std::assert!(::std::matches!(iterator.number, Number::FixedWidth(_)), "width usize::MAX: number kind");
    ::std::assert!(iterator.first_iteration, "width usize::MAX: first_iteration");
    ''',
}
