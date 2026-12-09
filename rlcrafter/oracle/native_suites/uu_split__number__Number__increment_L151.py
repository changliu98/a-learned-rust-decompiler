"""Supplemental cases for uu_split::number::Number::increment."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/number.rs'
START = 4575
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// The text of `Overflow` while no localization is set up.
const OVERFLOW: &str = "split-error-overflow";

/// A fixed-width number holding exactly these fields.
fn fixed(radix: u8, width: usize, current: usize) -> Number {
    Number::FixedWidth(FixedWidthNumber { radix, width, current })
}

/// A dynamic-width number holding exactly these fields.
fn dynamic(radix: u8, current: usize) -> Number {
    Number::DynamicWidth(DynamicWidthNumber { radix, current })
}

/// The variant of `subject` and the fields it holds.
fn shape(subject: &Number) -> String {
    match subject {
        Number::FixedWidth(inner) => ::std::format!("FixedWidth(radix {}, width {}, current {})",
            inner.radix, inner.width, inner.current),
        Number::DynamicWidth(inner) => ::std::format!("DynamicWidth(radix {}, current {})", inner.radix, inner.current),
    }
}

/// One `Number::increment` call: `Ok(())` or the text of its error.
fn step(subject: &mut Number) -> ::std::result::Result<(), String> {
    subject.increment().map_err(|error| error.to_string())
}

/// One `Number::increment` of `subject`: the result and the shape afterwards.
fn stepped(mut subject: Number) -> (::std::result::Result<(), String>, String) {
    let result = step(&mut subject);
    (result, shape(&subject))
}

/// Asserts that one `Number::increment` of `before` returns `Ok(())` and leaves `after`.
fn check_next(before: Number, after: Number) {
    let label = shape(&before);
    ::std::assert_eq!(stepped(before), (Ok(()), shape(&after)), "Number::increment of {label}");
}

/// Asserts that one `Number::increment` of `subject` returns `Err(Overflow)` and changes nothing.
fn check_overflow(subject: Number) {
    let label = shape(&subject);
    ::std::assert_eq!(stepped(subject), (Err(String::from(OVERFLOW)), label.clone()), "Number::increment of {label}");
}

/// radix^width as a 128-bit value, or 2^64 once it exceeds every usize.
fn power_bound(radix: u8, width: usize) -> u128 {
    let limit = 1u128 << 64;
    if radix <= 1 {
        return if radix == 1 || width == 0 { 1 } else { 0 };
    }
    let mut power = 1u128;
    for _ in 0..width {
        power *= u128::from(radix);
        if power >= limit {
            return limit;
        }
    }
    power
}

/// The next value of a xorshift64 sequence.
fn advance(state: &mut u64) -> u64 {
    *state ^= *state << 13;
    *state ^= *state >> 7;
    *state ^= *state << 17;
    *state
}
'''
CASES = {
    'fixed_width_numbers_add_one_and_stay_fixed_width': r'''
    let first = stepped(fixed(10, 3, 41));
    ::std::assert_eq!(first, (Ok(()), shape(&fixed(10, 3, 42))),
        "Number::increment of FixedWidth(radix 10, width 3, current 41)");
    let table: [(u8, usize, usize); 12] = [
        (10, 3, 99), (10, 3, 998), (16, 4, 0xfff), (26, 3, 0), (26, 3, 675), (26, 3, 17_574),
        (2, 10, 1022), (255, 2, 65_023), (7, 3, 341), (10, 19, 9_999_999_999_999_999_998),
        (2, 64, usize::MAX - 1), (26, usize::MAX, 0),
    ];
    for (radix, width, current) in table {
        check_next(fixed(radix, width, current), fixed(radix, width, current + 1));
    }
    ''',
    'fixed_width_overflow_is_returned_and_keeps_the_number': r'''
    let first = stepped(fixed(10, 3, 999));
    ::std::assert_eq!(first, (Err(String::from(OVERFLOW)), shape(&fixed(10, 3, 999))),
        "Number::increment of FixedWidth(radix 10, width 3, current 999)");
    let table: [(u8, usize, usize); 10] = [
        (16, 4, 0xffff), (26, 3, 17_575), (2, 10, 1023), (255, 2, 65_024), (10, 19, 9_999_999_999_999_999_999),
        (26, 13, 2_481_152_873_203_736_575), (3, 40, 12_157_665_459_056_928_800), (10, 0, 0), (1, 4, 0),
        (10, 2, 150),
    ];
    for (radix, width, current) in table {
        check_overflow(fixed(radix, width, current));
    }
    ''',
    'fixed_width_at_usize_max_returns_overflow_for_every_radix_and_width': r'''
    let first = stepped(fixed(2, 64, usize::MAX));
    ::std::assert_eq!(first, (Err(String::from(OVERFLOW)), shape(&fixed(2, 64, usize::MAX))),
        "Number::increment of FixedWidth(radix 2, width 64, current 18446744073709551615)");
    let table: [(u8, usize); 7] = [(16, 16), (10, 20), (10, usize::MAX), (255, 9), (1, 3), (0, 3), (0, usize::MAX)];
    for (radix, width) in table {
        check_overflow(fixed(radix, width, usize::MAX));
    }
    let mut subject = fixed(10, 20, usize::MAX - 1);
    ::std::assert_eq!((step(&mut subject), shape(&subject)), (Ok(()), shape(&fixed(10, 20, usize::MAX))),
        "Number::increment of FixedWidth(radix 10, width 20, current 18446744073709551614)");
    ::std::assert_eq!((step(&mut subject), shape(&subject)), (Err(String::from(OVERFLOW)), shape(&fixed(10, 20, usize::MAX))),
        "second Number::increment of FixedWidth(radix 10, width 20) from 18446744073709551614");
    ''',
    'fixed_width_limits_at_every_decimal_hexadecimal_and_alphabetic_width': r'''
    let first = stepped(fixed(16, 15, (1 << 60) - 2));
    ::std::assert_eq!(first, (Ok(()), shape(&fixed(16, 15, (1 << 60) - 1))),
        "Number::increment of FixedWidth(radix 16, width 15, current 1152921504606846974)");
    for radix in [10u8, 16, 26] {
        for width in 1..=20 {
            let bound = power_bound(radix, width);
            let top = usize::try_from(bound - 1).unwrap();
            check_next(fixed(radix, width, top - 1), fixed(radix, width, top));
            check_overflow(fixed(radix, width, top));
        }
    }
    ''',
    'dynamic_width_numbers_add_one_for_every_start': r'''
    let first = stepped(dynamic(10, 89));
    ::std::assert_eq!(first, (Ok(()), shape(&dynamic(10, 90))), "Number::increment of DynamicWidth(radix 10, current 89)");
    for radix in [2u8, 3, 10, 16, 26, 36, 255] {
        for current in [0, 1, 89, 649, 989, 4079, 1 << 32, 1 << 63, usize::MAX - 1] {
            check_next(dynamic(radix, current), dynamic(radix, current + 1));
        }
    }
    ''',
    'dynamic_width_increment_does_not_depend_on_the_radix': r'''
    let first = stepped(dynamic(0, 5));
    ::std::assert_eq!(first, (Ok(()), shape(&dynamic(0, 6))), "Number::increment of DynamicWidth(radix 0, current 5)");
    for radix in 0..=255u8 {
        check_next(dynamic(radix, 0), dynamic(radix, 1));
        check_next(dynamic(radix, 41), dynamic(radix, 42));
        check_next(dynamic(radix, usize::MAX - 1), dynamic(radix, usize::MAX));
    }
    ''',
    'fixed_width_sequences_reach_every_value_once_then_overflow': r'''
    let mut subject = fixed(3, 2, 0);
    let first = step(&mut subject);
    ::std::assert_eq!((first, shape(&subject)), (Ok(()), shape(&fixed(3, 2, 1))),
        "Number::increment of FixedWidth(radix 3, width 2, current 0)");
    for radix in 2..=6u8 {
        for width in 0..=4 {
            let count = usize::try_from(power_bound(radix, width)).unwrap();
            let mut subject = fixed(radix, width, 0);
            for expected in 1..count {
                ::std::assert_eq!((step(&mut subject), shape(&subject)), (Ok(()), shape(&fixed(radix, width, expected))),
                    "Number::increment to {expected} with radix {radix}, width {width}");
            }
            for attempt in 1..=2 {
                ::std::assert_eq!((step(&mut subject), shape(&subject)),
                    (Err(String::from(OVERFLOW)), shape(&fixed(radix, width, count - 1))),
                    "Number::increment {attempt} past {} with radix {radix}, width {width}", count - 1);
            }
        }
    }
    ''',
    'dynamic_width_sequences_cross_digit_boundaries_in_digits_and_display': r'''
    let mut subject = dynamic(10, 9988);
    let first = step(&mut subject);
    ::std::assert_eq!((first, shape(&subject)), (Ok(()), shape(&dynamic(10, 9989))),
        "Number::increment of DynamicWidth(radix 10, current 9988)");
    ::std::assert_eq!((subject.digits(), subject.to_string()), (::std::vec![8, 9, 9, 9], String::from("998999")),
        "digits and display of DynamicWidth(radix 10, current 9989)");
    let sequences: [(u8, usize, &[(&[u8], &str)]); 3] = [
        (10, 9989, &[(&[0, 0, 0, 0, 0], "99900000"), (&[0, 0, 0, 0, 1], "99900001")]),
        (16, 65_518, &[(&[14, 15, 15, 15], "ffefff"), (&[0, 0, 0, 0, 0], "fff00000"), (&[0, 0, 0, 0, 1], "fff00001")]),
        (26, 17_548, &[(&[24, 25, 25], "zyzz"), (&[0, 0, 0, 0], "zzaaaa"), (&[0, 0, 0, 1], "zzaaab")]),
    ];
    for (radix, start, expected) in sequences {
        let mut subject = dynamic(radix, start);
        for (index, (digits, text)) in expected.iter().enumerate() {
            let current = start + index + 1;
            ::std::assert_eq!((step(&mut subject), shape(&subject)), (Ok(()), shape(&dynamic(radix, current))),
                "Number::increment of DynamicWidth(radix {radix}, current {})", current - 1);
            ::std::assert_eq!((subject.digits(), subject.to_string()), (digits.to_vec(), String::from(*text)),
                "digits and display of DynamicWidth(radix {radix}, current {current})");
        }
    }
    ''',
    'many_increments_accumulate_exactly': r'''
    let mut counter = dynamic(26, 0);
    let first = step(&mut counter);
    ::std::assert_eq!((first, shape(&counter)), (Ok(()), shape(&dynamic(26, 1))),
        "Number::increment of DynamicWidth(radix 26, current 0)");
    for count in 2..=100_000usize {
        ::std::assert_eq!(step(&mut counter), Ok(()), "Number::increment {count} of DynamicWidth(radix 26) from 0");
    }
    ::std::assert_eq!(shape(&counter), shape(&dynamic(26, 100_000)), "DynamicWidth(radix 26) after 100000 increments from 0");
    let mut bounded = fixed(10, 5, 0);
    for count in 1..=99_999usize {
        ::std::assert_eq!(step(&mut bounded), Ok(()), "Number::increment {count} of FixedWidth(radix 10, width 5) from 0");
    }
    ::std::assert_eq!((step(&mut bounded), shape(&bounded)), (Err(String::from(OVERFLOW)), shape(&fixed(10, 5, 99_999))),
        "Number::increment 100000 of FixedWidth(radix 10, width 5) from 0");
    ''',
    'pseudo_random_numbers_follow_the_successor_rule': r'''
    let first = stepped(fixed(37, 12, 6_582_952_005_840_035_279));
    ::std::assert_eq!(first, (Ok(()), shape(&fixed(37, 12, 6_582_952_005_840_035_280))),
        "Number::increment of FixedWidth(radix 37, width 12, current 6582952005840035279)");
    check_overflow(fixed(37, 12, 6_582_952_005_840_035_280));
    let mut state = 0x6a09_e667_f3bc_c909_u64;
    for _ in 0..20_000 {
        let draw = advance(&mut state);
        let bits = advance(&mut state);
        if draw >> 63 == 1 {
            let radix = (draw % 256) as u8;
            let current = ((bits >> ((draw >> 16) % 64)) as usize).min(usize::MAX - 1);
            check_next(dynamic(radix, current), dynamic(radix, current + 1));
            continue;
        }
        let radix = (draw % 255) as u8 + 1;
        let width = ((draw >> 8) % 70) as usize;
        let bound = power_bound(radix, width);
        let current = match (draw >> 61) % 4 {
            0 | 1 => (bits >> ((draw >> 16) % 64)) as usize,
            2 => usize::try_from((bound + u128::from(bits % 4)).saturating_sub(3)).unwrap_or(usize::MAX),
            _ => usize::MAX - (bits % 3) as usize,
        };
        match current.checked_add(1) {
            Some(next) if (next as u128) < bound => check_next(fixed(radix, width, current), fixed(radix, width, next)),
            _ => check_overflow(fixed(radix, width, current)),
        }
    }
    ''',
}
