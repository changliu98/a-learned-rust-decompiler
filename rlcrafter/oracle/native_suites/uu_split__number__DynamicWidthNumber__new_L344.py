"""Supplemental cases for uu_split::number::DynamicWidthNumber::new."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/number.rs'
START = 12249
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// The radix and current value a number holds.
fn fields(number: &DynamicWidthNumber) -> (u8, usize) {
    (number.radix, number.current)
}

/// The suffix text a number displays.
fn shown(number: &DynamicWidthNumber) -> ::std::string::String {
    ::std::format!("{number}")
}
'''
CASES = {
    'holds_the_given_radix_and_start_for_the_suffix_radices': r'''
    let number = DynamicWidthNumber::new(16, 0xfeed);
    ::std::assert_eq!(fields(&number), (16, 0xfeed), "new(16, 0xfeed)");
    for (radix, start) in [
        (10u8, 0usize), (16, 0), (26, 0), (10, 1), (16, 1), (26, 1), (10, 89), (10, 90),
        (16, 239), (16, 240), (26, 649), (26, 650), (10, 12_345), (26, 99_999),
    ] {
        let number = DynamicWidthNumber::new(radix, start);
        ::std::assert_eq!(fields(&number), (radix, start), "new({radix}, {start})");
    }
    ''',
    'holds_every_radix_byte_without_validation': r'''
    let number = DynamicWidthNumber::new(0, 0);
    ::std::assert_eq!(fields(&number), (0, 0), "new(0, 0)");
    for radix in 0..=u8::MAX {
        for start in [0usize, 1, 5, 1 << 20] {
            let number = DynamicWidthNumber::new(radix, start);
            ::std::assert_eq!(fields(&number), (radix, start), "new({radix}, {start})");
        }
    }
    ''',
    'holds_starts_up_to_usize_max': r'''
    let number = DynamicWidthNumber::new(26, usize::MAX);
    ::std::assert_eq!(fields(&number), (26, usize::MAX), "new(26, usize::MAX)");
    for start in [usize::MAX - 1, 1 << 63, (1 << 63) - 1, 0x1_0000_0000, 0xffff_ffff, 0x8000_0000] {
        for radix in [10u8, 16, 26] {
            let number = DynamicWidthNumber::new(radix, start);
            ::std::assert_eq!(fields(&number), (radix, start), "new({radix}, {start:#x})");
        }
    }
    ''',
    'decimal_start_selects_the_first_suffix': r'''
    let number = DynamicWidthNumber::new(10, 45);
    ::std::assert_eq!(shown(&number), "45", "new(10, 45)");
    for (start, suffix) in [
        (2usize, "02"), (88, "88"), (99, "9009"), (100, "9010"), (500, "9410"), (1_000, "990010"),
        (9_988, "998998"), (9_990, "99900000"), (123_456, "9999023466"),
    ] {
        ::std::assert_eq!(shown(&DynamicWidthNumber::new(10, start)), suffix, "new(10, {start})");
    }
    ''',
    'hexadecimal_start_selects_the_first_suffix': r'''
    let number = DynamicWidthNumber::new(16, 0xab);
    ::std::assert_eq!(shown(&number), "ab", "new(16, 0xab)");
    for (start, suffix) in [
        (10usize, "0a"), (238, "ee"), (250, "f00a"), (4_000, "feb0"), (65_518, "ffeffe"),
        (65_520, "fff00000"), (1 << 32, "fffffff000000010"),
    ] {
        ::std::assert_eq!(shown(&DynamicWidthNumber::new(16, start)), suffix, "new(16, {start})");
    }
    ''',
    'alphabetic_start_selects_the_first_suffix': r'''
    let number = DynamicWidthNumber::new(26, 3);
    ::std::assert_eq!(shown(&number), "ad", "new(26, 3)");
    for (start, suffix) in [
        (100usize, "dw"), (676, "zaba"), (17_548, "zyzy"), (17_550, "zzaaaa"), (1_000_000, "zzzbexio"),
    ] {
        ::std::assert_eq!(shown(&DynamicWidthNumber::new(26, start)), suffix, "new(26, {start})");
    }
    ''',
    'start_equals_that_many_increments_from_zero': r'''
    let started = DynamicWidthNumber::new(3, 20);
    ::std::assert_eq!(fields(&started), (3, 20), "new(3, 20)");
    ::std::assert_eq!(started.digits(), [1, 1, 2], "new(3, 20) digits");
    for radix in [2u8, 3, 10, 16, 26] {
        let mut stepped = DynamicWidthNumber::new(radix, 0);
        for start in 0..=800usize {
            let started = DynamicWidthNumber::new(radix, start);
            ::std::assert_eq!(fields(&started), fields(&stepped), "new({radix}, {start}) against {start} increments");
            ::std::assert_eq!(started.digits(), stepped.digits(),
                "new({radix}, {start}) digits against {start} increments");
            ::std::assert_eq!(shown(&started), shown(&stepped), "new({radix}, {start}) suffix against {start} increments");
            stepped.increment();
        }
    }
    ''',
    'start_sets_the_digits_for_other_radices': r'''
    let number = DynamicWidthNumber::new(7, 41);
    ::std::assert_eq!(fields(&number), (7, 41), "new(7, 41)");
    ::std::assert_eq!(number.digits(), [5, 6], "new(7, 41) digits");
    let table: &[(u8, usize, &[u8])] = &[
        (2, 5, &[0, 1, 1]),
        (2, 6, &[0, 0, 0, 0]),
        (7, 42, &[0, 0, 0]),
        (36, 1_259, &[34, 35]),
        (36, 1_260, &[0, 0, 0]),
        (255, 256, &[1, 1]),
        (255, 64_769, &[253, 254]),
        (255, 64_770, &[0, 0, 0]),
    ];
    for &(radix, start, digits) in table {
        let number = DynamicWidthNumber::new(radix, start);
        ::std::assert_eq!(fields(&number), (radix, start), "new({radix}, {start})");
        ::std::assert_eq!(number.digits(), digits, "new({radix}, {start}) digits");
    }
    ''',
    'number_wrapping_a_new_value_shows_and_advances_from_its_start': r'''
    let inner = DynamicWidthNumber::new(16, 65_519);
    ::std::assert_eq!(fields(&inner), (16, 65_519), "new(16, 65519)");
    let mut number = Number::DynamicWidth(inner);
    ::std::assert_eq!(number.digits(), [14, 15, 15, 15], "Number::DynamicWidth(new(16, 65519)) digits");
    ::std::assert_eq!(number.to_string(), "ffefff", "Number::DynamicWidth(new(16, 65519)) suffix");
    ::std::assert!(::std::matches!(number.increment(), Ok(())), "Number::DynamicWidth(new(16, 65519)) increment");
    ::std::assert_eq!(number.digits(), [0, 0, 0, 0, 0], "digits after one increment");
    ::std::assert_eq!(number.to_string(), "fff00000", "suffix after one increment");
    ''',
}
