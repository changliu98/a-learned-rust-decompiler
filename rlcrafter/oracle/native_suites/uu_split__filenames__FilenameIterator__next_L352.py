"""Supplemental cases for uu_split::filenames::FilenameIterator::next."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/filenames.rs'
START = 12821
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{OsStr, OsString};
use ::std::os::unix::ffi::{OsStrExt, OsStringExt};

fn fixed(radix: u8, width: usize, start: usize) -> Number {
    match FixedWidthNumber::new(radix, width, start) {
        Ok(number) => Number::FixedWidth(number),
        Err(_) => ::std::panic!("radix {radix}, width {width} cannot hold {start}"),
    }
}

fn dynamic(radix: u8, start: usize) -> Number {
    Number::DynamicWidth(DynamicWidthNumber::new(radix, start))
}

/// An iterator in the given state, built without `FilenameIterator::new`.
fn built<'a>(prefix: &'a OsStr, additional_suffix: &'a OsStr, number: Number, first_iteration: bool) -> FilenameIterator<'a> {
    FilenameIterator { prefix, additional_suffix, number, first_iteration }
}

/// The results of `count` calls of `next`.
fn calls(iterator: &mut FilenameIterator<'_>, count: usize) -> Vec<Option<OsString>> {
    (0..count).map(|_| iterator.next()).collect()
}

fn expected(names: &[Option<&str>]) -> Vec<Option<OsString>> {
    names.iter().map(|name| name.map(OsString::from)).collect()
}

/// Fails at the first call whose result differs, naming its position.
fn assert_sequence(got: &[Option<OsString>], want: &[Option<OsString>], label: &str) {
    ::std::assert_eq!(got.len(), want.len(), "{label}: number of calls");
    if let Some(index) = got.iter().zip(want).position(|(left, right)| left != right) {
        ::std::panic!("{label}: call {} returned {:?}, expected {:?}", index + 1, got[index], want[index]);
    }
}
'''
CASES = {
    'first_call_renders_the_current_number_without_incrementing': r'''
    let rows: [(&str, Number, &str); 6] = [
        ("fixed alphabetic width 2 at 0", fixed(26, 2, 0), "aa"),
        ("fixed decimal width 3 at 7", fixed(10, 3, 7), "007"),
        ("fixed hexadecimal width 2 at 254", fixed(16, 2, 254), "fe"),
        ("auto-widening alphabetic at 649", dynamic(26, 649), "yz"),
        ("auto-widening decimal at 90", dynamic(10, 90), "9000"),
        ("auto-widening hexadecimal at 240", dynamic(16, 240), "f000"),
    ];
    for (label, number, digits) in rows {
        let mut iterator = built(OsStr::new("p-"), OsStr::new(".s"), number, true);
        let name = iterator.next();
        ::std::assert_eq!(name, Some(OsString::from(::std::format!("p-{digits}.s"))), "{label}: name");
        ::std::assert!(!iterator.first_iteration, "{label}: first_iteration after the call");
        ::std::assert_eq!(iterator.number.to_string(), digits, "{label}: number after the call");
    }
    ''',
    'later_calls_increment_before_rendering': r'''
    let rows: [(&str, Number, Option<&str>, &str); 8] = [
        ("fixed alphabetic width 2 at 0", fixed(26, 2, 0), Some("ab"), "ab"),
        ("fixed decimal width 1 at 3", fixed(10, 1, 3), Some("4"), "4"),
        ("fixed hexadecimal width 2 at 15", fixed(16, 2, 15), Some("10"), "10"),
        ("auto-widening decimal at 89", dynamic(10, 89), Some("9000"), "9000"),
        ("auto-widening alphabetic at 649", dynamic(26, 649), Some("zaaa"), "zaaa"),
        ("auto-widening hexadecimal at 239", dynamic(16, 239), Some("f000"), "f000"),
        ("fixed hexadecimal width 3 at 4095", fixed(16, 3, 4095), None, "fff"),
        ("fixed decimal width 0 at 0", fixed(10, 0, 0), None, ""),
    ];
    for (label, number, digits, after) in rows {
        let mut iterator = built(OsStr::new("p-"), OsStr::new(".s"), number, false);
        let name = iterator.next();
        ::std::assert_eq!(name, digits.map(|digits| OsString::from(::std::format!("p-{digits}.s"))), "{label}: name");
        ::std::assert!(!iterator.first_iteration, "{label}: first_iteration after the call");
        ::std::assert_eq!(iterator.number.to_string(), after, "{label}: number after the call");
    }
    ''',
    'exhausted_fixed_width_returns_none_and_keeps_the_last_number': r'''
    let rows: [(&str, Number, [Option<&str>; 6], &str); 4] = [
        ("decimal width 2 from 97", fixed(10, 2, 97), [Some("q97"), Some("q98"), Some("q99"), None, None, None], "99"),
        ("hexadecimal width 1 from 14", fixed(16, 1, 14), [Some("qe"), Some("qf"), None, None, None, None], "f"),
        ("alphabetic width 3 from 17574", fixed(26, 3, 17574),
            [Some("qzzy"), Some("qzzz"), None, None, None, None], "zzz"),
        ("alphabetic width 0 at 0", fixed(26, 0, 0), [Some("q"), None, None, None, None, None], ""),
    ];
    for (label, number, want, after) in rows {
        let mut iterator = built(OsStr::new("q"), OsStr::new(""), number, true);
        let got = calls(&mut iterator, 6);
        assert_sequence(&got, &expected(&want), label);
        ::std::assert_eq!(iterator.number.to_string(), after, "{label}: number after the calls");
        ::std::assert!(!iterator.first_iteration, "{label}: first_iteration after the calls");
    }
    ''',
    'fixed_width_at_usize_max_stops_without_overflow': r'''
    let mut iterator = built(OsStr::new(""), OsStr::new(""), fixed(10, 20, usize::MAX), true);
    assert_sequence(&calls(&mut iterator, 3), &expected(&[Some("18446744073709551615"), None, None]),
        "decimal width 20 at usize::MAX");
    ::std::assert_eq!(iterator.number.to_string(), "18446744073709551615",
        "decimal width 20 at usize::MAX: number after the calls");
    let mut iterator = built(OsStr::new(""), OsStr::new(""), fixed(16, 16, usize::MAX - 1), true);
    assert_sequence(&calls(&mut iterator, 3), &expected(&[Some("fffffffffffffffe"), Some("ffffffffffffffff"), None]),
        "hexadecimal width 16 from usize::MAX - 1");
    let mut iterator = built(OsStr::new("m"), OsStr::new(""), fixed(26, 14, usize::MAX), false);
    assert_sequence(&calls(&mut iterator, 2), &expected(&[None, None]),
        "alphabetic width 14 at usize::MAX, after the first call");
    ::std::assert_eq!(iterator.number.to_string(), "hlhxczmxsyumqp",
        "alphabetic width 14 at usize::MAX: number after the calls");
    ''',
    'names_join_prefix_number_and_additional_suffix_bytes': r'''
    let pairs: [(&[u8], &[u8]); 6] = [
        (b"", b""),
        (b"\xff", b"\xfe\xfd"),
        ("\u{65e5}\u{672c}-".as_bytes(), ".\u{fc}".as_bytes()),
        (b"a/b/", b"/"),
        (b" ", b" "),
        (b"x.", b".y"),
    ];
    for (prefix, additional) in pairs {
        let mut iterator = built(OsStr::from_bytes(prefix), OsStr::from_bytes(additional), fixed(10, 2, 9), true);
        let got: Vec<Option<Vec<u8>>> = (0..3).map(|_| iterator.next().map(OsString::into_vec)).collect();
        let want: Vec<Option<Vec<u8>>> = ["09", "10", "11"].iter()
            .map(|digits| Some([prefix, digits.as_bytes(), additional].concat())).collect();
        ::std::assert_eq!(got, want, "prefix {:?}, additional suffix {:?}", OsStr::from_bytes(prefix),
            OsStr::from_bytes(additional));
    }
    ''',
    'each_name_is_a_new_owned_value': r'''
    let prefix = OsStr::new("own-");
    let additional = OsStr::new(".bin");
    let mut iterator = built(prefix, additional, dynamic(26, 0), true);
    let mut first = iterator.next().unwrap_or_default();
    first.push("-changed");
    let second = iterator.next();
    ::std::assert_eq!(first, "own-aa.bin-changed", "first name after appending to it");
    ::std::assert_eq!(second, Some(OsString::from("own-ab.bin")), "second name");
    ::std::assert!(::std::ptr::eq(iterator.prefix, prefix), "prefix after the calls");
    ::std::assert!(::std::ptr::eq(iterator.additional_suffix, additional), "additional suffix after the calls");
    ::std::assert_eq!(iterator.number.to_string(), "ab", "number after the calls");
    ''',
    'fixed_width_two_digit_names_run_through_the_alphabet_in_order': r'''
    let rows: [(&str, u8, &str); 3] = [
        ("alphabetic", 26, "abcdefghijklmnopqrstuvwxyz"),
        ("decimal", 10, "0123456789"),
        ("hexadecimal", 16, "0123456789abcdef"),
    ];
    for (label, radix, alphabet) in rows {
        let mut iterator = built(OsStr::new("n"), OsStr::new(".e"), fixed(radix, 2, 0), true);
        let got = calls(&mut iterator, alphabet.len() * alphabet.len() + 3);
        let mut want: Vec<Option<OsString>> = alphabet.chars()
            .flat_map(|high| alphabet.chars().map(move |low| Some(OsString::from(::std::format!("n{high}{low}.e")))))
            .collect();
        want.extend([None, None, None]);
        assert_sequence(&got, &want, label);
    }
    ''',
    'auto_widening_names_widen_again_at_the_second_boundary': r'''
    let rows: [(&str, u8, usize, &[&str]); 3] = [
        ("decimal from 985", 10, 985, &["9895", "9896", "9897", "9898", "9899", "990000", "990001", "990002"]),
        ("hexadecimal from 4077", 16, 4077, &["fefd", "fefe", "feff", "ff0000", "ff0001", "ff0002"]),
        ("alphabetic from 17547", 26, 17547, &["zyzx", "zyzy", "zyzz", "zzaaaa", "zzaaab", "zzaaac"]),
    ];
    for (label, radix, start, names) in rows {
        let mut iterator = built(OsStr::new(""), OsStr::new(""), dynamic(radix, start), true);
        let got = calls(&mut iterator, names.len());
        let want: Vec<Option<OsString>> = names.iter().map(|name| Some(OsString::from(name))).collect();
        assert_sequence(&got, &want, label);
    }
    ''',
    'first_iteration_flag_and_number_after_each_call': r'''
    let mut iterator = built(OsStr::new("s"), OsStr::new(""), fixed(10, 1, 7), true);
    let mut states: Vec<(Option<OsString>, bool, String)> = Vec::new();
    for _ in 0..5 {
        let name = iterator.next();
        states.push((name, iterator.first_iteration, iterator.number.to_string()));
    }
    let want: Vec<(Option<OsString>, bool, String)> = [
        (Some("s7"), "7"), (Some("s8"), "8"), (Some("s9"), "9"), (None, "9"), (None, "9"),
    ].iter().map(|&(name, number)| (name.map(OsString::from), false, number.to_string())).collect();
    ::std::assert_eq!(states, want, "fixed decimal width 1 from 7");
    let mut iterator = built(OsStr::new("s"), OsStr::new(""), dynamic(10, 88), true);
    let mut states: Vec<(Option<OsString>, bool, String)> = Vec::new();
    for _ in 0..3 {
        let name = iterator.next();
        states.push((name, iterator.first_iteration, iterator.number.to_string()));
    }
    let want: Vec<(Option<OsString>, bool, String)> = [("s88", "88"), ("s89", "89"), ("s9000", "9000")]
        .iter().map(|&(name, number)| (Some(OsString::from(name)), false, number.to_string())).collect();
    ::std::assert_eq!(states, want, "auto-widening decimal from 88");
    ''',
    'long_runs_follow_the_numbers_own_increments': r'''
    let rows: [(&str, Number); 4] = [
        ("auto-widening alphabetic from 0", dynamic(26, 0)),
        ("auto-widening decimal from 0", dynamic(10, 0)),
        ("auto-widening hexadecimal from 0", dynamic(16, 0)),
        ("fixed alphabetic width 3 from 0", fixed(26, 3, 0)),
    ];
    for (label, number) in rows {
        let mut reference = number.clone();
        let mut iterator = built(OsStr::new("r-"), OsStr::new(".z"), number, true);
        let got = calls(&mut iterator, 20_000);
        let mut want = Vec::with_capacity(got.len());
        let mut exhausted = false;
        for index in 0..got.len() {
            if index > 0 && !exhausted {
                exhausted = reference.increment().is_err();
            }
            want.push((!exhausted).then(|| OsString::from(::std::format!("r-{reference}.z"))));
        }
        assert_sequence(&got, &want, label);
    }
    ''',
}
