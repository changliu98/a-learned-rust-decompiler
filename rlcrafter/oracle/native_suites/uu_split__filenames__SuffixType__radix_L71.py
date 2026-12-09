"""Supplemental cases for uu_split::filenames::SuffixType::radix.

The three variants are the whole input domain, so each case covers all of them.
"""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/filenames.rs'
START = 1946
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use crate::strategy::Strategy;
use ::clap::ArgMatches;

const VARIANTS: [(&str, SuffixType); 3] = [
    ("Alphabetic", SuffixType::Alphabetic),
    ("Decimal", SuffixType::Decimal),
    ("Hexadecimal", SuffixType::Hexadecimal),
];

/// `split ARGS...` parsed by the utility's own command.
fn split_args(args: &[&str]) -> ArgMatches {
    let mut argv = ::std::vec!["split"];
    argv.extend_from_slice(args);
    match crate::uu_app().try_get_matches_from(&argv) {
        Ok(matches) => matches,
        Err(error) => ::std::panic!("{argv:?} did not parse: {error}"),
    }
}
'''
CASES = {
    'each_variant_returns_its_radix_through_a_function_pointer': r'''
    let radix: fn(SuffixType) -> u8 = SuffixType::radix;
    let got: Vec<(&str, u8)> = VARIANTS.iter()
        .map(|&(name, stype)| (name, radix(::std::hint::black_box(stype))))
        .collect();
    ::std::assert_eq!(got, [("Alphabetic", 26), ("Decimal", 10), ("Hexadecimal", 16)], "radix of each variant");
    ''',
    'stored_values_give_the_same_radix_on_every_call': r'''
    let stored: Vec<SuffixType> = [2, 0, 1, 1, 2, 0].iter().map(|&index| VARIANTS[index].1).collect();
    let first: Vec<u8> = stored.iter().map(|stype| stype.radix()).collect();
    let second: Vec<u8> = stored.iter().rev().map(|stype| ::std::hint::black_box(*stype).radix()).collect();
    ::std::assert_eq!(first, [16, 26, 10, 10, 16, 26], "radix of each stored value");
    ::std::assert_eq!(second, [26, 16, 10, 10, 26, 16], "radix of each stored value, in reverse order");
    ''',
    'radix_of_the_suffix_type_each_option_selects': r'''
    let rows: [(&[&str], u8); 8] = [
        (&[], 26),
        (&["-d"], 10),
        (&["-x"], 16),
        (&["--numeric-suffixes=3"], 10),
        (&["--hex-suffixes=3"], 16),
        (&["-d", "-x"], 16),
        (&["-x", "-d"], 10),
        (&["--hex-suffixes", "--numeric-suffixes"], 10),
    ];
    for (args, expected) in rows {
        let suffix = match Suffix::from(&split_args(args), &Strategy::Lines(1000)) {
            Ok(suffix) => suffix,
            Err(error) => ::std::panic!("{args:?}: {error:?}"),
        };
        ::std::assert_eq!(suffix.stype.radix(), expected, "radix of the suffix type after {args:?}");
    }
    ''',
}
