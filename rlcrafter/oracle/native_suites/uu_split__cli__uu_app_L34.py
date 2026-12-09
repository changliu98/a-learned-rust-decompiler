"""Supplemental cases for uu_split::cli::uu_app."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/cli.rs'
START = 1129
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::clap::builder::StyledStr;
use ::clap::error::ErrorKind;
use ::clap::{Arg, ArgMatches, ColorChoice, Command, Error as ClapError};
use ::std::any::TypeId;
use ::std::ffi::{OsStr, OsString};
use ::std::os::unix::ffi::OsStrExt;

/// Every argument `uu_app` defines, in definition order.
const IDS: [&str; 17] = [
    "bytes", "line-bytes", "lines", "number", "additional-suffix", "filter", "elide-empty-files", "-d",
    "numeric-suffixes", "-x", "hex-suffixes", "suffix-length", "verbose", "separator", "-io-blksize", "input", "prefix",
];

/// The entries of `split` with no arguments: the arguments that have defaults, in definition order.
const DEFAULTS: [(&str, &str); 8] = [
    ("lines", r#"DefaultValue["1000"]"#),
    ("additional-suffix", r#"DefaultValue[""]"#),
    ("elide-empty-files", r#"DefaultValue["false"]"#),
    ("-d", r#"DefaultValue["false"]"#),
    ("-x", r#"DefaultValue["false"]"#),
    ("verbose", r#"DefaultValue["false"]"#),
    ("input", r#"DefaultValue["-"]"#),
    ("prefix", r#"DefaultValue["x"]"#),
];

const VERSION: &str = "split (uutils coreutils) 0.12.0\n";

/// Each argument's help before the split catalog is loaded: its message id.
const HELP_IDS: [(&str, Option<&str>); 17] = [
    ("bytes", Some("split-help-bytes")),
    ("line-bytes", Some("split-help-line-bytes")),
    ("lines", Some("split-help-lines")),
    ("number", Some("split-help-number")),
    ("additional-suffix", Some("split-help-additional-suffix")),
    ("filter", Some("split-help-filter")),
    ("elide-empty-files", Some("split-help-elide-empty-files")),
    ("-d", Some("split-help-numeric-suffixes-short")),
    ("numeric-suffixes", Some("split-help-numeric-suffixes")),
    ("-x", Some("split-help-hex-suffixes-short")),
    ("hex-suffixes", Some("split-help-hex-suffixes")),
    ("suffix-length", Some("split-help-suffix-length")),
    ("verbose", Some("split-help-verbose")),
    ("separator", Some("split-help-separator")),
    ("-io-blksize", None),
    ("input", None),
    ("prefix", None),
];

/// Each argument's help from the English split catalog.
const HELP_TEXTS: [(&str, Option<&str>); 17] = [
    ("bytes", Some("put SIZE bytes per output file")),
    ("line-bytes", Some("put at most SIZE bytes of lines per output file")),
    ("lines", Some("put NUMBER lines/records per output file")),
    ("number", Some("generate CHUNKS output files; see explanation below")),
    ("additional-suffix", Some("additional SUFFIX to append to output file names")),
    ("filter", Some("write to shell COMMAND; file name is $FILE (Currently not implemented for Windows)")),
    ("elide-empty-files", Some("do not generate empty output files with '-n'")),
    ("-d", Some("use numeric suffixes starting at 0, not alphabetic")),
    ("numeric-suffixes", Some("same as -d, but allow setting the start value")),
    ("-x", Some("use hex suffixes starting at 0, not alphabetic")),
    ("hex-suffixes", Some("same as -x, but allow setting the start value")),
    ("suffix-length", Some("generate suffixes of length N (default 2)")),
    ("verbose", Some("print a diagnostic just before each output file is opened")),
    ("separator", Some("use SEP instead of newline as the record separator; '\\\\0' (zero) specifies the NUL character")),
    ("-io-blksize", None),
    ("input", None),
    ("prefix", None),
];

const LOCALIZED_AFTER_HELP: [&str; 14] = [
    "Output fixed-size pieces of INPUT to PREFIXaa, PREFIXab, ...; default size is 1000, and default PREFIX is 'x'. With no INPUT, or when INPUT is -, read standard input.",
    "",
    "The SIZE argument is an integer and optional unit (example: 10K is 10*1024).",
    "Units are K,M,G,T,P,E,Z,Y,R,Q (powers of 1024) or KB,MB,... (powers of 1000).",
    "Binary prefixes can be used, too: KiB=K, MiB=M, and so on.",
    "",
    "CHUNKS may be:",
    "",
    "  - N split into N files based on size of input",
    "  - K/N output Kth of N to stdout",
    "  - l/N split into N files without splitting lines/records",
    "  - l/K/N output Kth of N to stdout without splitting lines/records",
    "  - r/N like 'l' but use round robin distribution",
    "  - r/K/N likewise but only output Kth of N to stdout",
];

const SHORT_HELP_100: [&str; 28] = [
    "split-about",
    "",
    "Usage: split-usage",
    "",
    "Arguments:",
    "  [input]   [default: -]",
    "  [prefix]  [default: x]",
    "",
    "Options:",
    "  -b, --bytes <SIZE>                split-help-bytes",
    "  -C, --line-bytes <SIZE>           split-help-line-bytes",
    "  -l, --lines <NUMBER>              split-help-lines [default: 1000]",
    "  -n, --number <CHUNKS>             split-help-number",
    "      --additional-suffix <SUFFIX>  split-help-additional-suffix [default: \"\"]",
    "      --filter <COMMAND>            split-help-filter",
    "  -e, --elide-empty-files           split-help-elide-empty-files",
    "  -d                                split-help-numeric-suffixes-short",
    "      --numeric-suffixes[=<FROM>]   split-help-numeric-suffixes",
    "  -x                                split-help-hex-suffixes-short",
    "      --hex-suffixes[=<FROM>]       split-help-hex-suffixes",
    "  -a, --suffix-length <N>           split-help-suffix-length",
    "      --verbose                     split-help-verbose",
    "  -t, --separator <SEP>             split-help-separator",
    "  -h, --help                        Print help",
    "  -V, --version                     Print version",
    "",
    "split-after-help",
    "",
];
const LONG_HELP_100: [&str; 66] = [
    "split-about",
    "",
    "Usage: split-usage",
    "",
    "Arguments:",
    "  [input]",
    "          [default: -]",
    "",
    "  [prefix]",
    "          [default: x]",
    "",
    "Options:",
    "  -b, --bytes <SIZE>",
    "          split-help-bytes",
    "",
    "  -C, --line-bytes <SIZE>",
    "          split-help-line-bytes",
    "",
    "  -l, --lines <NUMBER>",
    "          split-help-lines",
    "          ",
    "          [default: 1000]",
    "",
    "  -n, --number <CHUNKS>",
    "          split-help-number",
    "",
    "      --additional-suffix <SUFFIX>",
    "          split-help-additional-suffix",
    "          ",
    "          [default: \"\"]",
    "",
    "      --filter <COMMAND>",
    "          split-help-filter",
    "",
    "  -e, --elide-empty-files",
    "          split-help-elide-empty-files",
    "",
    "  -d",
    "          split-help-numeric-suffixes-short",
    "",
    "      --numeric-suffixes[=<FROM>]",
    "          split-help-numeric-suffixes",
    "",
    "  -x",
    "          split-help-hex-suffixes-short",
    "",
    "      --hex-suffixes[=<FROM>]",
    "          split-help-hex-suffixes",
    "",
    "  -a, --suffix-length <N>",
    "          split-help-suffix-length",
    "",
    "      --verbose",
    "          split-help-verbose",
    "",
    "  -t, --separator <SEP>",
    "          split-help-separator",
    "",
    "  -h, --help",
    "          Print help",
    "",
    "  -V, --version",
    "          Print version",
    "",
    "split-after-help",
    "",
];
const SHORT_HELP_40: [&str; 46] = [
    "split-about",
    "",
    "Usage: split-usage",
    "",
    "Arguments:",
    "  [input]   [default: -]",
    "  [prefix]  [default: x]",
    "",
    "Options:",
    "  -b, --bytes <SIZE>",
    "          split-help-bytes",
    "  -C, --line-bytes <SIZE>",
    "          split-help-line-bytes",
    "  -l, --lines <NUMBER>",
    "          split-help-lines [default:",
    "          1000]",
    "  -n, --number <CHUNKS>",
    "          split-help-number",
    "      --additional-suffix <SUFFIX>",
    "          split-help-additional-suffix",
    "          [default: \"\"]",
    "      --filter <COMMAND>",
    "          split-help-filter",
    "  -e, --elide-empty-files",
    "          split-help-elide-empty-files",
    "  -d",
    "          split-help-numeric-suffixes-short",
    "      --numeric-suffixes[=<FROM>]",
    "          split-help-numeric-suffixes",
    "  -x",
    "          split-help-hex-suffixes-short",
    "      --hex-suffixes[=<FROM>]",
    "          split-help-hex-suffixes",
    "  -a, --suffix-length <N>",
    "          split-help-suffix-length",
    "      --verbose",
    "          split-help-verbose",
    "  -t, --separator <SEP>",
    "          split-help-separator",
    "  -h, --help",
    "          Print help",
    "  -V, --version",
    "          Print version",
    "",
    "split-after-help",
    "",
];
const LOCALIZED_HELP_80: [&str; 61] = [
    "Create output files containing consecutive or interleaved sections of input",
    "",
    "Usage: split [OPTION]... [INPUT [PREFIX]]",
    "",
    "Arguments:",
    "  [input]   [default: -]",
    "  [prefix]  [default: x]",
    "",
    "Options:",
    "  -b, --bytes <SIZE>",
    "          put SIZE bytes per output file",
    "  -C, --line-bytes <SIZE>",
    "          put at most SIZE bytes of lines per output file",
    "  -l, --lines <NUMBER>",
    "          put NUMBER lines/records per output file [default: 1000]",
    "  -n, --number <CHUNKS>",
    "          generate CHUNKS output files; see explanation below",
    "      --additional-suffix <SUFFIX>",
    "          additional SUFFIX to append to output file names [default: \"\"]",
    "      --filter <COMMAND>",
    "          write to shell COMMAND; file name is $FILE (Currently not implemented",
    "          for Windows)",
    "  -e, --elide-empty-files",
    "          do not generate empty output files with '-n'",
    "  -d",
    "          use numeric suffixes starting at 0, not alphabetic",
    "      --numeric-suffixes[=<FROM>]",
    "          same as -d, but allow setting the start value",
    "  -x",
    "          use hex suffixes starting at 0, not alphabetic",
    "      --hex-suffixes[=<FROM>]",
    "          same as -x, but allow setting the start value",
    "  -a, --suffix-length <N>",
    "          generate suffixes of length N (default 2)",
    "      --verbose",
    "          print a diagnostic just before each output file is opened",
    "  -t, --separator <SEP>",
    "          use SEP instead of newline as the record separator; '\\\\0' (zero)",
    "          specifies the NUL character",
    "  -h, --help",
    "          Print help",
    "  -V, --version",
    "          Print version",
    "",
    "Output fixed-size pieces of INPUT to PREFIXaa, PREFIXab, ...; default size is",
    "1000, and default PREFIX is 'x'. With no INPUT, or when INPUT is -, read",
    "standard input.",
    "",
    "The SIZE argument is an integer and optional unit (example: 10K is 10*1024).",
    "Units are K,M,G,T,P,E,Z,Y,R,Q (powers of 1024) or KB,MB,... (powers of 1000).",
    "Binary prefixes can be used, too: KiB=K, MiB=M, and so on.",
    "",
    "CHUNKS may be:",
    "",
    "  - N split into N files based on size of input",
    "  - K/N output Kth of N to stdout",
    "  - l/N split into N files without splitting lines/records",
    "  - l/K/N output Kth of N to stdout without splitting lines/records",
    "  - r/N like 'l' but use round robin distribution",
    "  - r/K/N likewise but only output Kth of N to stdout",
    "",
];

const DEFINED: [&str; 17] = [
    r#"bytes short=Some('b') long=Some("bytes") aliases=None value_names=Some(["SIZE"]) defaults=[] action=Set num_args=None hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=0"#,
    r#"line-bytes short=Some('C') long=Some("line-bytes") aliases=None value_names=Some(["SIZE"]) defaults=[] action=Set num_args=None hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=1"#,
    r#"lines short=Some('l') long=Some("lines") aliases=None value_names=Some(["NUMBER"]) defaults=["1000"] action=Set num_args=None hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=2"#,
    r#"number short=Some('n') long=Some("number") aliases=None value_names=Some(["CHUNKS"]) defaults=[] action=Set num_args=None hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=3"#,
    r#"additional-suffix short=None long=Some("additional-suffix") aliases=None value_names=Some(["SUFFIX"]) defaults=[""] action=Set num_args=None hint=Unknown type=OsString hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=4"#,
    r#"filter short=None long=Some("filter") aliases=None value_names=Some(["COMMAND"]) defaults=[] action=Set num_args=None hint=CommandName type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=5"#,
    r#"elide-empty-files short=Some('e') long=Some("elide-empty-files") aliases=None value_names=None defaults=[] action=SetTrue num_args=None hint=Unknown type=String hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=6"#,
    r#"-d short=Some('d') long=None aliases=None value_names=None defaults=[] action=SetTrue num_args=None hint=Unknown type=String hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=7"#,
    r#"numeric-suffixes short=None long=Some("numeric-suffixes") aliases=None value_names=Some(["FROM"]) defaults=[] action=Set num_args=Some(0..=1) hint=Unknown type=String hyphen_values=false require_equals=true hidden=false positional=false required=false index=None order=8"#,
    r#"-x short=Some('x') long=None aliases=None value_names=None defaults=[] action=SetTrue num_args=None hint=Unknown type=String hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=9"#,
    r#"hex-suffixes short=None long=Some("hex-suffixes") aliases=None value_names=Some(["FROM"]) defaults=[] action=Set num_args=Some(0..=1) hint=Unknown type=String hyphen_values=false require_equals=true hidden=false positional=false required=false index=None order=10"#,
    r#"suffix-length short=Some('a') long=Some("suffix-length") aliases=None value_names=Some(["N"]) defaults=[] action=Set num_args=None hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=11"#,
    r#"verbose short=None long=Some("verbose") aliases=None value_names=None defaults=[] action=SetTrue num_args=None hint=Unknown type=String hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=12"#,
    r#"separator short=Some('t') long=Some("separator") aliases=None value_names=Some(["SEP"]) defaults=[] action=Append num_args=None hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=13"#,
    r#"-io-blksize short=None long=Some("io-blksize") aliases=Some(["-io-blksize"]) value_names=None defaults=[] action=Set num_args=None hint=Unknown type=String hyphen_values=false require_equals=false hidden=true positional=false required=false index=None order=14"#,
    r#"input short=None long=None aliases=None value_names=None defaults=["-"] action=Set num_args=None hint=FilePath type=OsString hyphen_values=false require_equals=false hidden=false positional=true required=false index=None order=999"#,
    r#"prefix short=None long=None aliases=None value_names=None defaults=["x"] action=Set num_args=None hint=Unknown type=OsString hyphen_values=false require_equals=false hidden=false positional=true required=false index=None order=999"#,
];
const BUILT: [&str; 19] = [
    r#"bytes short=Some('b') long=Some("bytes") aliases=None value_names=Some(["SIZE"]) defaults=[] action=Set num_args=Some(1) hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=0"#,
    r#"line-bytes short=Some('C') long=Some("line-bytes") aliases=None value_names=Some(["SIZE"]) defaults=[] action=Set num_args=Some(1) hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=1"#,
    r#"lines short=Some('l') long=Some("lines") aliases=None value_names=Some(["NUMBER"]) defaults=["1000"] action=Set num_args=Some(1) hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=2"#,
    r#"number short=Some('n') long=Some("number") aliases=None value_names=Some(["CHUNKS"]) defaults=[] action=Set num_args=Some(1) hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=3"#,
    r#"additional-suffix short=None long=Some("additional-suffix") aliases=None value_names=Some(["SUFFIX"]) defaults=[""] action=Set num_args=Some(1) hint=Unknown type=OsString hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=4"#,
    r#"filter short=None long=Some("filter") aliases=None value_names=Some(["COMMAND"]) defaults=[] action=Set num_args=Some(1) hint=CommandName type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=5"#,
    r#"elide-empty-files short=Some('e') long=Some("elide-empty-files") aliases=None value_names=None defaults=["false"] action=SetTrue num_args=Some(0) hint=Unknown type=bool hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=6"#,
    r#"-d short=Some('d') long=None aliases=None value_names=None defaults=["false"] action=SetTrue num_args=Some(0) hint=Unknown type=bool hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=7"#,
    r#"numeric-suffixes short=None long=Some("numeric-suffixes") aliases=None value_names=Some(["FROM"]) defaults=[] action=Set num_args=Some(0..=1) hint=Unknown type=String hyphen_values=false require_equals=true hidden=false positional=false required=false index=None order=8"#,
    r#"-x short=Some('x') long=None aliases=None value_names=None defaults=["false"] action=SetTrue num_args=Some(0) hint=Unknown type=bool hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=9"#,
    r#"hex-suffixes short=None long=Some("hex-suffixes") aliases=None value_names=Some(["FROM"]) defaults=[] action=Set num_args=Some(0..=1) hint=Unknown type=String hyphen_values=false require_equals=true hidden=false positional=false required=false index=None order=10"#,
    r#"suffix-length short=Some('a') long=Some("suffix-length") aliases=None value_names=Some(["N"]) defaults=[] action=Set num_args=Some(1) hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=11"#,
    r#"verbose short=None long=Some("verbose") aliases=None value_names=None defaults=["false"] action=SetTrue num_args=Some(0) hint=Unknown type=bool hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=12"#,
    r#"separator short=Some('t') long=Some("separator") aliases=None value_names=Some(["SEP"]) defaults=[] action=Append num_args=Some(1) hint=Unknown type=String hyphen_values=true require_equals=false hidden=false positional=false required=false index=None order=13"#,
    r#"-io-blksize short=None long=Some("io-blksize") aliases=Some(["-io-blksize"]) value_names=None defaults=[] action=Set num_args=Some(1) hint=Unknown type=String hyphen_values=false require_equals=false hidden=true positional=false required=false index=None order=14"#,
    r#"input short=None long=None aliases=None value_names=None defaults=["-"] action=Set num_args=Some(1) hint=FilePath type=OsString hyphen_values=false require_equals=false hidden=false positional=true required=false index=Some(1) order=999"#,
    r#"prefix short=None long=None aliases=None value_names=None defaults=["x"] action=Set num_args=Some(1) hint=Unknown type=OsString hyphen_values=false require_equals=false hidden=false positional=true required=false index=Some(2) order=999"#,
    r#"help short=Some('h') long=Some("help") aliases=None value_names=None defaults=[] action=Help num_args=Some(0) hint=Unknown type=String hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=999"#,
    r#"version short=Some('V') long=Some("version") aliases=None value_names=None defaults=[] action=Version num_args=Some(0) hint=Unknown type=String hyphen_values=false require_equals=false hidden=false positional=false required=false index=None order=999"#,
];

fn joined(lines: &[&str]) -> String {
    lines.join("\n")
}

/// `split` followed by `items` as raw bytes.
fn argv(items: &[&[u8]]) -> Vec<OsString> {
    let mut args = ::std::vec![OsString::from("split")];
    args.extend(items.iter().map(|item| OsStr::from_bytes(item).to_os_string()));
    args
}

fn command_line(items: &[&[u8]]) -> String {
    ::std::format!("{:?}", argv(items))
}

fn parse(items: &[&[u8]]) -> Result<ArgMatches, ClapError> {
    uu_app().try_get_matches_from(argv(items))
}

/// Each present argument as `id=Source[raw values]`, in definition order.
fn summary(matches: &ArgMatches) -> String {
    let mut parts = Vec::new();
    for id in IDS {
        if let Some(source) = matches.value_source(id) {
            let values: Vec<&OsStr> = matches.get_raw(id).map(Iterator::collect).unwrap_or_default();
            parts.push(::std::format!("{id}={source:?}{values:?}"));
        }
    }
    parts.join(" ")
}

/// The summary of `split` with no arguments, with the entries in `changes` in place of the defaults.
fn expected(changes: &[(&str, &str)]) -> String {
    let mut parts = Vec::new();
    for id in IDS {
        if let Some((_, entry)) = changes.iter().chain(&DEFAULTS).find(|(name, _)| *name == id) {
            parts.push(::std::format!("{id}={entry}"));
        }
    }
    parts.join(" ")
}

fn expect_parse(items: &[&[u8]], changes: &[(&str, &str)]) {
    let result = parse(items);
    let label = command_line(items);
    match result {
        Ok(matches) => ::std::assert_eq!(summary(&matches), expected(changes), "{label}: matches"),
        Err(error) => ::std::panic!("{label}: error {:?}: {error}", error.kind()),
    }
}

fn usage_error(message: &str) -> String {
    ::std::format!("error: {message}\n\nUsage: split-usage\n\nFor more information, try '--help'.\n")
}

fn value_error(message: &str) -> String {
    ::std::format!("error: {message}\n\nFor more information, try '--help'.\n")
}

fn check_error(result: Result<ArgMatches, ClapError>, label: &str, kind: ErrorKind, exit_code: i32, text: &str) {
    let error = match result {
        Ok(matches) => ::std::panic!("{label}: parsed as {}", summary(&matches)),
        Err(error) => error,
    };
    ::std::assert_eq!(error.kind(), kind, "{label}: error kind");
    ::std::assert_eq!(error.exit_code(), exit_code, "{label}: exit code");
    assert_text(&error.to_string(), text, &::std::format!("{label}: error text"));
}

fn expect_error(items: &[&[u8]], kind: ErrorKind, text: &str) {
    let result = parse(items);
    check_error(result, &command_line(items), kind, 2, text);
}

/// Help and version requests at a 100-column help width.
fn expect_display(items: &[&[u8]], kind: ErrorKind, text: &str) {
    let result = uu_app().term_width(100).try_get_matches_from(argv(items));
    check_error(result, &command_line(items), kind, 0, text);
}

/// Equal texts, or the first line where they differ.
fn assert_text(actual: &str, expected: &str, label: &str) {
    if actual == expected {
        return;
    }
    let actual_lines: Vec<&str> = actual.split('\n').collect();
    let expected_lines: Vec<&str> = expected.split('\n').collect();
    let line = actual_lines.iter().zip(&expected_lines).position(|(a, e)| a != e)
        .unwrap_or(actual_lines.len().min(expected_lines.len()));
    ::std::panic!("{label}: line {} differs ({} lines, expected {})\n  actual:   {:?}\n  expected: {:?}",
        line + 1, actual_lines.len(), expected_lines.len(), actual_lines.get(line), expected_lines.get(line));
}

fn value_type(arg: &Arg) -> &'static str {
    let id = arg.get_value_parser().type_id();
    if id == TypeId::of::<String>() {
        "String"
    } else if id == TypeId::of::<OsString>() {
        "OsString"
    } else if id == TypeId::of::<bool>() {
        "bool"
    } else {
        "other"
    }
}

fn descriptor(arg: &Arg) -> String {
    ::std::format!(
        "{} short={:?} long={:?} aliases={:?} value_names={:?} defaults={:?} action={:?} num_args={:?} hint={:?} \
         type={} hyphen_values={} require_equals={} hidden={} positional={} required={} index={:?} order={}",
        arg.get_id(), arg.get_short(), arg.get_long(), arg.get_all_aliases(), arg.get_value_names(),
        arg.get_default_values(), arg.get_action(), arg.get_num_args(), arg.get_value_hint(), value_type(arg),
        arg.is_allow_hyphen_values_set(), arg.is_require_equals_set(), arg.is_hide_set(), arg.is_positional(),
        arg.is_required_set(), arg.get_index(), arg.get_display_order())
}

fn assert_descriptors(cmd: &Command, expected: &[&str], label: &str) {
    let actual: Vec<String> = cmd.get_arguments().map(descriptor).collect();
    for (index, (actual, expected)) in actual.iter().zip(expected).enumerate() {
        ::std::assert_eq!(actual, expected, "{label}: argument {index}");
    }
    ::std::assert_eq!(actual.len(), expected.len(), "{label}: number of arguments");
}

fn help_texts(cmd: &Command) -> Vec<(String, Option<String>)> {
    cmd.get_arguments().map(|arg| (arg.get_id().to_string(), arg.get_help().map(ToString::to_string))).collect()
}

fn owned_helps(expected: &[(&str, Option<&str>)]) -> Vec<(String, Option<String>)> {
    expected.iter().map(|(id, help)| (id.to_string(), help.map(str::to_string))).collect()
}

fn styled_text(text: Option<&StyledStr>) -> Option<String> {
    text.map(ToString::to_string)
}

const PLAIN_HEADING: &str = "split-about\n\nUsage: split-usage\n\n\u{1b}[1m\u{1b}[4mArguments:\u{1b}[0m\n";
const STYLED_HEADING: &str = "split-about\n\n\u{1b}[1m\u{1b}[4mUsage:\u{1b}[0m split-usage\n\n\u{1b}[1m\u{1b}[4mArguments:\u{1b}[0m\n";

/// Compares the start of the styled help and the whole plain help at 100 columns.
fn check_heading(mut cmd: Command, heading: &str, label: &str) {
    let help = cmd.render_help();
    let styled = help.ansi().to_string();
    let start: String = styled.chars().take(heading.chars().count()).collect();
    ::std::assert_eq!(start, heading, "{label}: start of the styled help");
    assert_text(&help.to_string(), &joined(&SHORT_HELP_100), &::std::format!("{label}: plain help"));
}

/// Sets or removes an environment variable until dropped.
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

    fn unset(key: &'static str) -> Self {
        let previous = ::std::env::var_os(key);
        unsafe { ::std::env::remove_var(key) };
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
    'command_is_named_split_and_reports_the_uutils_version': r'''
    let cmd = uu_app();
    ::std::assert_eq!(cmd.get_name(), "split", "command name");
    ::std::assert_eq!(cmd.get_version(), Some("(uutils coreutils) 0.12.0"), "version");
    ::std::assert_eq!(cmd.get_long_version(), None, "long version");
    ::std::assert_eq!(cmd.get_author(), None, "author");
    ::std::assert_eq!(cmd.get_display_name(), None, "display name");
    ::std::assert_eq!(cmd.get_bin_name(), None, "binary name");
    ::std::assert_eq!(cmd.get_subcommands().count(), 0, "subcommands");
    ::std::assert_eq!(cmd.get_groups().count(), 0, "argument groups");
    ::std::assert_eq!(cmd.get_color(), ColorChoice::Auto, "color choice");
    ::std::assert_eq!(cmd.render_version(), VERSION, "rendered version");
    ::std::assert_eq!(cmd.render_long_version(), VERSION, "rendered long version");
    ::std::assert!(!cmd.is_disable_version_flag_set(), "version flag disabled");
    ::std::assert!(!cmd.is_disable_help_flag_set(), "help flag disabled");
    ::std::assert!(!cmd.is_no_binary_name_set(), "no binary name");
    ::std::assert!(!cmd.is_allow_negative_numbers_set(), "negative numbers allowed");
    ::std::assert!(!cmd.is_arg_required_else_help_set(), "argument required else help");
    ::std::assert!(!cmd.is_allow_missing_positional_set(), "missing positional allowed");
    ::std::assert!(!cmd.is_trailing_var_arg_set(), "trailing variable argument");
    ::std::assert!(!cmd.is_next_line_help_set(), "next-line help");
    ::std::assert!(!cmd.is_hide_set(), "hidden");
    ::std::assert!(cmd.is_dont_collapse_args_in_usage_set(), "arguments kept apart in usage");
    expect_display(&[b"--version"], ErrorKind::DisplayVersion, VERSION);
    expect_display(&[b"-V"], ErrorKind::DisplayVersion, VERSION);
    expect_display(&[b"--vers"], ErrorKind::DisplayVersion, VERSION);
    expect_display(&[b"-b", b"5", b"--version", b"in"], ErrorKind::DisplayVersion, VERSION);
    ''',
    'texts_are_message_ids_and_only_the_common_catalog_is_loaded': r'''
    let usage_before = ::uucore::locale::get_message("common-usage");
    let cmd = uu_app();
    let usage_after = ::uucore::locale::get_message("common-usage");
    let about_after = ::uucore::locale::get_message("split-about");
    let reload = ::uucore::locale::setup_localization("split").is_ok();
    let about_after_reload = ::uucore::locale::get_message("split-about");
    ::std::assert_eq!(usage_before, "common-usage", "common-usage message before the call");
    ::std::assert_eq!(usage_after, "Usage", "common-usage message after the call");
    ::std::assert_eq!(about_after, "split-about", "split-about message after the call");
    ::std::assert!(reload, "setup_localization(\"split\") after the call");
    ::std::assert_eq!(about_after_reload, "split-about", "split-about message after setup_localization(\"split\")");
    ::std::assert_eq!(styled_text(cmd.get_about()).as_deref(), Some("split-about"), "about");
    ::std::assert_eq!(styled_text(cmd.get_long_about()), None, "long about");
    ::std::assert_eq!(styled_text(cmd.get_before_help()), None, "before help");
    ::std::assert_eq!(styled_text(cmd.get_before_long_help()), None, "before long help");
    ::std::assert_eq!(styled_text(cmd.get_after_help()).as_deref(), Some("split-after-help"), "after help");
    ::std::assert_eq!(styled_text(cmd.get_after_long_help()), None, "after long help");
    ::std::assert_eq!(styled_text(cmd.get_overridden_usage()).as_deref(), Some("split-usage"), "usage");
    ::std::assert_eq!(help_texts(&cmd), owned_helps(&HELP_IDS), "argument help texts");
    ''',
    'arguments_are_defined_in_order_with_their_settings': r'''
    let cmd = uu_app();
    let ids: Vec<String> = cmd.get_arguments().map(|arg| arg.get_id().to_string()).collect();
    ::std::assert_eq!(ids, IDS, "argument ids");
    assert_descriptors(&cmd, &DEFINED, "defined arguments");
    let positionals: Vec<String> = cmd.get_positionals().map(|arg| arg.get_id().to_string()).collect();
    ::std::assert_eq!(positionals, ["input", "prefix"], "positional arguments");
    for arg in cmd.get_arguments() {
        let id = arg.get_id().to_string();
        ::std::assert!(arg.get_long_help().is_none(), "{id}: long help");
        ::std::assert_eq!(arg.get_all_short_aliases(), None, "{id}: short aliases");
        ::std::assert_eq!(arg.get_value_delimiter(), None, "{id}: value delimiter");
        ::std::assert_eq!(arg.get_help_heading(), None, "{id}: help heading");
        ::std::assert_eq!(arg.get_env(), None, "{id}: environment variable");
        ::std::assert!(!arg.is_global_set(), "{id}: global");
        ::std::assert!(!arg.is_last_set(), "{id}: last");
        ::std::assert!(!arg.is_exclusive_set(), "{id}: exclusive");
        ::std::assert!(!arg.is_allow_negative_numbers_set(), "{id}: negative numbers");
        ::std::assert!(!arg.is_trailing_var_arg_set(), "{id}: trailing variable argument");
        ::std::assert!(!arg.is_ignore_case_set(), "{id}: ignore case");
    }
    ''',
    'building_adds_help_and_version_and_numbers_the_operands': r'''
    let mut cmd = uu_app();
    cmd.build();
    assert_descriptors(&cmd, &BUILT, "built arguments");
    let helps: Vec<(String, Option<String>)> = help_texts(&cmd).into_iter().skip(17).collect();
    ::std::assert_eq!(helps, owned_helps(&[("help", Some("Print help")), ("version", Some("Print version"))]),
        "help texts of the generated arguments");
    ''',
    'help_renders_every_visible_argument_at_fixed_widths': r'''
    let mut cmd = uu_app().term_width(100);
    let short = cmd.render_help().to_string();
    let long = cmd.render_long_help().to_string();
    let usage = cmd.render_usage().to_string();
    let mut narrow = uu_app().term_width(40);
    let narrow_short = narrow.render_help().to_string();
    assert_text(&short, &joined(&SHORT_HELP_100), "help at 100 columns");
    assert_text(&long, &joined(&LONG_HELP_100), "long help at 100 columns");
    ::std::assert_eq!(usage, "Usage: split-usage", "usage");
    assert_text(&narrow_short, &joined(&SHORT_HELP_40), "help at 40 columns");
    expect_display(&[b"--help"], ErrorKind::DisplayHelp, &joined(&SHORT_HELP_100));
    expect_display(&[b"-h"], ErrorKind::DisplayHelp, &joined(&SHORT_HELP_100));
    expect_display(&[b"--hel"], ErrorKind::DisplayHelp, &joined(&SHORT_HELP_100));
    expect_display(&[b"in", b"-h", b"-b", b"5"], ErrorKind::DisplayHelp, &joined(&SHORT_HELP_100));
    ''',
    'usage_heading_is_styled_only_when_color_is_forced': r'''
    let no_color = {
        let _no_color = EnvGuard::set("NO_COLOR", "1");
        let _force_color = EnvGuard::unset("FORCE_COLOR");
        let _clicolor_force = EnvGuard::unset("CLICOLOR_FORCE");
        uu_app().term_width(100)
    };
    let force_color = {
        let _no_color = EnvGuard::unset("NO_COLOR");
        let _force_color = EnvGuard::set("FORCE_COLOR", "1");
        let _clicolor_force = EnvGuard::unset("CLICOLOR_FORCE");
        uu_app().term_width(100)
    };
    let clicolor_force = {
        let _no_color = EnvGuard::unset("NO_COLOR");
        let _force_color = EnvGuard::unset("FORCE_COLOR");
        let _clicolor_force = EnvGuard::set("CLICOLOR_FORCE", "1");
        uu_app().term_width(100)
    };
    let all_three = {
        let _no_color = EnvGuard::set("NO_COLOR", "1");
        let _force_color = EnvGuard::set("FORCE_COLOR", "1");
        let _clicolor_force = EnvGuard::set("CLICOLOR_FORCE", "1");
        uu_app().term_width(100)
    };
    check_heading(no_color, PLAIN_HEADING, "NO_COLOR=1");
    check_heading(force_color, STYLED_HEADING, "FORCE_COLOR=1");
    check_heading(clicolor_force, STYLED_HEADING, "CLICOLOR_FORCE=1");
    check_heading(all_three, PLAIN_HEADING, "NO_COLOR=1, FORCE_COLOR=1 and CLICOLOR_FORCE=1");
    ''',
    'localized_texts_come_from_the_split_catalog': r'''
    let _lang = EnvGuard::set("LANG", "C.UTF-8");
    let localized = ::uucore::locale::setup_localization("split").is_ok();
    let cmd = uu_app();
    ::std::assert!(localized, "setup_localization(\"split\")");
    ::std::assert_eq!(styled_text(cmd.get_about()).as_deref(),
        Some("Create output files containing consecutive or interleaved sections of input"), "about");
    ::std::assert_eq!(styled_text(cmd.get_overridden_usage()).as_deref(), Some("split [OPTION]... [INPUT [PREFIX]]"), "usage");
    ::std::assert_eq!(styled_text(cmd.get_after_help()), Some(joined(&LOCALIZED_AFTER_HELP)), "after help");
    ::std::assert_eq!(help_texts(&cmd), owned_helps(&HELP_TEXTS), "argument help texts");
    let mut cmd = cmd.term_width(80);
    assert_text(&cmd.render_help().to_string(), &joined(&LOCALIZED_HELP_80), "localized help at 80 columns");
    let error = uu_app().try_get_matches_from(["split", "--bogus"]);
    check_error(error, "localized --bogus", ErrorKind::UnknownArgument, 2,
        "error: unexpected argument '--bogus' found\n\n  tip: to pass '--bogus' as a value, use '-- --bogus'\n\n\
         Usage: split [OPTION]... [INPUT [PREFIX]]\n\nFor more information, try '--help'.\n");
    ''',
    'defaults_fill_lines_suffix_operands_and_flags': r'''
    let result = parse(&[]);
    let matches = match result {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("split with no arguments: {error}"),
    };
    ::std::assert_eq!(summary(&matches), expected(&[]), "matches");
    ::std::assert_eq!(matches.get_one::<String>("lines").map(String::as_str), Some("1000"), "lines");
    ::std::assert_eq!(matches.get_one::<OsString>("additional-suffix"), Some(&OsString::new()), "additional suffix");
    ::std::assert_eq!(matches.get_one::<OsString>("input"), Some(&OsString::from("-")), "input");
    ::std::assert_eq!(matches.get_one::<OsString>("prefix"), Some(&OsString::from("x")), "prefix");
    ::std::assert!(matches.try_get_one::<String>("input").is_err(), "input read as String");
    ::std::assert!(matches.try_get_one::<String>("prefix").is_err(), "prefix read as String");
    ::std::assert!(matches.try_get_one::<String>("additional-suffix").is_err(), "additional suffix read as String");
    ::std::assert!(matches.try_get_one::<OsString>("lines").is_err(), "lines read as OsString");
    for flag in ["elide-empty-files", "-d", "-x", "verbose"] {
        ::std::assert!(!matches.get_flag(flag), "{flag}");
    }
    for id in ["bytes", "line-bytes", "number", "filter", "numeric-suffixes", "hex-suffixes", "suffix-length", "-io-blksize"] {
        ::std::assert_eq!(matches.get_one::<String>(id), None, "{id}");
        ::std::assert!(!matches.contains_id(id), "{id} present");
    }
    ::std::assert!(matches.get_many::<String>("separator").is_none(), "separator");
    ''',
    'count_and_size_options_take_values_in_every_spelling': r'''
    let bytes = [("bytes", r#"CommandLine["5"]"#)];
    expect_parse(&[b"-b5"], &bytes);
    expect_parse(&[b"-b", b"5"], &bytes);
    expect_parse(&[b"--bytes=5"], &bytes);
    expect_parse(&[b"--bytes", b"5"], &bytes);
    expect_parse(&[b"--by=5"], &bytes);
    let line_bytes = [("line-bytes", r#"CommandLine["7"]"#)];
    expect_parse(&[b"-C7"], &line_bytes);
    expect_parse(&[b"-C", b"7"], &line_bytes);
    expect_parse(&[b"--line-bytes=7"], &line_bytes);
    expect_parse(&[b"--line-b", b"7"], &line_bytes);
    let lines = [("lines", r#"CommandLine["9"]"#)];
    expect_parse(&[b"-l9"], &lines);
    expect_parse(&[b"-l", b"9"], &lines);
    expect_parse(&[b"--lines=9"], &lines);
    expect_parse(&[b"--lines", b"9"], &lines);
    let number = [("number", r#"CommandLine["r/3"]"#)];
    expect_parse(&[b"-nr/3"], &number);
    expect_parse(&[b"-n", b"r/3"], &number);
    expect_parse(&[b"--number=r/3"], &number);
    expect_parse(&[b"--numb", b"r/3"], &number);
    let suffix_length = [("suffix-length", r#"CommandLine["3"]"#)];
    expect_parse(&[b"-a3"], &suffix_length);
    expect_parse(&[b"-a", b"3"], &suffix_length);
    expect_parse(&[b"--suffix-length=3"], &suffix_length);
    expect_parse(&[b"--suf", b"3"], &suffix_length);
    expect_parse(&[b"--filter=cat > $FILE"], &[("filter", r#"CommandLine["cat > $FILE"]"#)]);
    expect_parse(&[b"--additional-suffix=.txt"], &[("additional-suffix", r#"CommandLine[".txt"]"#)]);
    expect_parse(&[b"--lines="], &[("lines", r#"CommandLine[""]"#)]);
    expect_parse(&[b"-l", b""], &[("lines", r#"CommandLine[""]"#)]);
    expect_parse(&[b"-eb", b"5"], &[("bytes", r#"CommandLine["5"]"#), ("elide-empty-files", r#"CommandLine["true"]"#)]);
    expect_parse(&[b"-b", b"1", b"-C", b"2", b"-l", b"3", b"-n", b"4"], &[
        ("bytes", r#"CommandLine["1"]"#), ("line-bytes", r#"CommandLine["2"]"#),
        ("lines", r#"CommandLine["3"]"#), ("number", r#"CommandLine["4"]"#),
    ]);
    ''',
    'values_may_start_with_a_hyphen_except_for_the_block_size': r'''
    expect_parse(&[b"-b", b"-5"], &[("bytes", r#"CommandLine["-5"]"#)]);
    expect_parse(&[b"-b", b"-l", b"5"], &[("bytes", r#"CommandLine["-l"]"#), ("input", r#"CommandLine["5"]"#)]);
    expect_parse(&[b"-C", b"--verbose"], &[("line-bytes", r#"CommandLine["--verbose"]"#)]);
    expect_parse(&[b"-l", b"-1"], &[("lines", r#"CommandLine["-1"]"#)]);
    expect_parse(&[b"-l-1"], &[("lines", r#"CommandLine["-1"]"#)]);
    expect_parse(&[b"-n", b"-2"], &[("number", r#"CommandLine["-2"]"#)]);
    expect_parse(&[b"--additional-suffix", b"-x"], &[("additional-suffix", r#"CommandLine["-x"]"#)]);
    expect_parse(&[b"--filter", b"-c"], &[("filter", r#"CommandLine["-c"]"#)]);
    expect_parse(&[b"-a", b"-3"], &[("suffix-length", r#"CommandLine["-3"]"#)]);
    expect_parse(&[b"-t", b"-"], &[("separator", r#"CommandLine["-"]"#)]);
    expect_parse(&[b"--io-blksize=-1"], &[("-io-blksize", r#"CommandLine["-1"]"#)]);
    expect_error(&[b"--io-blksize", b"-1"], ErrorKind::UnknownArgument,
        &usage_error("unexpected argument '-1' found\n\n  tip: to pass '-1' as a value, use '-- -1'"));
    ''',
    'suffix_style_options_override_each_other_in_order': r'''
    let d = ("-d", r#"CommandLine["true"]"#);
    let x = ("-x", r#"CommandLine["true"]"#);
    expect_parse(&[b"-d"], &[d]);
    expect_parse(&[b"-d", b"-d"], &[d]);
    expect_parse(&[b"-x", b"-x"], &[x]);
    expect_parse(&[b"-d", b"-x"], &[x]);
    expect_parse(&[b"-x", b"-d"], &[d]);
    expect_parse(&[b"-dx"], &[x]);
    expect_parse(&[b"-xd"], &[d]);
    expect_parse(&[b"--numeric-suffixes=3", b"-x"], &[x]);
    expect_parse(&[b"-x", b"--numeric-suffixes=3"], &[("numeric-suffixes", r#"CommandLine["3"]"#)]);
    expect_parse(&[b"--hex-suffixes=1", b"-d"], &[d]);
    expect_parse(&[b"-d", b"--hex-suffixes=1"], &[("hex-suffixes", r#"CommandLine["1"]"#)]);
    expect_parse(&[b"--hex-suffixes=1", b"--numeric-suffixes=2"], &[("numeric-suffixes", r#"CommandLine["2"]"#)]);
    expect_parse(&[b"--numeric-suffixes=2", b"--hex-suffixes=1"], &[("hex-suffixes", r#"CommandLine["1"]"#)]);
    expect_parse(&[b"--numeric-suffixes=1", b"--numeric-suffixes=2"], &[("numeric-suffixes", r#"CommandLine["2"]"#)]);
    expect_parse(&[b"--hex-suffixes=1", b"--hex-suffixes=2"], &[("hex-suffixes", r#"CommandLine["2"]"#)]);
    expect_parse(&[b"-de"], &[d, ("elide-empty-files", r#"CommandLine["true"]"#)]);
    ''',
    'suffix_start_values_attach_only_with_an_equals_sign': r'''
    expect_parse(&[b"--numeric-suffixes=3"], &[("numeric-suffixes", r#"CommandLine["3"]"#)]);
    expect_parse(&[b"--numeric-suffixes"], &[("numeric-suffixes", "CommandLine[]")]);
    expect_parse(&[b"--numeric-suffixes", b"3"], &[("numeric-suffixes", "CommandLine[]"), ("input", r#"CommandLine["3"]"#)]);
    expect_parse(&[b"--numeric-suffixes="], &[("numeric-suffixes", r#"CommandLine[""]"#)]);
    expect_parse(&[b"--hex-suffixes=ff"], &[("hex-suffixes", r#"CommandLine["ff"]"#)]);
    expect_parse(&[b"--hex-suffixes"], &[("hex-suffixes", "CommandLine[]")]);
    expect_parse(&[b"--hex=4"], &[("hex-suffixes", r#"CommandLine["4"]"#)]);
    expect_parse(&[b"--nume=4"], &[("numeric-suffixes", r#"CommandLine["4"]"#)]);
    expect_parse(&[b"--nume", b"4"], &[("numeric-suffixes", "CommandLine[]"), ("input", r#"CommandLine["4"]"#)]);
    let result = parse(&[b"--numeric-suffixes"]);
    let matches = match result {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("--numeric-suffixes: {error}"),
    };
    ::std::assert!(matches.contains_id("numeric-suffixes"), "--numeric-suffixes present");
    ::std::assert_eq!(matches.get_one::<String>("numeric-suffixes"), None, "--numeric-suffixes value");
    ''',
    'repeated_single_value_options_and_flags_are_refused': r'''
    let repeated = |option: &str| usage_error(&::std::format!("the argument '{option}' cannot be used multiple times"));
    expect_error(&[b"-b", b"1", b"-b", b"2"], ErrorKind::ArgumentConflict, &repeated("--bytes <SIZE>"));
    expect_error(&[b"-C", b"1", b"--line-bytes=2"], ErrorKind::ArgumentConflict, &repeated("--line-bytes <SIZE>"));
    expect_error(&[b"-l", b"1", b"--lines=2"], ErrorKind::ArgumentConflict, &repeated("--lines <NUMBER>"));
    expect_error(&[b"-n", b"1", b"-n", b"2"], ErrorKind::ArgumentConflict, &repeated("--number <CHUNKS>"));
    expect_error(&[b"--additional-suffix=a", b"--additional-suffix=b"], ErrorKind::ArgumentConflict,
        &repeated("--additional-suffix <SUFFIX>"));
    expect_error(&[b"--filter=a", b"--filter=b"], ErrorKind::ArgumentConflict, &repeated("--filter <COMMAND>"));
    expect_error(&[b"-a", b"1", b"-a", b"2"], ErrorKind::ArgumentConflict, &repeated("--suffix-length <N>"));
    expect_error(&[b"--io-blksize=1", b"--io-blksize=2"], ErrorKind::ArgumentConflict, &repeated("--io-blksize <-io-blksize>"));
    expect_error(&[b"-e", b"-e"], ErrorKind::ArgumentConflict, &repeated("--elide-empty-files"));
    expect_error(&[b"--verbose", b"--verbose"], ErrorKind::ArgumentConflict, &repeated("--verbose"));
    expect_parse(&[b"-t", b"a", b"-t", b"b"], &[("separator", r#"CommandLine["a", "b"]"#)]);
    expect_parse(&[b"-t,", b"--separator=;", b"--sep", b"\\0"], &[("separator", r#"CommandLine[",", ";", "\\0"]"#)]);
    ''',
    'long_option_prefixes_resolve_only_when_unambiguous': r'''
    expect_parse(&[b"--elide"], &[("elide-empty-files", r#"CommandLine["true"]"#)]);
    expect_parse(&[b"--add=.txt"], &[("additional-suffix", r#"CommandLine[".txt"]"#)]);
    expect_parse(&[b"--fil=sh"], &[("filter", r#"CommandLine["sh"]"#)]);
    expect_parse(&[b"--verb"], &[("verbose", r#"CommandLine["true"]"#)]);
    expect_parse(&[b"--sep", b";"], &[("separator", r#"CommandLine[";"]"#)]);
    expect_parse(&[b"--io-blksize", b"4096"], &[("-io-blksize", r#"CommandLine["4096"]"#)]);
    expect_parse(&[b"--io=8"], &[("-io-blksize", r#"CommandLine["8"]"#)]);
    expect_parse(&[b"--i=8"], &[("-io-blksize", r#"CommandLine["8"]"#)]);
    expect_parse(&[b"---io-blksize=4096"], &[("-io-blksize", r#"CommandLine["4096"]"#)]);
    expect_parse(&[b"---io-blksize", b"4096"], &[("-io-blksize", r#"CommandLine["4096"]"#)]);
    let similar = |found: &str, known: &str| usage_error(&::std::format!(
        "unexpected argument '{found}' found\n\n  tip: a similar argument exists: '{known}'"));
    expect_error(&[b"--li=5"], ErrorKind::UnknownArgument, &similar("--li", "--lines"));
    expect_error(&[b"--line=5"], ErrorKind::UnknownArgument, &similar("--line", "--lines"));
    expect_error(&[b"--nu=5"], ErrorKind::UnknownArgument, &similar("--nu", "--number"));
    expect_error(&[b"--h"], ErrorKind::UnknownArgument, &similar("--h", "--help"));
    expect_error(&[b"--he"], ErrorKind::UnknownArgument, &similar("--he", "--help"));
    expect_error(&[b"--v"], ErrorKind::UnknownArgument, &similar("--v", "--version"));
    ''',
    'operands_are_raw_os_strings_and_at_most_two': r'''
    expect_parse(&[b"in"], &[("input", r#"CommandLine["in"]"#)]);
    expect_parse(&[b"in", b"pre"], &[("input", r#"CommandLine["in"]"#), ("prefix", r#"CommandLine["pre"]"#)]);
    expect_parse(&[b"\xff", b"\xfe"], &[("input", r#"CommandLine["\xFF"]"#), ("prefix", r#"CommandLine["\xFE"]"#)]);
    expect_parse(&[b"--", b"-b", b"-l"], &[("input", r#"CommandLine["-b"]"#), ("prefix", r#"CommandLine["-l"]"#)]);
    expect_parse(&[b"-", b"-"], &[("input", r#"CommandLine["-"]"#), ("prefix", r#"CommandLine["-"]"#)]);
    expect_parse(&[b"in", b"--", b"pre"], &[("input", r#"CommandLine["in"]"#), ("prefix", r#"CommandLine["pre"]"#)]);
    expect_parse(&[b"in", b"-b", b"3", b"pre"], &[("bytes", r#"CommandLine["3"]"#),
        ("input", r#"CommandLine["in"]"#), ("prefix", r#"CommandLine["pre"]"#)]);
    expect_error(&[b"in", b"pre", b"extra"], ErrorKind::UnknownArgument, &usage_error("unexpected argument 'extra' found"));
    let result = parse(&[b"\xff", b"\xfe"]);
    let matches = match result {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("non-UTF-8 operands: {error}"),
    };
    ::std::assert_eq!(matches.get_one::<OsString>("input").map(OsString::as_os_str), Some(OsStr::from_bytes(b"\xff")), "input");
    ::std::assert_eq!(matches.get_one::<OsString>("prefix").map(OsString::as_os_str), Some(OsStr::from_bytes(b"\xfe")), "prefix");
    ''',
    'text_options_need_utf8_but_the_suffix_does_not': r'''
    let invalid = usage_error("invalid UTF-8 was detected in one or more arguments");
    expect_error(&[b"-b", b"\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_error(&[b"-C", b"\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_error(&[b"-l", b"\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_error(&[b"-n", b"\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_error(&[b"--filter", b"\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_error(&[b"-a", b"\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_error(&[b"-t", b"\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_error(&[b"--numeric-suffixes=\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_error(&[b"--io-blksize=\xff"], ErrorKind::InvalidUtf8, &invalid);
    expect_parse(&[b"--additional-suffix", b"\xff"], &[("additional-suffix", r#"CommandLine["\xFF"]"#)]);
    let result = parse(&[b"--additional-suffix=.\xff"]);
    let matches = match result {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("non-UTF-8 suffix: {error}"),
    };
    ::std::assert_eq!(matches.get_one::<OsString>("additional-suffix").map(OsString::as_os_str), Some(OsStr::from_bytes(b".\xff")),
        "additional suffix");
    ''',
    'malformed_command_lines_report_errors_with_the_split_usage': r'''
    let unexpected = |found: &str| usage_error(&::std::format!(
        "unexpected argument '{found}' found\n\n  tip: to pass '{found}' as a value, use '-- {found}'"));
    expect_error(&[b"--bogus"], ErrorKind::UnknownArgument, &unexpected("--bogus"));
    expect_error(&[b"-q"], ErrorKind::UnknownArgument, &unexpected("-q"));
    expect_error(&[b"-d3"], ErrorKind::UnknownArgument, &unexpected("-3"));
    expect_error(&[b"-1000"], ErrorKind::UnknownArgument, &unexpected("-1"));
    let missing = |option: &str| value_error(&::std::format!("a value is required for '{option}' but none was supplied"));
    expect_error(&[b"-l"], ErrorKind::InvalidValue, &missing("--lines <NUMBER>"));
    expect_error(&[b"-b"], ErrorKind::InvalidValue, &missing("--bytes <SIZE>"));
    expect_error(&[b"--bytes"], ErrorKind::InvalidValue, &missing("--bytes <SIZE>"));
    expect_error(&[b"-t"], ErrorKind::InvalidValue, &missing("--separator <SEP>"));
    let surplus = |value: &str, option: &str| usage_error(&::std::format!(
        "unexpected value '{value}' for '{option}' found; no more were expected"));
    expect_error(&[b"--verbose=1"], ErrorKind::TooManyValues, &surplus("1", "--verbose"));
    expect_error(&[b"-e", b"--elide-empty-files=yes"], ErrorKind::TooManyValues, &surplus("yes", "--elide-empty-files"));
    ''',
}
