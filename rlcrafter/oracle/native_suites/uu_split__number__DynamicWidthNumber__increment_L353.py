"""Supplemental cases for uu_split::number::DynamicWidthNumber::increment."""

PACKAGE = 'uu_split'
FILE = 'src/uu/split/src/number.rs'
START = 12486
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// The radix and current value a number holds.
fn fields(number: &DynamicWidthNumber) -> (u8, usize) {
    (number.radix, number.current)
}

/// `DynamicWidthNumber::new(radix, start)` after one increment.
fn incremented(radix: u8, start: usize) -> DynamicWidthNumber {
    let mut number = DynamicWidthNumber::new(radix, start);
    number.increment();
    number
}

/// The suffix text a number displays.
fn shown(number: &DynamicWidthNumber) -> ::std::string::String {
    ::std::format!("{number}")
}

/// Increments `number` once, then checks its radix, current value, digits and suffix.
fn step(number: &mut DynamicWidthNumber, radix: u8, current: usize, digits: &[u8], suffix: &str, label: &str) {
    number.increment();
    ::std::assert_eq!(fields(number), (radix, current), "{label}: radix and current");
    ::std::assert_eq!(number.digits(), digits, "{label}: digits");
    ::std::assert_eq!(shown(number), suffix, "{label}: suffix");
}

/// The text of a caught panic payload.
fn panic_text(payload: &(dyn ::std::any::Any + ::std::marker::Send)) -> ::std::string::String {
    match payload.downcast_ref::<&str>() {
        Some(text) => (*text).to_string(),
        None => payload.downcast_ref::<::std::string::String>().cloned().unwrap_or_default(),
    }
}
'''
CASES = {
    'adds_one_to_current_and_keeps_the_radix': r'''
    let number = incremented(10, 41);
    ::std::assert_eq!(fields(&number), (10, 42), "new(10, 41) incremented once");
    for (radix, start) in [
        (10u8, 0usize), (16, 0), (26, 0), (16, 0xff), (26, 25), (10, 89), (16, 239), (26, 649), (10, 1 << 40),
    ] {
        ::std::assert_eq!(fields(&incremented(radix, start)), (radix, start + 1), "new({radix}, {start}) incremented once");
    }
    ''',
    'keeps_every_radix_byte': r'''
    let number = incremented(0, 100);
    ::std::assert_eq!(fields(&number), (0, 101), "new(0, 100) incremented once");
    for radix in 0..=u8::MAX {
        ::std::assert_eq!(fields(&incremented(radix, 100)), (radix, 101), "new({radix}, 100) incremented once");
    }
    ''',
    'each_call_adds_exactly_one': r'''
    let mut number = DynamicWidthNumber::new(26, 0);
    number.increment();
    ::std::assert_eq!(fields(&number), (26, 1), "new(26, 0) after 1 increment");
    for count in 2..=5_000usize {
        number.increment();
        ::std::assert_eq!(fields(&number), (26, count), "new(26, 0) after {count} increments");
    }
    ''',
    'reaches_usize_max_from_below': r'''
    let mut number = DynamicWidthNumber::new(16, usize::MAX - 3);
    number.increment();
    ::std::assert_eq!(fields(&number), (16, usize::MAX - 2), "new(16, usize::MAX - 3) after 1 increment");
    number.increment();
    ::std::assert_eq!(fields(&number), (16, usize::MAX - 1), "new(16, usize::MAX - 3) after 2 increments");
    number.increment();
    ::std::assert_eq!(fields(&number), (16, usize::MAX), "new(16, usize::MAX - 3) after 3 increments");
    ''',
    'past_usize_max_panics_with_debug_assertions_and_wraps_to_zero_without': r'''
    let below = incremented(26, usize::MAX - 1);
    ::std::assert_eq!(fields(&below), (26, usize::MAX), "new(26, usize::MAX - 1) incremented once");
    let mut number = DynamicWidthNumber::new(26, usize::MAX);
    let outcome = ::std::panic::catch_unwind(::std::panic::AssertUnwindSafe(|| number.increment()))
        .map_err(|payload| panic_text(&*payload));
    if ::std::cfg!(debug_assertions) {
        ::std::assert_eq!(outcome, Err(::std::string::String::from("attempt to add with overflow")),
            "new(26, usize::MAX) increment with debug assertions");
        ::std::assert_eq!(fields(&number), (26, usize::MAX), "new(26, usize::MAX) after the panic");
    } else {
        ::std::assert_eq!(outcome, Ok(()), "new(26, usize::MAX) increment without debug assertions");
        ::std::assert_eq!(fields(&number), (26, 0), "new(26, usize::MAX) after the increment");
        ::std::assert_eq!(shown(&number), "aa", "new(26, usize::MAX) suffix after the increment");
    }
    ''',
    'crosses_into_the_fifth_hexadecimal_place': r'''
    let mut number = DynamicWidthNumber::new(16, 65_518);
    step(&mut number, 16, 65_519, &[14, 15, 15, 15], "ffefff", "new(16, 65518), increment 1");
    step(&mut number, 16, 65_520, &[0, 0, 0, 0, 0], "fff00000", "new(16, 65518), increment 2");
    step(&mut number, 16, 65_521, &[0, 0, 0, 0, 1], "fff00001", "new(16, 65518), increment 3");
    ''',
    'crosses_into_the_fourth_alphabetic_place': r'''
    let mut number = DynamicWidthNumber::new(26, 17_548);
    step(&mut number, 26, 17_549, &[24, 25, 25], "zyzz", "new(26, 17548), increment 1");
    step(&mut number, 26, 17_550, &[0, 0, 0, 0], "zzaaaa", "new(26, 17548), increment 2");
    step(&mut number, 26, 17_551, &[0, 0, 0, 1], "zzaaab", "new(26, 17548), increment 3");
    ''',
    'crosses_into_the_fifth_decimal_place': r'''
    let mut number = DynamicWidthNumber::new(10, 9_988);
    step(&mut number, 10, 9_989, &[8, 9, 9, 9], "998999", "new(10, 9988), increment 1");
    step(&mut number, 10, 9_990, &[0, 0, 0, 0, 0], "99900000", "new(10, 9988), increment 2");
    step(&mut number, 10, 9_991, &[0, 0, 0, 0, 1], "99900001", "new(10, 9988), increment 3");
    ''',
    'binary_digits_after_each_of_30_increments_from_zero': r'''
    let mut number = DynamicWidthNumber::new(2, 0);
    number.increment();
    ::std::assert_eq!(fields(&number), (2, 1), "new(2, 0) after 1 increment");
    ::std::assert_eq!(number.digits(), [0, 1], "new(2, 0) digits after 1 increment");
    let table: &[&[u8]] = &[
        &[0, 0, 0], &[0, 0, 1], &[0, 1, 0], &[0, 1, 1],
        &[0, 0, 0, 0], &[0, 0, 0, 1], &[0, 0, 1, 0], &[0, 0, 1, 1], &[0, 1, 0, 0], &[0, 1, 0, 1], &[0, 1, 1, 0], &[0, 1, 1, 1],
        &[0, 0, 0, 0, 0], &[0, 0, 0, 0, 1], &[0, 0, 0, 1, 0], &[0, 0, 0, 1, 1], &[0, 0, 1, 0, 0], &[0, 0, 1, 0, 1],
        &[0, 0, 1, 1, 0], &[0, 0, 1, 1, 1], &[0, 1, 0, 0, 0], &[0, 1, 0, 0, 1], &[0, 1, 0, 1, 0], &[0, 1, 0, 1, 1],
        &[0, 1, 1, 0, 0], &[0, 1, 1, 0, 1], &[0, 1, 1, 1, 0], &[0, 1, 1, 1, 1],
        &[0, 0, 0, 0, 0, 0],
    ];
    for (offset, digits) in table.iter().enumerate() {
        let count = offset + 2;
        number.increment();
        ::std::assert_eq!(fields(&number), (2, count), "new(2, 0) after {count} increments");
        ::std::assert_eq!(number.digits(), *digits, "new(2, 0) digits after {count} increments");
    }
    ''',
    'increments_through_number_return_ok_and_advance_the_suffix': r'''
    let mut inner = DynamicWidthNumber::new(10, 7);
    inner.increment();
    ::std::assert_eq!(fields(&inner), (10, 8), "new(10, 7) incremented once");
    let mut number = Number::DynamicWidth(inner);
    ::std::assert_eq!(number.to_string(), "08", "Number::DynamicWidth(new(10, 7)) after 1 increment");
    for (count, suffix) in [(2, "09"), (3, "10"), (4, "11"), (5, "12")] {
        ::std::assert!(::std::matches!(number.increment(), Ok(())), "Number::increment call {count}");
        ::std::assert_eq!(number.to_string(), suffix, "Number::DynamicWidth(new(10, 7)) after {count} increments");
    }
    ''',
}
