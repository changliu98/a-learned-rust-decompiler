"""Supplemental cases for uu_dd::parseargs::Parser::parse_input_flags."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 13490
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const NO_MATCH: &str = "dd-error-invalid-flag";
const NOT_IMPLEMENTED: &str = "dd-error-unimplemented";

/// The names that set an input flag, in the original's order, with the bit of the field each
/// one sets in the masks of `iflags`.
const SETTERS: [(&str, u32); 12] = [
    ("direct", 1 << 1),
    ("directory", 1 << 2),
    ("dsync", 1 << 3),
    ("sync", 1 << 4),
    ("nocache", 1 << 5),
    ("nonblock", 1 << 6),
    ("noatime", 1 << 7),
    ("noctty", 1 << 8),
    ("nofollow", 1 << 9),
    ("fullblock", 1 << 13),
    ("count_bytes", 1 << 14),
    ("skip_bytes", 1 << 15),
];

/// Output flag names the original accepts here without any change.
const IGNORED: [&str; 2] = ["append", "seek_bytes"];

/// Names the original reports as not implemented.
const UNIMPLEMENTED: [&str; 4] = ["cio", "nolinks", "binary", "text"];

/// The fields no name sets: cio, nolinks, binary and text.
const NEVER_SET: u32 = 1 | 1 << 10 | 1 << 11 | 1 << 12;

/// Every input flag field.
const ALL: u32 = 0xffff;

/// Characters for one-character edits: ASCII letters, digits, punctuation, blanks, a NUL byte,
/// and two- and four-byte UTF-8 characters. No comma, which separates names.
const EDIT_CHARACTERS: &str =
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-=.; \t\n\0\u{e9}\u{1f600}";

/// The input flags whose fields are set where `mask` has their bit; bits 0 to 15 are cio, direct,
/// directory, dsync, sync, nocache, nonblock, noatime, noctty, nofollow, nolinks, binary, text,
/// fullblock, count_bytes and skip_bytes.
fn iflags(mask: u32) -> IFlags {
    let bit = |index: u32| mask & (1 << index) != 0;
    IFlags {
        cio: bit(0),
        direct: bit(1),
        directory: bit(2),
        dsync: bit(3),
        sync: bit(4),
        nocache: bit(5),
        nonblock: bit(6),
        noatime: bit(7),
        noctty: bit(8),
        nofollow: bit(9),
        nolinks: bit(10),
        binary: bit(11),
        text: bit(12),
        fullblock: bit(13),
        count_bytes: bit(14),
        skip_bytes: bit(15),
    }
}

/// The setting names in the original's order.
fn setters() -> Vec<&'static str> {
    SETTERS.iter().map(|&(name, _)| name).collect()
}

/// The mask of a list of setting names and output flag names.
fn mask_of(names: &[&str]) -> u32 {
    names.iter().filter(|name| !IGNORED.contains(*name)).fold(0, |mask, name| {
        mask | SETTERS.iter().find(|(setter, _)| setter == name).map(|&(_, bit)| bit)
            .unwrap_or_else(|| ::std::panic!("{name:?} is not a setting name"))
    })
}

/// What the original does with one item: the bits it sets, or the error it reports.
fn outcome(item: &str) -> Result<u32, ParseError> {
    if let Some(&(_, bit)) = SETTERS.iter().find(|(setter, _)| *setter == item) {
        return Ok(bit);
    }
    if IGNORED.contains(&item) {
        return Ok(0);
    }
    if UNIMPLEMENTED.contains(&item) {
        return Err(ParseError::Unimplemented(item.to_string()));
    }
    Err(ParseError::FlagNoMatch(item.to_string()))
}

/// The original's result and input flags for `value` from `start`: items are applied in order
/// up to the first one that is reported.
fn model(start: u32, value: &str) -> (Result<(), ParseError>, u32) {
    let mut mask = start;
    for item in value.split(',') {
        match outcome(item) {
            Ok(bits) => mask |= bits,
            Err(error) => return (Err(error), mask),
        }
    }
    (Ok(()), mask)
}

/// A parser holding the input flags of `iflag`; when `populated`, every other field is away from
/// its default, the output flags append and seek_bytes included.
fn parser(iflag: u32, populated: bool) -> Parser {
    Parser {
        infile: populated.then(|| String::from("input.img")),
        outfile: populated.then(|| String::from("output.img")),
        bs: populated.then_some(4096),
        ibs: populated.then_some(17),
        obs: populated.then_some(19),
        cbs: populated.then_some(80),
        skip: Num::Blocks(3 * u64::from(populated)),
        seek: Num::Blocks(5 * u64::from(populated)),
        count: populated.then_some(Num::Bytes(7)),
        conv: ConvFlags { sync: populated, notrunc: populated, ..ConvFlags::default() },
        is_conv_specified: populated,
        iflag: iflags(iflag),
        oflag: OFlags { append: populated, seek_bytes: populated, direct: populated, nocache: populated, ..OFlags::default() },
        status: populated.then_some(StatusLevel::Progress),
    }
}

/// `text`, or its length with its first and last 32 characters when it is longer than 160 bytes.
fn brief(text: String) -> String {
    if text.len() <= 160 {
        return text;
    }
    let head: String = text.chars().take(32).collect();
    let mut tail: Vec<char> = text.chars().rev().take(32).collect();
    tail.reverse();
    let tail: String = tail.into_iter().collect();
    ::std::format!("<{} bytes: {head}...{tail}>", text.len())
}

/// Compares a call's result and the parser it left with the expected result and input flags `end`.
#[allow(clippy::too_many_arguments)]
fn compare(subject: &Parser, result: Result<(), ParseError>, expected: Result<(), ParseError>, end: u32,
           start: u32, populated: bool, value: &str, label: &str) {
    let call = || ::std::format!("{label}: parse_input_flags({}) on a {} parser with input flags {start:#06x}",
        brief(::std::format!("{value:?}")), if populated { "populated" } else { "default" });
    ::std::assert!(result == expected, "{}: returned {}; expected {}", call(),
        brief(::std::format!("{result:?}")), brief(::std::format!("{expected:?}")));
    ::std::assert_eq!(subject.iflag, iflags(end), "{}: input flags", call());
    ::std::assert_eq!(*subject, parser(end, populated), "{}: parser fields", call());
}

/// Calls parse_input_flags(value) on parser(start, populated); requires `expected` and the input flags `end`.
fn check(start: u32, populated: bool, value: &str, expected: Result<(), ParseError>, end: u32, label: &str) {
    let mut subject = parser(start, populated);
    let result = subject.parse_input_flags(value);
    compare(&subject, result, expected, end, start, populated, value, label);
}

/// Calls parse_input_flags(value) on parser(start, populated); requires what `model` gives.
fn check_model(start: u32, populated: bool, value: &str, label: &str) {
    let mut subject = parser(start, populated);
    let result = subject.parse_input_flags(value);
    let (expected, end) = model(start, value);
    compare(&subject, result, expected, end, start, populated, value, label);
}

fn accepted(start: u32, populated: bool, value: &str, end: u32, label: &str) {
    check(start, populated, value, Ok(()), end, label);
}

fn no_match(start: u32, populated: bool, value: &str, item: &str, end: u32, label: &str) {
    check(start, populated, value, Err(ParseError::FlagNoMatch(item.to_string())), end, label);
}

fn unimplemented(start: u32, populated: bool, value: &str, item: &str, end: u32, label: &str) {
    check(start, populated, value, Err(ParseError::Unimplemented(item.to_string())), end, label);
}

/// Every string one deletion, substitution, insertion or adjacent transposition away from `word`.
fn one_edit_away(word: &str) -> ::std::collections::BTreeSet<String> {
    let letters: Vec<char> = word.chars().collect();
    let mut found = ::std::collections::BTreeSet::new();
    for index in 0..letters.len() {
        let mut deleted = letters.clone();
        deleted.remove(index);
        found.insert(deleted.into_iter().collect::<String>());
        for character in EDIT_CHARACTERS.chars() {
            let mut replaced = letters.clone();
            replaced[index] = character;
            found.insert(replaced.into_iter().collect());
        }
    }
    for index in 1..letters.len() {
        let mut swapped = letters.clone();
        swapped.swap(index - 1, index);
        found.insert(swapped.into_iter().collect());
    }
    for index in 0..=letters.len() {
        for character in EDIT_CHARACTERS.chars() {
            let mut inserted = letters.clone();
            inserted.insert(index, character);
            found.insert(inserted.into_iter().collect());
        }
    }
    found.remove(word);
    found
}

/// A fixed xorshift sequence, so that every run checks the same lists.
struct Sequence(u64);

impl Sequence {
    fn step(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
}

/// Sets LANG until dropped, then restores its previous value or absence.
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
'''
CASES = {
    'each_setting_name_sets_only_its_own_field': r'''
    for (name, bit) in SETTERS {
        accepted(0, false, name, bit, "one name on a default parser");
        accepted(0, true, name, bit, "one name on a populated parser");
    }
    ''',
    'setting_names_keep_flags_already_set_and_other_fields': r'''
    for start in [ALL, NEVER_SET, 0xaaaa, 0x5555, 0xe000] {
        for (name, bit) in SETTERS {
            accepted(start, false, name, start | bit, "one name on a parser with input flags set");
            accepted(start, true, name, start | bit, "one name on a populated parser with input flags set");
        }
    }
    ''',
    'comma_lists_set_the_union_of_their_names_in_any_order': r'''
    let mut known = setters();
    known.extend(IGNORED);
    let mut reversed = known.clone();
    reversed.reverse();
    accepted(0, false, &reversed.join(","), ALL & !NEVER_SET, "every setting and output flag name in reverse order");
    for shift in 1..known.len() {
        let mut rotated = known.clone();
        rotated.rotate_left(shift);
        accepted(NEVER_SET, true, &rotated.join(","), ALL, "every setting and output flag name, rotated");
    }
    for &name in &known {
        accepted(0, false, &[name, name, name].join(","), mask_of(&[name]), "one name three times");
    }
    let mut sequence = Sequence(0x2545_f491_4f6c_dd1d);
    for round in 0..400 {
        let start = (sequence.step() & u64::from(ALL)) as u32;
        let mut names: Vec<&str> = known.iter().copied().filter(|_| sequence.step() % 3 == 0).collect();
        names.push(known[round % known.len()]);
        for index in (1..names.len()).rev() {
            let other = (sequence.step() % (index as u64 + 1)) as usize;
            names.swap(index, other);
        }
        let repeated = names[(sequence.step() % names.len() as u64) as usize];
        names.push(repeated);
        accepted(start, round % 2 == 1, &names.join(","), start | mask_of(&names), "shuffled list with a repeated name");
    }
    ''',
    'output_flag_names_are_accepted_without_any_change': r'''
    for value in ["append", "seek_bytes", "append,seek_bytes", "seek_bytes,append,seek_bytes", "append,append"] {
        for start in [0, ALL, NEVER_SET] {
            accepted(start, false, value, start, "output flag names only");
            accepted(start, true, value, start, "output flag names only");
        }
    }
    accepted(0, false, "append,fullblock,seek_bytes", mask_of(&["fullblock"]), "output flag names around fullblock");
    ''',
    'unimplemented_names_are_reported_and_stop_the_list': r'''
    let names = setters();
    for name in UNIMPLEMENTED {
        unimplemented(0, false, name, name, 0, "unimplemented name alone");
        unimplemented(NEVER_SET, true, name, name, NEVER_SET, "unimplemented name on a parser with its field set");
        for position in 0..=names.len() {
            let mut list = names.clone();
            list.insert(position, name);
            unimplemented(0, position % 2 == 1, &list.join(","), name, mask_of(&names[..position]),
                "unimplemented name inside the setting names");
        }
    }
    unimplemented(0, false, "append,text", "text", 0, "unimplemented name after an output flag name");
    unimplemented(0, false, "binary,not-a-flag", "binary", 0, "unimplemented name before an unknown name");
    no_match(0, false, "not-a-flag,binary", "not-a-flag", 0, "unknown name before an unimplemented name");
    unimplemented(0, true, "text,nolinks,cio", "text", 0, "three unimplemented names");
    ''',
    'unknown_names_are_reported_exactly_and_change_nothing': r'''
    for item in [
        "DIRECT", "Direct", "FullBlock", "SYNC", " sync", "sync ", "\tdsync", "nocache\n", "noatime\0",
        "\0", " ", "dsync=1", "=direct", "iflag=direct", "o_direct", "direct_io", "directio", "dir",
        "directories", "nocaches", "no_cache", "non-block", "nonblocking", "no_atime", "noctty2",
        "no_follow", "follow", "full_block", "fullblocks", "count-bytes", "countbytes", "count_byte",
        "skip-bytes", "skipbytes", "seek-bytes", "seekbytes", "appendx", "Append", "CIO", "Text",
        "binary ", "nolink", "links", "ascii", "ebcdic", "ibm", "ucase", "lcase", "block", "unblock",
        "swab", "noerror", "sparse", "excl", "nocreat", "notrunc", "fdatasync", "fsync", "none",
        "noxfer", "progress", "d\u{456}rect", "s\u{fd}nc", "\u{ff53}ync", "\u{1f600}",
    ] {
        no_match(0, false, item, item, 0, "unknown name on a default parser");
        no_match(0x2121, true, item, item, 0x2121, "unknown name on a populated parser");
    }
    ''',
    'one_character_edits_of_every_known_name_are_classified_exactly': r'''
    let mut known = setters();
    known.extend(IGNORED);
    known.extend(UNIMPLEMENTED);
    for name in known {
        for variant in one_edit_away(name) {
            let label = ::std::format!("one edit away from {name:?}");
            check_model(0, false, &variant, &label);
            check_model(0x5a5a, true, &variant, &label);
        }
    }
    ''',
    'empty_items_are_rejected_where_they_occur': r'''
    no_match(0, true, ",", "", 0, "a lone comma");
    no_match(0, false, ",,", "", 0, "commas only");
    no_match(0, false, ",direct", "", 0, "leading comma");
    no_match(0, true, "direct,", "", mask_of(&["direct"]), "trailing comma");
    no_match(0, false, "direct,,sync", "", mask_of(&["direct"]), "doubled comma");
    no_match(0, false, "append,", "", 0, "trailing comma after an output flag name");
    no_match(0, false, "fullblock,count_bytes,", "", mask_of(&["fullblock", "count_bytes"]), "trailing comma after two names");
    no_match(0, false, " ,direct", " ", 0, "a space before the first comma");
    no_match(ALL, true, "sync,", "", ALL, "trailing comma on a parser with every input flag set");
    no_match(NEVER_SET, false, "", "", NEVER_SET, "empty value on a parser with the unimplemented fields set");
    ''',
    'processing_stops_at_the_first_unknown_name': r'''
    let names = setters();
    for position in 0..=names.len() {
        let unknown = ::std::format!("unknown{position}");
        let mut list: Vec<&str> = names.clone();
        list.insert(position, &unknown);
        let value = list.join(",");
        no_match(0, false, &value, &unknown, mask_of(&names[..position]), "unknown name inside the setting names");
        no_match(0, true, &value, &unknown, mask_of(&names[..position]), "unknown name inside the setting names");
    }
    no_match(0, false, "bogus,also-bogus", "bogus", 0, "two unknown names");
    no_match(0, false, "direct,bogus,nofollow", "bogus", mask_of(&["direct"]), "setting names around an unknown name");
    no_match(mask_of(&["sync"]), true, "sync,SYNC,dsync", "SYNC", mask_of(&["sync"]), "upper-case name after its lower-case form");
    ''',
    'calls_accumulate_and_a_rejected_list_keeps_the_names_before_it': r'''
    let mut subject = parser(0, true);
    let steps = [
        ("direct", Ok(()), mask_of(&["direct"])),
        ("fullblock,append", Ok(()), mask_of(&["direct", "fullblock"])),
        ("direct,direct", Ok(()), mask_of(&["direct", "fullblock"])),
        ("nocache,binary,noatime", Err(ParseError::Unimplemented(String::from("binary"))),
            mask_of(&["direct", "fullblock", "nocache"])),
        ("noatime", Ok(()), mask_of(&["direct", "fullblock", "nocache", "noatime"])),
        ("count_bytes,bogus", Err(ParseError::FlagNoMatch(String::from("bogus"))),
            mask_of(&["direct", "fullblock", "nocache", "noatime", "count_bytes"])),
        ("", Err(ParseError::FlagNoMatch(String::new())),
            mask_of(&["direct", "fullblock", "nocache", "noatime", "count_bytes"])),
        ("directory,dsync,sync,nonblock,noctty,nofollow,skip_bytes", Ok(()), ALL & !NEVER_SET),
        ("seek_bytes", Ok(()), ALL & !NEVER_SET),
    ];
    for (value, expected, mask) in steps {
        let result = subject.parse_input_flags(value);
        ::std::assert_eq!(result, expected, "parse_input_flags({value:?}) after the earlier calls: result");
        ::std::assert_eq!(subject, parser(mask, true), "parse_input_flags({value:?}) after the earlier calls: parser");
    }
    ''',
    'rejections_report_their_message_code_and_usage': r'''
    let mut subject = parser(0, false);
    let unknown = subject.parse_input_flags("fullblock,not-a-flag");
    let unsupported = subject.parse_input_flags("count_bytes,nolinks");
    let error = unknown.expect_err("parse_input_flags(\"fullblock,not-a-flag\") returned Ok");
    ::std::assert_eq!(error, ParseError::FlagNoMatch(String::from("not-a-flag")), "unknown name: error value");
    ::std::assert_eq!(error.to_string(), NO_MATCH, "unknown name: error text without a loaded catalog");
    ::std::assert_eq!(error.code(), 1, "unknown name: error code");
    ::std::assert!(error.usage(), "unknown name: error usage flag");
    let error = unsupported.expect_err("parse_input_flags(\"count_bytes,nolinks\") returned Ok");
    ::std::assert_eq!(error, ParseError::Unimplemented(String::from("nolinks")), "unimplemented name: error value");
    ::std::assert_eq!(error.to_string(), NOT_IMPLEMENTED, "unimplemented name: error text without a loaded catalog");
    ::std::assert_eq!(error.code(), 1, "unimplemented name: error code");
    ::std::assert!(!error.usage(), "unimplemented name: error usage flag");
    ::std::assert_eq!(subject, parser(mask_of(&["fullblock", "count_bytes"]), false), "parser after the calls");
    ''',
    'localized_rejections_name_the_item': r'''
    let _lang = LangGuard::set("C.UTF-8");
    let localized = ::uucore::locale::setup_localization("dd").is_ok();
    let mut subject = parser(0, false);
    let values = ["direct,not-a-flag", "Direct", "", "nolinks", "sync,text"];
    let results = values.map(|value| subject.parse_input_flags(value));
    ::std::assert!(localized, "setup_localization(\"dd\") failed");
    let expected = [
        (ParseError::FlagNoMatch(String::from("not-a-flag")), "invalid input flag: 'not-a-flag'"),
        (ParseError::FlagNoMatch(String::from("Direct")), "invalid input flag: 'Direct'"),
        (ParseError::FlagNoMatch(String::new()), "invalid input flag: ''"),
        (ParseError::Unimplemented(String::from("nolinks")), "feature not implemented on this system -> nolinks"),
        (ParseError::Unimplemented(String::from("text")), "feature not implemented on this system -> text"),
    ];
    for ((value, result), (error_value, text)) in values.into_iter().zip(results).zip(expected) {
        let error = result.expect_err("parse_input_flags returned Ok");
        ::std::assert_eq!(error, error_value, "{value:?}: error value");
        ::std::assert_eq!(error.to_string(), text, "{value:?}: localized error text");
    }
    ::std::assert_eq!(subject, parser(mask_of(&["direct", "sync"]), false), "parser after the calls");
    ''',
    'long_lists_and_long_names_are_handled_exactly': r'''
    let many = ::std::format!("{}skip_bytes", "nocache,".repeat(50_000));
    accepted(0, false, &many, mask_of(&["nocache", "skip_bytes"]), "50001 names");
    let mut known = setters();
    known.extend(IGNORED);
    let every_name = known.join(",");
    let repeated = ::std::vec![every_name.as_str(); 1000].join(",");
    accepted(0, true, &repeated, ALL & !NEVER_SET, "every setting and output flag name 1000 times");
    let long_name = "d".repeat(100_000);
    no_match(0, false, &long_name, &long_name, 0, "100000-byte unknown name");
    let long_item = "x".repeat(65_536);
    no_match(0, true, &::std::format!("direct,{long_item},nofollow"), &long_item, mask_of(&["direct"]),
        "65536-byte unknown name after direct");
    unimplemented(0, false, &::std::format!("{}text", "noatime,".repeat(10_000)), "text", mask_of(&["noatime"]),
        "unimplemented name after 10000 names");
    ''',
}
