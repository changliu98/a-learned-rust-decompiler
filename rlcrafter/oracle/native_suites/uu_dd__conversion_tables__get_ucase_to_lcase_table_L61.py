"""Supplemental cases for uu_dd::conversion_tables::get_ucase_to_lcase_table."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/conversion_tables.rs'
START = 2351
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;
use ::std::ffi::{CStr, CString, OsString};

const OTHER_CATEGORIES: [(&str, ::libc::c_int); 5] = [
    ("LC_NUMERIC", ::libc::LC_NUMERIC),
    ("LC_TIME", ::libc::LC_TIME),
    ("LC_COLLATE", ::libc::LC_COLLATE),
    ("LC_MONETARY", ::libc::LC_MONETARY),
    ("LC_MESSAGES", ::libc::LC_MESSAGES),
];

/// The name setlocale(category, NULL) reports.
fn locale_of(category: ::libc::c_int) -> Option<String> {
    let name = unsafe { ::libc::setlocale(category, ::std::ptr::null()) };
    if name.is_null() {
        return None;
    }
    Some(unsafe { CStr::from_ptr(name) }.to_string_lossy().into_owned())
}

fn set_variable(key: &str, value: Option<&str>) {
    match value {
        Some(value) => unsafe { ::std::env::set_var(key, value) },
        None => unsafe { ::std::env::remove_var(key) },
    }
}

/// Sets LC_ALL, LC_CTYPE and LANG; None removes the variable.
fn set_environment(lc_all: Option<&str>, lc_ctype: Option<&str>, lang: Option<&str>) {
    set_variable("LC_ALL", lc_all);
    set_variable("LC_CTYPE", lc_ctype);
    set_variable("LANG", lang);
}

/// setlocale(LC_ALL, name), and the name it reported.
fn set_all_categories(name: &str) -> Option<String> {
    let name = CString::new(name).unwrap();
    let reported = unsafe { ::libc::setlocale(::libc::LC_ALL, name.as_ptr()) };
    if reported.is_null() {
        return None;
    }
    Some(unsafe { CStr::from_ptr(reported) }.to_string_lossy().into_owned())
}

/// Every category set to `initial`, then the three variables set; returns what setlocale reported.
fn prepare(initial: &str, lc_all: Option<&str>, lc_ctype: Option<&str>, lang: Option<&str>) -> Option<String> {
    let reported = set_all_categories(initial);
    set_environment(lc_all, lc_ctype, lang);
    reported
}

/// The locale of every category and the variables LC_ALL, LC_CTYPE, LANG and LOCPATH,
/// put back when dropped. LOCPATH is removed while it lives.
struct LocaleScope {
    locale: Option<CString>,
    environment: Vec<(&'static str, Option<OsString>)>,
}

impl LocaleScope {
    fn enter() -> Self {
        let locale = locale_of(::libc::LC_ALL).map(|name| CString::new(name).unwrap());
        let environment = ["LC_ALL", "LC_CTYPE", "LANG", "LOCPATH"].into_iter()
            .map(|key| (key, ::std::env::var_os(key))).collect();
        set_variable("LOCPATH", None);
        Self { locale, environment }
    }
}

impl Drop for LocaleScope {
    fn drop(&mut self) {
        for (key, value) in &self.environment {
            match value {
                Some(value) => unsafe { ::std::env::set_var(key, value) },
                None => unsafe { ::std::env::remove_var(key) },
            }
        }
        if let Some(locale) = &self.locale {
            unsafe { ::libc::setlocale(::libc::LC_ALL, locale.as_ptr()) };
        }
    }
}

/// The identity, except that 0x41..=0x5a (A-Z) map to 0x61..=0x7a (a-z).
fn lowercase_table() -> ConversionTable {
    let mut table = [0u8; 256];
    for (index, entry) in table.iter_mut().enumerate() {
        *entry = index as u8;
    }
    for capital in b'A'..=b'Z' {
        table[usize::from(capital)] = capital + 32;
    }
    table
}

fn assert_table(table: &ConversionTable, listed: &ConversionTable, label: &str) {
    let differing: Vec<String> = (0..256)
        .filter(|&index| table[index] != listed[index])
        .map(|index| ::std::format!("[{index:#04x}] = {:#04x} (listed {:#04x})", table[index], listed[index]))
        .collect();
    ::std::assert!(differing.is_empty(), "{label}: {} entries differ: {}", differing.len(), differing.join(", "));
}
'''
CASES = {
    'c_locale_table_lowers_exactly_the_26_ascii_capitals': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C.UTF-8", Some("C"), None, None);
    let table = get_ucase_to_lcase_table();
    let ctype = locale_of(::libc::LC_CTYPE);
    ::std::assert_eq!(started.as_deref(), Some("C.UTF-8"), "setlocale(LC_ALL, \"C.UTF-8\") before the call");
    ::std::assert_eq!(ctype.as_deref(), Some("C"), "LC_CTYPE after the call with LC_ALL=C");
    assert_table(table, &lowercase_table(), "LC_ALL=C");
    let changed: Vec<usize> = (0..256).filter(|&index| usize::from(table[index]) != index).collect();
    ::std::assert_eq!(changed, (0x41..=0x5a).collect::<Vec<usize>>(), "LC_ALL=C: indices whose entry differs from the index");
    ''',
    'c_utf8_locale_table_keeps_every_byte_from_0x80_to_0xff': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C", Some("C.UTF-8"), None, None);
    let table = get_ucase_to_lcase_table();
    let ctype = locale_of(::libc::LC_CTYPE);
    ::std::assert_eq!(started.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the call");
    ::std::assert_eq!(ctype.as_deref(), Some("C.UTF-8"), "LC_CTYPE after the call with LC_ALL=C.UTF-8");
    ::std::assert_eq!(table[0x80..].to_vec(), (0x80..=0xff).collect::<Vec<u8>>(), "LC_ALL=C.UTF-8: entries 0x80..=0xff");
    assert_table(table, &lowercase_table(), "LC_ALL=C.UTF-8");
    ''',
    'lc_all_takes_precedence_over_lc_ctype_and_lang': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C", Some("C.UTF-8"), Some("POSIX"), Some("POSIX"));
    let first = get_ucase_to_lcase_table();
    let after_first = locale_of(::libc::LC_CTYPE);
    set_environment(Some("C"), Some("C.UTF-8"), Some("C.UTF-8"));
    let second = get_ucase_to_lcase_table();
    let after_second = locale_of(::libc::LC_CTYPE);
    ::std::assert_eq!(started.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the first call");
    ::std::assert_eq!(after_first.as_deref(), Some("C.UTF-8"),
        "LC_CTYPE after the call with LC_ALL=C.UTF-8 LC_CTYPE=POSIX LANG=POSIX");
    ::std::assert_eq!(after_second.as_deref(), Some("C"),
        "LC_CTYPE after the call with LC_ALL=C LC_CTYPE=C.UTF-8 LANG=C.UTF-8");
    assert_table(first, &lowercase_table(), "LC_ALL=C.UTF-8");
    assert_table(second, &lowercase_table(), "LC_ALL=C");
    ''',
    'lc_ctype_then_lang_apply_when_lc_all_is_unset_or_empty': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C", None, Some("C.UTF-8"), Some("POSIX"));
    let first = get_ucase_to_lcase_table();
    let after_first = locale_of(::libc::LC_CTYPE);
    let restarted = set_all_categories("C");
    set_environment(Some(""), Some(""), Some("C.UTF-8"));
    let second = get_ucase_to_lcase_table();
    let after_second = locale_of(::libc::LC_CTYPE);
    let restarted_again = set_all_categories("C.UTF-8");
    set_environment(None, Some("POSIX"), Some("C.UTF-8"));
    let third = get_ucase_to_lcase_table();
    let after_third = locale_of(::libc::LC_CTYPE);
    ::std::assert_eq!(started.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the first call");
    ::std::assert_eq!(restarted.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the second call");
    ::std::assert_eq!(restarted_again.as_deref(), Some("C.UTF-8"), "setlocale(LC_ALL, \"C.UTF-8\") before the third call");
    ::std::assert_eq!(after_first.as_deref(), Some("C.UTF-8"),
        "LC_CTYPE after the call with LC_ALL unset, LC_CTYPE=C.UTF-8, LANG=POSIX");
    ::std::assert_eq!(after_second.as_deref(), Some("C.UTF-8"),
        "LC_CTYPE after the call with LC_ALL and LC_CTYPE empty, LANG=C.UTF-8");
    ::std::assert_eq!(after_third.as_deref(), Some("C"),
        "LC_CTYPE after the call with LC_ALL unset, LC_CTYPE=POSIX, LANG=C.UTF-8");
    assert_table(first, &lowercase_table(), "LC_CTYPE=C.UTF-8");
    assert_table(second, &lowercase_table(), "LANG=C.UTF-8");
    assert_table(third, &lowercase_table(), "LC_CTYPE=POSIX");
    ''',
    'no_locale_variables_or_posix_select_the_c_locale': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C.UTF-8", None, None, None);
    let first = get_ucase_to_lcase_table();
    let after_first = locale_of(::libc::LC_CTYPE);
    let restarted = set_all_categories("C.UTF-8");
    set_environment(Some("POSIX"), None, None);
    let second = get_ucase_to_lcase_table();
    let after_second = locale_of(::libc::LC_CTYPE);
    let restarted_again = set_all_categories("C.UTF-8");
    set_environment(Some(""), Some(""), Some(""));
    let third = get_ucase_to_lcase_table();
    let after_third = locale_of(::libc::LC_CTYPE);
    ::std::assert_eq!(started.as_deref(), Some("C.UTF-8"), "setlocale(LC_ALL, \"C.UTF-8\") before the first call");
    ::std::assert_eq!(restarted.as_deref(), Some("C.UTF-8"), "setlocale(LC_ALL, \"C.UTF-8\") before the second call");
    ::std::assert_eq!(restarted_again.as_deref(), Some("C.UTF-8"), "setlocale(LC_ALL, \"C.UTF-8\") before the third call");
    ::std::assert_eq!(after_first.as_deref(), Some("C"), "LC_CTYPE after the call with LC_ALL, LC_CTYPE and LANG unset");
    ::std::assert_eq!(after_second.as_deref(), Some("C"), "LC_CTYPE after the call with LC_ALL=POSIX");
    ::std::assert_eq!(after_third.as_deref(), Some("C"), "LC_CTYPE after the call with LC_ALL, LC_CTYPE and LANG empty");
    assert_table(first, &lowercase_table(), "no locale variables");
    assert_table(second, &lowercase_table(), "LC_ALL=POSIX");
    assert_table(third, &lowercase_table(), "empty locale variables");
    ''',
    'unavailable_locale_leaves_lc_ctype_unchanged': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C.UTF-8", Some("xx_XX.UTF-8"), Some("C"), Some("C"));
    let first = get_ucase_to_lcase_table();
    let after_first = locale_of(::libc::LC_CTYPE);
    let restarted = set_all_categories("C");
    set_environment(None, None, Some("xx_XX.UTF-8"));
    let second = get_ucase_to_lcase_table();
    let after_second = locale_of(::libc::LC_CTYPE);
    ::std::assert_eq!(started.as_deref(), Some("C.UTF-8"), "setlocale(LC_ALL, \"C.UTF-8\") before the first call");
    ::std::assert_eq!(restarted.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the second call");
    ::std::assert_eq!(after_first.as_deref(), Some("C.UTF-8"),
        "LC_CTYPE after the call with LC_ALL=xx_XX.UTF-8 LC_CTYPE=C LANG=C, starting from C.UTF-8");
    ::std::assert_eq!(after_second.as_deref(), Some("C"), "LC_CTYPE after the call with only LANG=xx_XX.UTF-8, starting from C");
    assert_table(first, &lowercase_table(), "LC_ALL=xx_XX.UTF-8");
    assert_table(second, &lowercase_table(), "LANG=xx_XX.UTF-8");
    ''',
    'only_the_lc_ctype_category_changes': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C", Some("C.UTF-8"), None, None);
    let first = get_ucase_to_lcase_table();
    let composite_first = locale_of(::libc::LC_ALL);
    let others_first: Vec<(&str, Option<String>)> =
        OTHER_CATEGORIES.iter().map(|&(name, category)| (name, locale_of(category))).collect();
    let restarted = set_all_categories("C.UTF-8");
    set_environment(Some("C"), None, None);
    let second = get_ucase_to_lcase_table();
    let composite_second = locale_of(::libc::LC_ALL);
    let others_second: Vec<(&str, Option<String>)> =
        OTHER_CATEGORIES.iter().map(|&(name, category)| (name, locale_of(category))).collect();
    ::std::assert_eq!(started.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the first call");
    ::std::assert_eq!(restarted.as_deref(), Some("C.UTF-8"), "setlocale(LC_ALL, \"C.UTF-8\") before the second call");
    ::std::assert_eq!(composite_first.as_deref(), Some("LC_CTYPE=C.UTF-8;LC_NUMERIC=C;LC_TIME=C;LC_COLLATE=C;\
LC_MONETARY=C;LC_MESSAGES=C;LC_PAPER=C;LC_NAME=C;LC_ADDRESS=C;LC_TELEPHONE=C;LC_MEASUREMENT=C;LC_IDENTIFICATION=C"),
        "setlocale(LC_ALL, NULL) after the call with LC_ALL=C.UTF-8, starting from C");
    ::std::assert_eq!(others_first, OTHER_CATEGORIES.iter().map(|&(name, _)| (name, Some(String::from("C")))).collect::<Vec<_>>(),
        "other categories after the call with LC_ALL=C.UTF-8, starting from C");
    ::std::assert_eq!(composite_second.as_deref(), Some("LC_CTYPE=C;LC_NUMERIC=C.UTF-8;LC_TIME=C.UTF-8;LC_COLLATE=C.UTF-8;\
LC_MONETARY=C.UTF-8;LC_MESSAGES=C.UTF-8;LC_PAPER=C.UTF-8;LC_NAME=C.UTF-8;LC_ADDRESS=C.UTF-8;LC_TELEPHONE=C.UTF-8;\
LC_MEASUREMENT=C.UTF-8;LC_IDENTIFICATION=C.UTF-8"),
        "setlocale(LC_ALL, NULL) after the call with LC_ALL=C, starting from C.UTF-8");
    ::std::assert_eq!(others_second,
        OTHER_CATEGORIES.iter().map(|&(name, _)| (name, Some(String::from("C.UTF-8")))).collect::<Vec<_>>(),
        "other categories after the call with LC_ALL=C, starting from C.UTF-8");
    assert_table(first, &lowercase_table(), "LC_ALL=C.UTF-8");
    assert_table(second, &lowercase_table(), "LC_ALL=C");
    ''',
    'each_call_returns_a_distinct_table': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C", Some("C"), None, None);
    let first = get_ucase_to_lcase_table();
    let second = get_ucase_to_lcase_table();
    ::std::assert_eq!(started.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the calls");
    ::std::assert!(!::std::ptr::eq(first, second), "first and second results have the same address {first:p}");
    assert_table(first, &lowercase_table(), "first result");
    assert_table(second, &lowercase_table(), "second result");
    ''',
    'each_call_applies_the_current_environment': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C", Some("C.UTF-8"), None, None);
    let first = get_ucase_to_lcase_table();
    let after_first = locale_of(::libc::LC_CTYPE);
    set_environment(Some("C"), None, None);
    let second = get_ucase_to_lcase_table();
    let after_second = locale_of(::libc::LC_CTYPE);
    set_environment(None, Some("C.UTF-8"), None);
    let third = get_ucase_to_lcase_table();
    let after_third = locale_of(::libc::LC_CTYPE);
    ::std::assert_eq!(started.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the first call");
    ::std::assert_eq!(
        [after_first.as_deref(), after_second.as_deref(), after_third.as_deref()],
        [Some("C.UTF-8"), Some("C"), Some("C.UTF-8")],
        "LC_CTYPE after calls with LC_ALL=C.UTF-8, then LC_ALL=C, then only LC_CTYPE=C.UTF-8");
    assert_table(first, &lowercase_table(), "first call");
    assert_table(second, &lowercase_table(), "second call");
    assert_table(third, &lowercase_table(), "third call");
    ''',
    'earlier_tables_keep_their_contents_after_later_calls': r'''
    let _scope = LocaleScope::enter();
    let started = prepare("C", None, None, Some("C.UTF-8"));
    let first = get_ucase_to_lcase_table();
    let mut tables = ::std::vec![first];
    for _ in 1..64 {
        tables.push(get_ucase_to_lcase_table());
    }
    let ctype = locale_of(::libc::LC_CTYPE);
    let mut addresses: Vec<usize> = tables.iter().map(|table| table.as_ptr() as usize).collect();
    addresses.sort_unstable();
    addresses.dedup();
    ::std::assert_eq!(started.as_deref(), Some("C"), "setlocale(LC_ALL, \"C\") before the calls");
    ::std::assert_eq!(ctype.as_deref(), Some("C.UTF-8"), "LC_CTYPE after 64 calls with only LANG=C.UTF-8");
    ::std::assert_eq!(addresses.len(), 64, "distinct addresses among 64 results");
    for (index, table) in tables.iter().enumerate() {
        assert_table(table, &lowercase_table(), &::std::format!("result {index} of 64"));
    }
    ''',
}
