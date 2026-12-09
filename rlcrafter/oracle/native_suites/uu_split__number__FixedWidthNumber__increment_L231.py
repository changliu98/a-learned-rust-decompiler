"""Supplemental cases for uu_split::number::FixedWidthNumber::increment."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/number.rs'
START = 8211
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// The text of `Overflow` while no localization is set up.
const OVERFLOW: &str = "split-error-overflow";

/// A number holding exactly these fields.
fn with_fields(radix: u8, width: usize, current: usize) -> FixedWidthNumber {
    FixedWidthNumber { radix, width, current }
}

/// The fields `subject` holds.
fn fields(subject: &FixedWidthNumber) -> (u8, usize, usize) {
    (subject.radix, subject.width, subject.current)
}

/// One `increment` call: `Ok(())` or the text of its error.
fn step(subject: &mut FixedWidthNumber) -> ::std::result::Result<(), String> {
    subject.increment().map_err(|error| error.to_string())
}

/// One `increment` of a number holding these fields: the result and the fields afterwards.
fn stepped(radix: u8, width: usize, current: usize) -> (::std::result::Result<(), String>, (u8, usize, usize)) {
    let mut subject = with_fields(radix, width, current);
    let result = step(&mut subject);
    (result, fields(&subject))
}

/// Asserts that one `increment` returns `Ok(())` and adds one to `current` only.
fn check_next(radix: u8, width: usize, current: usize) {
    ::std::assert_eq!(stepped(radix, width, current), (Ok(()), (radix, width, current + 1)),
        "increment of radix {radix}, width {width}, current {current}");
}

/// Asserts that one `increment` returns `Err(Overflow)` and leaves every field unchanged.
fn check_overflow(radix: u8, width: usize, current: usize) {
    ::std::assert_eq!(stepped(radix, width, current), (Err(String::from(OVERFLOW)), (radix, width, current)),
        "increment of radix {radix}, width {width}, current {current}");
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
    'increment_adds_one_and_keeps_radix_and_width': r'''
    let first = stepped(10, 3, 41);
    ::std::assert_eq!(first, (Ok(()), (10, 3, 42)), "increment of radix 10, width 3, current 41");
    let table: [(u8, usize, usize); 15] = [
        (10, 3, 9), (10, 3, 99), (10, 3, 998), (16, 4, 0xfff), (16, 4, 0xfffe), (26, 3, 0),
        (26, 3, 675), (26, 3, 17_574), (2, 10, 511), (2, 10, 1022), (255, 2, 254),
        (255, 2, 65_023), (7, 3, 341), (36, 2, 1294), (10, 19, 9_999_999_999_999_999_998),
    ];
    for (radix, width, current) in table {
        check_next(radix, width, current);
    }
    ''',
    'increment_of_the_largest_value_returns_overflow_and_keeps_the_number': r'''
    let first = stepped(10, 3, 999);
    ::std::assert_eq!(first, (Err(String::from(OVERFLOW)), (10, 3, 999)), "increment of radix 10, width 3, current 999");
    let table: [(u8, usize, usize); 13] = [
        (16, 4, 0xffff), (26, 3, 17_575), (2, 10, 1023), (255, 2, 65_024), (7, 3, 342), (36, 2, 1295),
        (10, 19, 9_999_999_999_999_999_999), (16, 15, (1 << 60) - 1), (26, 13, 2_481_152_873_203_736_575),
        (2, 63, (1 << 63) - 1), (3, 40, 12_157_665_459_056_928_800), (128, 9, (1 << 63) - 1),
        (255, 8, 17_878_103_347_812_890_624),
    ];
    for (radix, width, current) in table {
        check_overflow(radix, width, current);
    }
    ''',
    'repeated_overflow_keeps_returning_overflow': r'''
    let mut subject = with_fields(26, 2, 675);
    let first = step(&mut subject);
    ::std::assert_eq!((first, fields(&subject)), (Err(String::from(OVERFLOW)), (26, 2, 675)),
        "first increment of radix 26, width 2, current 675");
    for attempt in 2..=4 {
        ::std::assert_eq!((step(&mut subject), fields(&subject)), (Err(String::from(OVERFLOW)), (26, 2, 675)),
            "increment {attempt} of radix 26, width 2, current 675");
    }
    ::std::assert_eq!(subject.to_string(), "zz", "display after the refused increments");
    let mut top = with_fields(10, 20, usize::MAX - 1);
    ::std::assert_eq!((step(&mut top), fields(&top)), (Ok(()), (10, 20, usize::MAX)),
        "increment of radix 10, width 20, current 18446744073709551614");
    for attempt in 1..=3 {
        ::std::assert_eq!((step(&mut top), fields(&top)), (Err(String::from(OVERFLOW)), (10, 20, usize::MAX)),
            "increment {attempt} of radix 10, width 20, current 18446744073709551615");
    }
    ''',
    'increment_at_usize_max_returns_overflow_for_every_radix_and_width': r'''
    let first = stepped(2, 64, usize::MAX);
    ::std::assert_eq!(first, (Err(String::from(OVERFLOW)), (2, 64, usize::MAX)),
        "increment of radix 2, width 64, current 18446744073709551615");
    let table: [(u8, usize); 10] = [
        (16, 16), (26, 14), (255, 9), (3, 41), (2, usize::MAX), (26, usize::MAX), (1, 5), (0, 0), (0, 3),
        (0, usize::MAX),
    ];
    for (radix, width) in table {
        check_overflow(radix, width, usize::MAX);
    }
    ''',
    'increment_below_usize_max_reaches_usize_max': r'''
    let first = stepped(2, 64, usize::MAX - 1);
    ::std::assert_eq!(first, (Ok(()), (2, 64, usize::MAX)),
        "increment of radix 2, width 64, current 18446744073709551614");
    let table: [(u8, usize); 8] = [(16, 16), (26, 14), (255, 9), (3, 41), (10, 20), (128, 10), (36, 13), (10, usize::MAX)];
    for (radix, width) in table {
        check_next(radix, width, usize::MAX - 1);
    }
    ''',
    'every_value_of_small_radices_and_widths_is_reached_once_then_overflow': r'''
    let mut subject = with_fields(2, 1, 0);
    let first = step(&mut subject);
    ::std::assert_eq!((first, fields(&subject)), (Ok(()), (2, 1, 1)), "increment of radix 2, width 1, current 0");
    for radix in 2..=7u8 {
        for width in 0..=5 {
            let count = usize::try_from(power_bound(radix, width)).unwrap();
            let mut subject = with_fields(radix, width, 0);
            for expected in 1..count {
                ::std::assert_eq!((step(&mut subject), fields(&subject)), (Ok(()), (radix, width, expected)),
                    "increment to {expected} with radix {radix}, width {width}");
            }
            for attempt in 1..=2 {
                ::std::assert_eq!((step(&mut subject), fields(&subject)),
                    (Err(String::from(OVERFLOW)), (radix, width, count - 1)),
                    "increment {attempt} past {} with radix {radix}, width {width}", count - 1);
            }
        }
    }
    ''',
    'zero_width_numbers_never_increment': r'''
    let first = stepped(10, 0, 0);
    ::std::assert_eq!(first, (Err(String::from(OVERFLOW)), (10, 0, 0)), "increment of radix 10, width 0, current 0");
    for radix in 0..=255u8 {
        for current in [0, 1, 9, usize::MAX - 1, usize::MAX] {
            check_overflow(radix, 0, current);
        }
    }
    ''',
    'radix_one_numbers_never_increment': r'''
    let first = stepped(1, 1, 0);
    ::std::assert_eq!(first, (Err(String::from(OVERFLOW)), (1, 1, 0)), "increment of radix 1, width 1, current 0");
    for width in [0, 2, 3, 64, 1000, 100_000] {
        for current in [0, 1, 7, usize::MAX] {
            check_overflow(1, width, current);
        }
    }
    ''',
    'numbers_already_past_their_width_stay_unchanged': r'''
    let first = stepped(10, 2, 100);
    ::std::assert_eq!(first, (Err(String::from(OVERFLOW)), (10, 2, 100)), "increment of radix 10, width 2, current 100");
    let table: [(u8, usize, usize); 9] = [
        (10, 2, 150), (10, 1, 42), (26, 1, 26), (16, 2, 1000), (2, 3, 8), (2, 3, 1 << 40), (255, 1, 300),
        (26, 13, usize::MAX - 1), (10, 19, usize::MAX - 1),
    ];
    for (radix, width, current) in table {
        check_overflow(radix, width, current);
    }
    ''',
    'widths_beyond_the_largest_power_increment_every_value_below_usize_max': r'''
    let first = stepped(26, usize::MAX, 0);
    ::std::assert_eq!(first, (Ok(()), (26, usize::MAX, 1)), "increment of radix 26, width 18446744073709551615, current 0");
    for radix in [2u8, 3, 10, 16, 26, 36, 128, 255] {
        for width in [64, 1 << 32, (1 << 32) + 3, usize::MAX] {
            for current in [0, 1, 12_345, 1 << 32, 1 << 63, usize::MAX - 2] {
                check_next(radix, width, current);
            }
        }
    }
    ''',
    'display_and_digits_follow_each_increment': r'''
    let mut subject = with_fields(26, 3, 674);
    let first = step(&mut subject);
    ::std::assert_eq!(first, Ok(()), "increment of radix 26, width 3, current 674");
    ::std::assert_eq!((subject.to_string(), subject.digits()), (String::from("azz"), ::std::vec![0, 25, 25]),
        "radix 26, width 3, current 675");
    ::std::assert_eq!(step(&mut subject), Ok(()), "increment of radix 26, width 3, current 675");
    ::std::assert_eq!((subject.to_string(), subject.digits()), (String::from("baa"), ::std::vec![1, 0, 0]),
        "radix 26, width 3, current 676");
    let mut decimal = with_fields(10, 4, 1998);
    let expected: [(&str, &[u8]); 2] = [("1999", &[1, 9, 9, 9]), ("2000", &[2, 0, 0, 0])];
    for (text, digits) in expected {
        ::std::assert_eq!(step(&mut decimal), Ok(()), "increment of radix 10, width 4 to {text}");
        ::std::assert_eq!((decimal.to_string(), decimal.digits()), (String::from(text), digits.to_vec()),
            "radix 10, width 4 after the increment to {text}");
    }
    let mut hexadecimal = with_fields(16, 3, 0xffe);
    ::std::assert_eq!(step(&mut hexadecimal), Ok(()), "increment of radix 16, width 3, current 4094");
    ::std::assert_eq!((hexadecimal.to_string(), hexadecimal.digits()), (String::from("fff"), ::std::vec![15, 15, 15]),
        "radix 16, width 3, current 4095");
    ::std::assert_eq!(step(&mut hexadecimal), Err(String::from(OVERFLOW)), "increment of radix 16, width 3, current 4095");
    ::std::assert_eq!((hexadecimal.to_string(), hexadecimal.digits()), (String::from("fff"), ::std::vec![15, 15, 15]),
        "radix 16, width 3, current 4095 after the refused increment");
    ''',
    'pseudo_random_numbers_follow_the_radix_power_limit': r'''
    let first = stepped(37, 12, 6_582_952_005_840_035_279);
    ::std::assert_eq!(first, (Ok(()), (37, 12, 6_582_952_005_840_035_280)),
        "increment of radix 37, width 12, current 6582952005840035279");
    check_overflow(37, 12, 6_582_952_005_840_035_280);
    let mut state = 0xd1b5_4a32_d192_ed03_u64;
    for _ in 0..20_000 {
        let draw = advance(&mut state);
        let bits = advance(&mut state);
        let radix = (draw % 255) as u8 + 1;
        let width = ((draw >> 8) % 70) as usize;
        let bound = power_bound(radix, width);
        let current = match draw >> 62 {
            0 | 1 => (bits >> ((draw >> 16) % 64)) as usize,
            2 => usize::try_from((bound + u128::from(bits % 4)).saturating_sub(3)).unwrap_or(usize::MAX),
            _ => usize::MAX - (bits % 3) as usize,
        };
        let expected = match current.checked_add(1) {
            Some(next) if (next as u128) < bound => (Ok(()), (radix, width, next)),
            _ => (Err(String::from(OVERFLOW)), (radix, width, current)),
        };
        ::std::assert_eq!(stepped(radix, width, current), expected,
            "increment of radix {radix}, width {width}, current {current}");
    }
    ''',
}
