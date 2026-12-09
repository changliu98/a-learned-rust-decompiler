"""Supplemental cases for uu_dd::parseargs::Parser::parse_conv_flags."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/parseargs.rs'
START = 16399
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const NO_MATCH: &str = "dd-error-conv-flag-no-match";

/// The conv flag names, in the order of the `ConvFlags` fields they set.
const NAMES: [&str; 16] = [
    "ascii", "ebcdic", "ibm", "ucase", "lcase", "block", "unblock", "swab", "sync", "noerror",
    "sparse", "excl", "nocreat", "notrunc", "fdatasync", "fsync",
];

/// The mask with every conv flag set.
const ALL: u32 = 0xffff;

/// Characters for one-character edits: ASCII letters, digits, punctuation, blanks, a NUL byte,
/// and two- and four-byte UTF-8 characters. No comma, which separates names.
const EDIT_CHARACTERS: &str =
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-=.; \t\n\0\u{e9}\u{1f600}";

/// The conv flags whose fields are set where `mask` has the bit of their name's index in `NAMES`.
fn flags(mask: u32) -> ConvFlags {
    let bit = |index: u32| mask & (1 << index) != 0;
    ConvFlags {
        ascii: bit(0),
        ebcdic: bit(1),
        ibm: bit(2),
        ucase: bit(3),
        lcase: bit(4),
        block: bit(5),
        unblock: bit(6),
        swab: bit(7),
        sync: bit(8),
        noerror: bit(9),
        sparse: bit(10),
        excl: bit(11),
        nocreat: bit(12),
        notrunc: bit(13),
        fdatasync: bit(14),
        fsync: bit(15),
    }
}

/// The bit of a conv flag name, or `None` for any other text.
fn bit_of(name: &str) -> Option<u32> {
    NAMES.iter().position(|known| *known == name).map(|index| 1 << index)
}

/// The mask of a list of conv flag names.
fn mask_of(names: &[&str]) -> u32 {
    names.iter().fold(0, |mask, name| {
        mask | bit_of(name).unwrap_or_else(|| ::std::panic!("{name:?} is not a conv flag name"))
    })
}

/// The original's result and conv flags for `value` from `start`: every name before the first
/// item that is not a name is set, and that item is reported.
fn model(start: u32, value: &str) -> (Result<(), ParseError>, u32) {
    let mut mask = start;
    for item in value.split(',') {
        match bit_of(item) {
            Some(bit) => mask |= bit,
            None => return (Err(ParseError::ConvFlagNoMatch(item.to_string())), mask),
        }
    }
    (Ok(()), mask)
}

/// A parser holding the conv flags of `conv`; when `populated`, every other field is away from its default.
fn parser(conv: u32, populated: bool) -> Parser {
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
        conv: flags(conv),
        is_conv_specified: populated,
        iflag: IFlags { sync: populated, fullblock: populated, ..IFlags::default() },
        oflag: OFlags { sync: populated, append: populated, ..OFlags::default() },
        status: populated.then_some(StatusLevel::Noxfer),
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

/// Compares a call's result and the parser it left with the expected result and conv flags `end`.
#[allow(clippy::too_many_arguments)]
fn compare(subject: &Parser, result: Result<(), ParseError>, expected: Result<(), ParseError>, end: u32,
           start: u32, populated: bool, value: &str, label: &str) {
    let call = || ::std::format!("{label}: parse_conv_flags({}) on a {} parser with conv flags {start:#06x}",
        brief(::std::format!("{value:?}")), if populated { "populated" } else { "default" });
    ::std::assert!(result == expected, "{}: returned {}; expected {}", call(),
        brief(::std::format!("{result:?}")), brief(::std::format!("{expected:?}")));
    ::std::assert_eq!(subject.conv, flags(end), "{}: conv flags", call());
    ::std::assert_eq!(*subject, parser(end, populated), "{}: parser fields", call());
}

/// Calls parse_conv_flags(value) on parser(start, populated); requires `expected` and the conv flags `end`.
fn check(start: u32, populated: bool, value: &str, expected: Result<(), ParseError>, end: u32, label: &str) {
    let mut subject = parser(start, populated);
    let result = subject.parse_conv_flags(value);
    compare(&subject, result, expected, end, start, populated, value, label);
}

/// Calls parse_conv_flags(value) on parser(start, populated); requires what `model` gives.
fn check_model(start: u32, populated: bool, value: &str, label: &str) {
    let mut subject = parser(start, populated);
    let result = subject.parse_conv_flags(value);
    let (expected, end) = model(start, value);
    compare(&subject, result, expected, end, start, populated, value, label);
}

fn accepted(start: u32, populated: bool, value: &str, end: u32, label: &str) {
    check(start, populated, value, Ok(()), end, label);
}

fn rejected(start: u32, populated: bool, value: &str, item: &str, end: u32, label: &str) {
    check(start, populated, value, Err(ParseError::ConvFlagNoMatch(item.to_string())), end, label);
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
    'each_name_sets_only_its_own_field': r'''
    for (index, name) in NAMES.iter().enumerate() {
        accepted(0, false, name, 1 << index, "one name on a default parser");
        accepted(0, true, name, 1 << index, "one name on a populated parser");
    }
    ''',
    'names_already_set_stay_set_and_other_fields_are_kept': r'''
    for start in [ALL, 0xaaaa, 0x5555, 0x00ff, 0xff00] {
        for (index, name) in NAMES.iter().enumerate() {
            accepted(start, false, name, start | 1 << index, "one name on a parser with conv flags set");
            accepted(start, true, name, start | 1 << index, "one name on a populated parser with conv flags set");
        }
    }
    ''',
    'comma_lists_set_the_union_of_their_names_in_any_order': r'''
    let mut reversed = NAMES;
    reversed.reverse();
    accepted(0, false, &reversed.join(","), ALL, "every name in reverse order");
    for shift in 1..NAMES.len() {
        let mut rotated = NAMES;
        rotated.rotate_left(shift);
        accepted(0, true, &rotated.join(","), ALL, "every name, rotated");
    }
    for name in NAMES {
        accepted(0, false, &[name, name, name].join(","), mask_of(&[name]), "one name three times");
    }
    let mut sequence = Sequence(0x9e37_79b9_7f4a_7c15);
    for round in 0..400 {
        let start = (sequence.step() & u64::from(ALL)) as u32;
        let mut names: Vec<&str> = NAMES.iter().copied().filter(|_| sequence.step() % 3 == 0).collect();
        names.push(NAMES[round % NAMES.len()]);
        for index in (1..names.len()).rev() {
            let other = (sequence.step() % (index as u64 + 1)) as usize;
            names.swap(index, other);
        }
        let repeated = names[(sequence.step() % names.len() as u64) as usize];
        names.push(repeated);
        accepted(start, round % 2 == 1, &names.join(","), start | mask_of(&names), "shuffled list with a repeated name");
    }
    ''',
    'calls_accumulate_and_a_rejected_list_keeps_the_names_before_it': r'''
    let mut subject = parser(0, true);
    let steps: [(&str, Option<&str>, &[&str]); 9] = [
        ("ascii", None, &["ascii"]),
        ("ucase,block", None, &["ascii", "ucase", "block"]),
        ("ascii,ascii", None, &["ascii", "ucase", "block"]),
        ("swab,not-a-flag,sync", Some("not-a-flag"), &["ascii", "ucase", "block", "swab"]),
        ("sync", None, &["ascii", "ucase", "block", "swab", "sync"]),
        ("", Some(""), &["ascii", "ucase", "block", "swab", "sync"]),
        ("ebcdic,ibm,lcase,unblock,noerror,sparse,excl,nocreat,notrunc,fdatasync,fsync", None, &NAMES),
        ("BLOCK", Some("BLOCK"), &NAMES),
        ("block,unblock", None, &NAMES),
    ];
    for (value, item, set) in steps {
        let result = subject.parse_conv_flags(value);
        let expected = item.map_or(Ok(()), |item| Err(ParseError::ConvFlagNoMatch(item.to_string())));
        ::std::assert_eq!(result, expected, "parse_conv_flags({value:?}) after the earlier calls: result");
        ::std::assert_eq!(subject, parser(mask_of(set), true), "parse_conv_flags({value:?}) after the earlier calls: parser");
    }
    ''',
    'unknown_names_are_reported_exactly_and_change_nothing': r'''
    for item in [
        "ASCII", "Ebcdic", "IBM", "uCase", "LCASE", "Block", "UNBLOCK", "Swab", "SYNC", "NoError",
        " ascii", "ebcdic ", "\tibm", "ucase\n", "lcase\0", "\0block", " unblock ", "swab\r",
        "syncc", "noerr", "noerrors", "sparse=1", "excl=", "=excl", "conv=nocreat", "nocreate",
        "creat", "trunc", "no_trunc", "notrunc!", "fdata_sync", "fdatasync2", "f_sync", "f-sync",
        "ascii;ebcdic", "ascii ebcdic", "ascii|ebcdic", "ascii+ebcdic", "unblocked", "blocks",
        "fullblock", "count_bytes", "skip_bytes", "seek_bytes", "append", "direct", "directory",
        "dsync", "nocache", "nonblock", "noatime", "noctty", "nofollow", "cio", "nolinks", "binary",
        "text", "none", "noxfer", "progress", "\0", " ", "a\u{301}scii", "\u{e9}bcdic",
        "\u{ff41}scii", "sp\u{430}rse", "\u{1f600}",
    ] {
        rejected(0, false, item, item, 0, "unknown name on a default parser");
        rejected(0x0f0f, true, item, item, 0x0f0f, "unknown name on a populated parser");
    }
    ''',
    'one_character_edits_of_every_name_are_classified_exactly': r'''
    for name in NAMES {
        for variant in one_edit_away(name) {
            let label = ::std::format!("one edit away from {name:?}");
            check_model(0, false, &variant, &label);
            check_model(0x5a5a, true, &variant, &label);
        }
    }
    ''',
    'empty_items_are_rejected_where_they_occur': r'''
    rejected(0, false, "", "", 0, "empty value");
    rejected(0, true, ",", "", 0, "a lone comma");
    rejected(0, false, ",,,", "", 0, "commas only");
    rejected(0, false, ",ascii", "", 0, "leading comma");
    rejected(0, true, "ascii,", "", mask_of(&["ascii"]), "trailing comma");
    rejected(0, false, "ascii,,ebcdic", "", mask_of(&["ascii"]), "doubled comma");
    rejected(0, false, "ascii,ebcdic,", "", mask_of(&["ascii", "ebcdic"]), "trailing comma after two names");
    rejected(0, false, " ,ascii", " ", 0, "a space before the first comma");
    rejected(mask_of(&["fsync"]), true, ",fsync", "", mask_of(&["fsync"]), "leading comma on a parser with fsync set");
    rejected(ALL, true, "sync,", "", ALL, "trailing comma on a parser with every conv flag set");
    ''',
    'processing_stops_at_the_first_unknown_name': r'''
    for position in 0..=NAMES.len() {
        let unknown = ::std::format!("unknown{position}");
        let mut names: Vec<&str> = NAMES.to_vec();
        names.insert(position, &unknown);
        let value = names.join(",");
        let before = mask_of(&NAMES[..position]);
        rejected(0, false, &value, &unknown, before, "unknown name inside the list of every name");
        rejected(0, true, &value, &unknown, before, "unknown name inside the list of every name");
    }
    rejected(0, false, "bogus,also-bogus", "bogus", 0, "two unknown names");
    rejected(0, false, "ascii,bogus,ascii,ebcdic", "bogus", mask_of(&["ascii"]), "names after an unknown name");
    rejected(mask_of(&["fsync"]), true, "fsync,ASCII,ascii", "ASCII", mask_of(&["fsync"]),
        "upper-case name before its lower-case form");
    ''',
    'rejections_report_their_message_code_and_usage': r'''
    let mut subject = parser(0, false);
    let result = subject.parse_conv_flags("noerror,not-a-conversion");
    let error = result.expect_err("parse_conv_flags(\"noerror,not-a-conversion\") returned Ok");
    ::std::assert_eq!(error, ParseError::ConvFlagNoMatch(String::from("not-a-conversion")), "error value");
    ::std::assert_eq!(error.to_string(), NO_MATCH, "error text without a loaded catalog");
    ::std::assert_eq!(error.code(), 1, "error code");
    ::std::assert!(error.usage(), "error usage flag");
    ::std::assert_eq!(subject, parser(mask_of(&["noerror"]), false), "parser after the call");
    ''',
    'localized_rejection_names_the_unknown_item': r'''
    let _lang = LangGuard::set("C.UTF-8");
    let localized = ::uucore::locale::setup_localization("dd").is_ok();
    let mut subject = parser(0, false);
    let values = ["ascii,not-a-conversion", "ASCII", "", "sync,x y,ebcdic"];
    let results = values.map(|value| subject.parse_conv_flags(value));
    ::std::assert!(localized, "setup_localization(\"dd\") failed");
    let items = ["not-a-conversion", "ASCII", "", "x y"];
    for ((value, item), result) in values.into_iter().zip(items).zip(results) {
        let error = result.expect_err("parse_conv_flags returned Ok");
        ::std::assert_eq!(error, ParseError::ConvFlagNoMatch(item.to_string()), "{value:?}: error value");
        ::std::assert_eq!(error.to_string(), ::std::format!("invalid conversion: '{item}'"), "{value:?}: localized error text");
    }
    ::std::assert_eq!(subject, parser(mask_of(&["ascii", "sync"]), false), "parser after the calls");
    ''',
    'long_lists_and_long_names_are_handled_exactly': r'''
    let many = ::std::format!("{}fsync", "sync,".repeat(50_000));
    accepted(0, false, &many, mask_of(&["sync", "fsync"]), "50001 names");
    let every_name = NAMES.join(",");
    let repeated = ::std::vec![every_name.as_str(); 1000].join(",");
    accepted(0, true, &repeated, ALL, "every name 1000 times");
    let long_name = "a".repeat(100_000);
    rejected(0, false, &long_name, &long_name, 0, "100000-byte unknown name");
    let long_item = "x".repeat(65_536);
    rejected(0, true, &::std::format!("ascii,{long_item},ebcdic"), &long_item, mask_of(&["ascii"]),
        "65536-byte unknown name after ascii");
    rejected(0, false, &::std::format!("{}bogus", "noerror,".repeat(10_000)), "bogus", mask_of(&["noerror"]),
        "unknown name after 10000 names");
    ''',
}
