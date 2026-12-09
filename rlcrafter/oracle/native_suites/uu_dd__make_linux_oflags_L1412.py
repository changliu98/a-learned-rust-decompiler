"""Supplemental cases for uu_dd::make_linux_oflags."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 50190
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

/// OFlags field names in declaration order: bit `i` of a mask sets field `i`.
const FIELDS: [&str; 15] = [
    "append", "cio", "direct", "directory", "dsync", "sync", "nocache", "nonblock",
    "noatime", "noctty", "nofollow", "nolinks", "binary", "text", "seek_bytes",
];

/// The fields with an open(2) flag, and that flag.
const MAPPED: [(&str, ::libc::c_int); 9] = [
    ("append", ::libc::O_APPEND),
    ("direct", ::libc::O_DIRECT),
    ("directory", ::libc::O_DIRECTORY),
    ("dsync", ::libc::O_DSYNC),
    ("noatime", ::libc::O_NOATIME),
    ("noctty", ::libc::O_NOCTTY),
    ("nofollow", ::libc::O_NOFOLLOW),
    ("nonblock", ::libc::O_NONBLOCK),
    ("sync", ::libc::O_SYNC),
];

/// The fields without an open(2) flag.
const UNMAPPED: [&str; 6] = ["cio", "nocache", "nolinks", "binary", "text", "seek_bytes"];

fn flags(mask: u32) -> OFlags {
    let set = |field: u32| mask & (1 << field) != 0;
    OFlags {
        append: set(0),
        cio: set(1),
        direct: set(2),
        directory: set(3),
        dsync: set(4),
        sync: set(5),
        nocache: set(6),
        nonblock: set(7),
        noatime: set(8),
        noctty: set(9),
        nofollow: set(10),
        nolinks: set(11),
        binary: set(12),
        text: set(13),
        seek_bytes: set(14),
    }
}

fn mask_of(names: &[&str]) -> u32 {
    let mut mask = 0;
    for name in names {
        match FIELDS.iter().position(|field| field == name) {
            Some(index) => mask |= 1 << index,
            None => ::std::panic!("OFlags has no field {name}"),
        }
    }
    mask
}

fn field_names(mask: u32) -> String {
    let set: Vec<&str> = (0..FIELDS.len()).filter(|&index| mask & (1 << index) != 0).map(|index| FIELDS[index]).collect();
    if set.is_empty() { String::from("no field set") } else { set.join("+") }
}

fn expect(mask: u32, expected: Option<::libc::c_int>) {
    ::std::assert_eq!(make_linux_oflags(&flags(mask)), expected, "OFlags with {}", field_names(mask));
}
'''
CASES = {
    'each_mapped_field_alone_gives_its_open_flag': r'''
    ::std::assert_eq!(make_linux_oflags(&OFlags { append: true, ..OFlags::default() }), Some(::libc::O_APPEND),
        "OFlags with append");
    for (name, flag) in MAPPED {
        expect(mask_of(&[name]), Some(flag));
    }
    for (name, value) in [
        ("append", 0o2000),
        ("direct", 0o40000),
        ("directory", 0o200000),
        ("dsync", 0o10000),
        ("noatime", 0o1000000),
        ("noctty", 0o400),
        ("nofollow", 0o400000),
        ("nonblock", 0o4000),
        ("sync", 0o4010000),
    ] {
        expect(mask_of(&[name]), Some(value));
    }
    ''',
    'fields_without_an_open_flag_give_none': r'''
    ::std::assert_eq!(make_linux_oflags(&OFlags { seek_bytes: true, ..OFlags::default() }), None, "OFlags with seek_bytes");
    for name in UNMAPPED {
        expect(mask_of(&[name]), None);
    }
    for (index, first) in UNMAPPED.iter().enumerate() {
        for second in &UNMAPPED[index + 1..] {
            expect(mask_of(&[*first, *second]), None);
        }
    }
    expect(mask_of(&UNMAPPED), None);
    ''',
    'fields_without_an_open_flag_leave_the_result_unchanged': r'''
    ::std::assert_eq!(
        make_linux_oflags(&OFlags { append: true, cio: true, seek_bytes: true, ..OFlags::default() }),
        Some(::libc::O_APPEND), "OFlags with append+cio+seek_bytes");
    for (mapped, flag) in MAPPED {
        for unmapped in UNMAPPED {
            expect(mask_of(&[mapped, unmapped]), Some(flag));
        }
        expect(mask_of(&[mapped]) | mask_of(&UNMAPPED), Some(flag));
    }
    ''',
    'sync_gives_o_sync_which_contains_the_o_dsync_bit': r'''
    ::std::assert_eq!(make_linux_oflags(&OFlags { sync: true, ..OFlags::default() }), Some(0o4010000), "OFlags with sync");
    expect(mask_of(&["dsync"]), Some(0o10000));
    expect(mask_of(&["sync", "dsync"]), Some(0o4010000));
    expect(mask_of(&["sync", "dsync", "append"]), Some(0o4012000));
    expect(mask_of(&["dsync", "append"]), Some(0o12000));
    expect(mask_of(&["sync", "nonblock"]), Some(0o4014000));
    expect(mask_of(&["sync", "nolinks", "text"]), Some(0o4010000));
    ''',
    'pairs_of_mapped_fields_give_the_bitwise_or_of_their_flags': r'''
    ::std::assert_eq!(make_linux_oflags(&OFlags { nofollow: true, nonblock: true, ..OFlags::default() }),
        Some(::libc::O_NOFOLLOW | ::libc::O_NONBLOCK), "OFlags with nofollow+nonblock");
    for (index, (first, first_flag)) in MAPPED.iter().enumerate() {
        for (second, second_flag) in &MAPPED[index + 1..] {
            expect(mask_of(&[*first, *second]), Some(*first_flag | *second_flag));
        }
    }
    ''',
    'all_fields_together_give_every_mapped_flag': r'''
    ::std::assert_eq!(make_linux_oflags(&OFlags {
        append: true,
        cio: true,
        direct: true,
        directory: true,
        dsync: true,
        sync: true,
        nocache: true,
        nonblock: true,
        noatime: true,
        noctty: true,
        nofollow: true,
        nolinks: true,
        binary: true,
        text: true,
        seek_bytes: true,
    }), Some(0x17_5d00), "OFlags with every field");
    let every_mapped = ::libc::O_APPEND | ::libc::O_DIRECT | ::libc::O_DIRECTORY | ::libc::O_DSYNC
        | ::libc::O_NOATIME | ::libc::O_NOCTTY | ::libc::O_NOFOLLOW | ::libc::O_NONBLOCK | ::libc::O_SYNC;
    let mapped: Vec<&str> = MAPPED.iter().map(|(name, _)| *name).collect();
    expect(mask_of(&mapped), Some(every_mapped));
    expect(mask_of(&mapped), Some(0x17_5d00));
    expect(mask_of(&FIELDS), Some(every_mapped));
    ''',
    'every_subset_of_the_mapped_fields_gives_the_bitwise_or_of_their_flags': r'''
    ::std::assert_eq!(make_linux_oflags(&OFlags { append: true, directory: true, noatime: true, ..OFlags::default() }),
        Some(::libc::O_APPEND | ::libc::O_DIRECTORY | ::libc::O_NOATIME), "OFlags with append+directory+noatime");
    for subset in 0u32..1 << MAPPED.len() {
        let mut chosen = Vec::new();
        let mut bits = 0;
        for (index, (name, flag)) in MAPPED.iter().enumerate() {
            if subset & (1 << index) != 0 {
                chosen.push(*name);
                bits |= *flag;
            }
        }
        let expected = if bits == 0 { None } else { Some(bits) };
        expect(mask_of(&chosen), expected);
        expect(mask_of(&chosen) | mask_of(&UNMAPPED), expected);
    }
    ''',
    'every_combination_of_the_fifteen_fields': r'''
    ::std::assert_eq!(make_linux_oflags(&flags(0x7fff)), Some(0x17_5d00), "OFlags with every field");
    let table: Vec<(u32, ::libc::c_int)> = MAPPED.iter().map(|&(name, flag)| (mask_of(&[name]), flag)).collect();
    for mask in 0..1u32 << FIELDS.len() {
        let bits = table.iter().filter(|(bit, _)| mask & bit != 0).fold(0, |bits: ::libc::c_int, (_, flag)| bits | *flag);
        expect(mask, if bits == 0 { None } else { Some(bits) });
    }
    ''',
}
