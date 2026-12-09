"""Supplemental cases for uu_split::handle_preceding_options."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 7203
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// Every starting (long, short) state.
const STATES: [(bool, bool); 4] = [(false, false), (false, true), (true, false), (true, true)];

/// The (long, short) flags after one call that starts from `state`.
fn flags_after(slice: &str, state: (bool, bool)) -> (bool, bool) {
    let (mut long, mut short) = state;
    handle_preceding_options(slice, &mut long, &mut short);
    (long, short)
}

/// Runs every slice from every starting state; all must end with `expected`.
fn expect_flags(slices: &[&str], expected: (bool, bool)) {
    let results: Vec<(&str, (bool, bool), (bool, bool))> = slices
        .iter()
        .flat_map(|slice| STATES.iter().map(move |state| (*slice, *state, flags_after(slice, *state))))
        .collect();
    let wrong: Vec<&(&str, (bool, bool), (bool, bool))> =
        results.iter().filter(|(_, _, got)| *got != expected).collect();
    ::std::assert!(wrong.is_empty(),
        "expected (long, short) = {expected:?} after each of {} calls; (slice, starting state, result) differing: {wrong:?}",
        results.len());
}
'''
CASES = {
    'every_long_option_taking_a_value_sets_only_the_long_flag': r'''
    expect_flags(&["--bytes", "--line-bytes", "--lines", "--additional-suffix", "--filter", "--number",
                   "--suffix-length", "--separator"], (true, false));
    ''',
    'every_short_option_taking_a_value_sets_only_the_short_flag': r'''
    expect_flags(&["-b", "-C", "-l", "-n", "-a", "-t"], (false, true));
    ''',
    'other_long_options_clear_both_flags': r'''
    expect_flags(&["--elide-empty-files", "--numeric-suffixes", "--hex-suffixes", "--io-blksize", "---io-blksize",
                   "--help", "--version", "--", "--="], (false, false));
    ''',
    'abbreviated_or_extended_long_options_clear_both_flags': r'''
    expect_flags(&["--byte", "--b", "--line", "--line-byte", "--lin", "--l", "--num", "--numb", "--sep",
                   "--filt", "--suffix", "--suffix-len", "--additional", "--add", "--bytesx", "--lines-"],
        (false, false));
    ''',
    'long_options_with_attached_values_clear_both_flags': r'''
    expect_flags(&["--bytes=10", "--line-bytes=1k", "--number=", "--number=2", "--separator=x", "--separator==",
                   "--filter=cat", "--suffix-length=3", "--additional-suffix=.txt", "--lines=-5"], (false, false));
    ''',
    'option_names_are_case_sensitive': r'''
    expect_flags(&["--BYTES", "--Lines", "--NUMBER", "--Filter", "--Separator", "-B", "-c", "-L", "-N", "-A", "-T"],
        (false, false));
    ''',
    'short_options_with_attached_values_or_in_clusters_clear_both_flags': r'''
    expect_flags(&["-b10", "-l5", "-n2", "-t,", "-a3", "-C1k", "-bl", "-lb", "-ab", "-tt", "-ll", "-el", "-dl",
                   "-l-"], (false, false));
    ''',
    'whitespace_extra_dashes_and_lookalikes_are_not_trimmed': r'''
    expect_flags(&[" -b", "-b ", "-l\n", "\t--lines", "--lines ", "---lines", "---b", "-- lines", "\u{2014}bytes",
                   "\u{2212}l", "-\u{ff4c}", "--byt\u{e9}s", "--lines\u{0}", "-l\u{0}", "\u{2010}\u{2010}lines"],
        (false, false));
    ''',
    'bare_words_lone_dashes_and_counts_clear_both_flags': r'''
    expect_flags(&["", "-", "b", "l", "t", "bytes", "lines", "input", "100", "-5", "-22", "-e", "-x", "-\u{e9}"],
        (false, false));
    ''',
    'a_sequence_of_arguments_tracks_only_the_latest_one': r'''
    let steps = [
        ("-l", (false, true)), ("-5", (false, false)), ("--bytes", (true, false)), ("-3", (false, false)),
        ("--separator", (true, false)), ("-t", (false, true)), ("--lines", (true, false)), ("--lines", (true, false)),
        ("-b", (false, true)), ("-b", (false, true)), ("x", (false, false)), ("--filter", (true, false)),
        ("--filter=cat", (false, false)),
    ];
    let (mut long, mut short) = (false, false);
    let mut seen = Vec::new();
    for (slice, _) in steps {
        handle_preceding_options(slice, &mut long, &mut short);
        seen.push((slice, (long, short)));
    }
    ::std::assert_eq!(seen, steps, "(argument, (long, short) after it) along one sequence of calls");
    ''',
}
