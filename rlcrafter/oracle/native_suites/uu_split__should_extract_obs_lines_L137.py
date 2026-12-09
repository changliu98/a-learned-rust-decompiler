"""Supplemental cases for uu_split::should_extract_obs_lines."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 4747
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// The bytes after the leading `-` for which the original answers false.
const REFUSED_SECOND_BYTES: &[u8] = b"-abClnt";

/// The first 24 entries, and how many there are.
fn shown(entries: &[String]) -> String {
    let mut text = entries.iter().take(24).cloned().collect::<Vec<String>>().join(", ");
    if entries.len() > 24 {
        text.push_str(", ...");
    }
    ::std::format!("{} differ: {text}", entries.len())
}

/// The slices whose answer with these flags is not `expected`, each with its answer.
fn differing(slices: &[String], long: bool, short: bool, expected: bool) -> Vec<String> {
    slices
        .iter()
        .filter_map(|slice| {
            let answer = should_extract_obs_lines(slice, long, short);
            (answer != expected).then(|| ::std::format!("{slice:?} -> {answer}"))
        })
        .collect()
}

fn expect_all(slices: &[&str], long: bool, short: bool, expected: bool, label: &str) {
    let owned: Vec<String> = slices.iter().map(|slice| slice.to_string()).collect();
    let wrong = differing(&owned, long, short, expected);
    ::std::assert!(wrong.is_empty(), "{label}, flags ({long}, {short}), expected {expected}: {}", shown(&wrong));
}

/// Every head followed by every tail.
fn joined(heads: &[&str], tails: &[&str]) -> Vec<String> {
    heads.iter().flat_map(|head| tails.iter().map(move |tail| ::std::format!("{head}{tail}"))).collect()
}

/// The answers without preceding flags, in order.
fn answers(slices: &[&str]) -> Vec<bool> {
    slices.iter().map(|slice| should_extract_obs_lines(slice, false, false)).collect()
}
'''
CASES = {
    'every_one_and_two_byte_ascii_slice_without_flags': r'''
    let mut wrong = Vec::new();
    for first in 0u8..128 {
        let single = char::from(first).to_string();
        let answer = should_extract_obs_lines(&single, false, false);
        if answer != (first == b'-') {
            wrong.push(::std::format!("{single:?} -> {answer}"));
        }
        for second in 0u8..128 {
            let pair: String = [char::from(first), char::from(second)].iter().collect();
            let answer = should_extract_obs_lines(&pair, false, false);
            if answer != (first == b'-' && !REFUSED_SECOND_BYTES.contains(&second)) {
                wrong.push(::std::format!("{pair:?} -> {answer}"));
            }
        }
    }
    ::std::assert!(wrong.is_empty(), "of 16512 ASCII slices, {}", shown(&wrong));
    ''',
    'either_preceding_flag_refuses_every_slice': r'''
    let slices = ["-", "-5", "-22", "-x300e", "-2de", "-d", "-\u{e9}", "-\u{0}", "-l", "--", "", "5", "x"];
    ::std::assert_eq!(answers(&slices),
        [true, true, true, true, true, true, true, true, false, false, false, false, false],
        "answers for {slices:?} with flags (false, false)");
    expect_all(&slices, true, false, false, "long flag set");
    expect_all(&slices, false, true, false, "short flag set");
    expect_all(&slices, true, true, false, "both flags set");
    ''',
    'only_the_byte_after_the_dash_decides': r'''
    let tails = ["", "5", "100", "x", "l", "-", "\u{e9}", " ", "abClnt", "\u{0}"];
    let refused = differing(&joined(&["-a", "-b", "-C", "-l", "-n", "-t", "--"], &tails), false, false, false);
    let accepted = differing(&joined(&["-5", "-0", "-x", "-d", "-e", "-A", "-c", "-\u{e9}", "- ", "-\t"], &tails),
        false, false, true);
    ::std::assert!(refused.is_empty(), "slices with a refused second byte: {}", shown(&refused));
    ::std::assert!(accepted.is_empty(), "slices with any other second byte: {}", shown(&accepted));
    ''',
    'refused_letters_are_case_sensitive': r'''
    let slices = ["-a", "-A", "-b", "-B", "-c", "-C", "-l", "-L", "-n", "-N", "-t", "-T",
                  "-a5", "-A5", "-c5", "-C5", "-tl", "-Tl"];
    ::std::assert_eq!(answers(&slices),
        [false, true, false, true, true, false, false, true, false, true, false, true,
         false, true, true, false, false, true],
        "answers for {slices:?}");
    ''',
    'slices_not_starting_with_an_ascii_dash_are_refused': r'''
    expect_all(&["", " -5", "\t-5", "\n-5", "+5", "5-", "x-5", "\u{2010}5", "\u{2011}5", "\u{2012}5",
                 "\u{2013}5", "\u{2014}5", "\u{2212}5", "\u{fe63}5", "\u{ff0d}5", "\u{ad}-5", "\u{feff}-5",
                 "\u{0}-5"],
        false, false, false, "no leading ASCII dash");
    ''',
    'non_ascii_characters_after_the_dash_are_accepted': r'''
    expect_all(&["-\u{e9}", "-\u{e9}5", "-\u{df}", "-\u{2014}", "-\u{2212}5", "-\u{ff41}", "-\u{ff4c}",
                 "-\u{ff4e}", "-\u{65e5}\u{672c}", "-\u{10ffff}", "-\u{80}", "-\u{2010}l"],
        false, false, true, "non-ASCII character after the dash");
    ''',
    'long_slices_are_decided_by_their_first_two_bytes': r'''
    let digits = "9".repeat(100_000);
    let slices = [
        ::std::format!("-{digits}"),
        ::std::format!("-l{digits}"),
        ::std::format!("--{digits}"),
        ::std::format!("{digits}-"),
        ::std::format!("-x{}", "-".repeat(100_000)),
        ::std::format!("-{}", "\u{e9}".repeat(50_000)),
        ::std::format!("-t{}", "\u{e9}".repeat(50_000)),
    ];
    let got: Vec<bool> = slices.iter().map(|slice| should_extract_obs_lines(slice, false, false)).collect();
    let heads: Vec<String> = slices.iter().map(|slice| slice.chars().take(3).collect()).collect();
    ::std::assert_eq!(got, [true, false, false, false, true, true, false],
        "answers for slices of about 100000 bytes starting {heads:?}");
    ''',
    'control_characters_after_the_dash_are_accepted': r'''
    let slices = ["-\u{0}", "-\u{0}l", "-\n", "-\t5", "-\r", "-\u{7f}", "-\u{1b}[", "- 5", "\u{0}-5", "\n-5"];
    ::std::assert_eq!(answers(&slices), [true, true, true, true, true, true, true, true, false, false],
        "answers for {slices:?}");
    ''',
}
