"""Supplemental cases for uu_split::filter_args."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/split.rs'
START = 3416
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::os::unix::ffi::OsStrExt;

/// The state filter_args threads through the arguments of one command line.
struct Scan {
    obs_lines: Option<String>,
    long: bool,
    short: bool,
}

impl Scan {
    fn new(obs_lines: Option<&str>, long: bool, short: bool) -> Self {
        Self { obs_lines: obs_lines.map(String::from), long, short }
    }

    fn step(&mut self, argument: &OsStr) -> Option<OsString> {
        filter_args(argument.to_os_string(), &mut self.obs_lines, &mut self.long, &mut self.short)
    }

    /// (obs_lines, long flag, short flag)
    fn state(&self) -> (Option<String>, bool, bool) {
        (self.obs_lines.clone(), self.long, self.short)
    }
}

fn os(items: &[&str]) -> Vec<OsString> {
    items.iter().map(|item| OsString::from(*item)).collect()
}

/// The arguments kept from a fresh state, as handle_obsolete collects them, and the final state.
fn filtered(arguments: &[&OsStr]) -> (Vec<OsString>, (Option<String>, bool, bool)) {
    let mut scan = Scan::new(None, false, false);
    let kept: Vec<OsString> = arguments.iter().filter_map(|argument| scan.step(argument)).collect();
    (kept, scan.state())
}

fn expect_filtered(arguments: &[&str], kept: &[&str], obs_lines: Option<&str>) {
    let arguments: Vec<&OsStr> = arguments.iter().map(|argument| OsStr::new(*argument)).collect();
    ::std::assert_eq!(filtered(&arguments), (os(kept), (obs_lines.map(String::from), false, false)),
        "{arguments:?}: (kept arguments, (obs_lines, long flag, short flag))");
}

/// Each argument with what filter_args returned for it and the state after it.
fn stepped(scan: &mut Scan, arguments: &[&str]) -> Vec<(String, Option<OsString>, (Option<String>, bool, bool))> {
    arguments
        .iter()
        .map(|argument| {
            let kept = scan.step(OsStr::new(argument));
            (argument.to_string(), kept, scan.state())
        })
        .collect()
}

fn row(argument: &str, kept: Option<&str>, obs_lines: Option<&str>, long: bool, short: bool)
    -> (String, Option<OsString>, (Option<String>, bool, bool)) {
    (argument.to_string(), kept.map(OsString::from), (obs_lines.map(String::from), long, short))
}
'''
CASES = {
    'obsolete_count_spellings_documented_for_split': r'''
    expect_filtered(&["split", "-22", "file"], &["split", "file"], Some("22"));
    expect_filtered(&["split", "-2de", "file"], &["split", "-de", "file"], Some("2"));
    expect_filtered(&["split", "-x300e", "file"], &["split", "-xe", "file"], Some("300"));
    expect_filtered(&["split", "-x300e", "-22", "file"], &["split", "-xe", "file"], Some("22"));
    ''',
    'values_after_short_options_taking_one_are_kept': r'''
    for option in ["-b", "-C", "-l", "-n", "-a", "-t"] {
        let mut scan = Scan::new(None, false, false);
        let seen = stepped(&mut scan, &[option, "-5", "-7", "file"]);
        ::std::assert_eq!(seen, [
            row(option, Some(option), None, false, true),
            row("-5", Some("-5"), None, false, false),
            row("-7", None, Some("7"), false, false),
            row("file", Some("file"), Some("7"), false, false),
        ], "{option} -5 -7 file: (argument, kept, (obs_lines, long, short) after it)");
    }
    ''',
    'values_after_long_options_taking_one_are_kept': r'''
    for option in ["--bytes", "--line-bytes", "--lines", "--additional-suffix", "--filter", "--number",
                   "--suffix-length", "--separator"] {
        let mut scan = Scan::new(None, false, false);
        let seen = stepped(&mut scan, &[option, "-5", "-7", "file"]);
        ::std::assert_eq!(seen, [
            row(option, Some(option), None, true, false),
            row("-5", Some("-5"), None, false, false),
            row("-7", None, Some("7"), false, false),
            row("file", Some("file"), Some("7"), false, false),
        ], "{option} -5 -7 file: (argument, kept, (obs_lines, long, short) after it)");
    }
    ''',
    'attached_values_leave_the_next_argument_unprotected': r'''
    expect_filtered(&["-l5", "-7"], &["-l5"], Some("7"));
    expect_filtered(&["--lines=5", "-7"], &["--lines=5"], Some("7"));
    expect_filtered(&["-b1k", "-3"], &["-b1k"], Some("3"));
    expect_filtered(&["-t,", "-2"], &["-t,"], Some("2"));
    expect_filtered(&["-n2", "-4"], &["-n2"], Some("4"));
    expect_filtered(&["-a3", "-6"], &["-a3"], Some("6"));
    expect_filtered(&["--filter=-1", "-9"], &["--filter=-1"], Some("9"));
    ''',
    'unlisted_or_abbreviated_long_options_leave_the_next_argument_unprotected': r'''
    expect_filtered(&["--lin", "-5"], &["--lin"], Some("5"));
    expect_filtered(&["--byte", "-6"], &["--byte"], Some("6"));
    expect_filtered(&["--suffix", "-2"], &["--suffix"], Some("2"));
    expect_filtered(&["--sep", "-1"], &["--sep"], Some("1"));
    expect_filtered(&["--io-blksize", "-8"], &["--io-blksize"], Some("8"));
    ''',
    'non_utf8_arguments_pass_through_without_changing_the_state': r'''
    let mut scan = Scan::new(Some("4"), true, false);
    let first = scan.step(OsStr::from_bytes(b"-\xff5"));
    ::std::assert_eq!((first, scan.state()),
        (Some(OsStr::from_bytes(b"-\xff5").to_os_string()), (Some("4".to_string()), true, false)),
        "b\"-\\xff5\" after a long option: (kept, (obs_lines, long, short))");
    let mut scan = Scan::new(None, false, true);
    let second = scan.step(OsStr::from_bytes(b"-5\xff"));
    ::std::assert_eq!((second, scan.state()), (Some(OsStr::from_bytes(b"-5\xff").to_os_string()), (None, false, true)),
        "b\"-5\\xff\" after a short option: (kept, (obs_lines, long, short))");
    ::std::assert_eq!(stepped(&mut scan, &["-9", "-8"]),
        [row("-9", Some("-9"), None, false, false), row("-8", None, Some("8"), false, false)],
        "-9 -8 after the non-UTF-8 argument: (argument, kept, (obs_lines, long, short) after it)");
    let line = [OsStr::new("split"), OsStr::new("-l"), OsStr::from_bytes(b"\xff"), OsStr::new("-5"),
                OsStr::from_bytes(b"in\xfe"), OsStr::new("-6")];
    ::std::assert_eq!(filtered(&line),
        (::std::vec![OsString::from("split"), OsString::from("-l"), OsStr::from_bytes(b"\xff").to_os_string(),
                     OsString::from("-5"), OsStr::from_bytes(b"in\xfe").to_os_string()],
         (Some("6".to_string()), false, false)),
        "split -l <0xff> -5 <in 0xfe> -6: (kept arguments, (obs_lines, long, short))");
    ''',
    'the_last_count_wins_and_every_count_is_removed': r'''
    expect_filtered(&["-5", "file", "-6", "-7x", "prefix"], &["file", "-x", "prefix"], Some("7"));
    expect_filtered(&["-1", "-2", "-3"], &[], Some("3"));
    expect_filtered(&["-12", "-de", "-0"], &["-de"], Some("0"));
    ''',
    'arguments_without_counts_are_returned_unchanged': r'''
    let arguments = ["--verbose", "file", "", "-", "--", "-e", "-d", "--numeric-suffixes=3", "-x", "prefix", "100",
                     "-\u{e9}", "--lines=-5"];
    expect_filtered(&arguments, &arguments, None);
    ''',
    'flags_follow_only_the_latest_argument': r'''
    let mut scan = Scan::new(None, false, false);
    let seen = stepped(&mut scan, &["-l", "--lines", "-x", "--filter", "file", "-t", "-3", "-3", "--number", "--",
                                    "-4"]);
    ::std::assert_eq!(seen, [
        row("-l", Some("-l"), None, false, true),
        row("--lines", Some("--lines"), None, true, false),
        row("-x", Some("-x"), None, false, false),
        row("--filter", Some("--filter"), None, true, false),
        row("file", Some("file"), None, false, false),
        row("-t", Some("-t"), None, false, true),
        row("-3", Some("-3"), None, false, false),
        row("-3", None, Some("3"), false, false),
        row("--number", Some("--number"), Some("3"), true, false),
        row("--", Some("--"), Some("3"), false, false),
        row("-4", None, Some("4"), false, false),
    ], "(argument, kept, (obs_lines, long, short) after it)");
    ''',
    'counts_inside_option_clusters_are_split_out': r'''
    expect_filtered(&["-de100"], &["-de"], Some("100"));
    expect_filtered(&["-100de"], &["-de"], Some("100"));
    expect_filtered(&["-\u{e9}5"], &["-\u{e9}"], Some("5"));
    expect_filtered(&["-1a2"], &["-a2"], Some("1"));
    expect_filtered(&["-e0"], &["-e"], Some("0"));
    ''',
}
