"""Supplemental cases for uu_dd::Alarm::with_interval."""

PACKAGE = 'uu_dd'
FILE = 'src/uu/dd/src/dd.rs'
START = 3397
# Uses and helpers every case shares, emitted once at the top of the test module.
PRELUDE = r'''use super::*;

const ORDER: ::std::sync::atomic::Ordering = ::std::sync::atomic::Ordering::SeqCst;
const HOUR: ::std::time::Duration = ::std::time::Duration::from_secs(3600);
const LIMIT: ::std::time::Duration = ::std::time::Duration::from_secs(3);

fn value(alarm: &Alarm) -> u8 {
    alarm.trigger.load(ORDER)
}

fn strong_count(alarm: &Alarm) -> usize {
    ::std::sync::Arc::strong_count(&alarm.trigger)
}

fn weak_count(alarm: &Alarm) -> usize {
    ::std::sync::Arc::weak_count(&alarm.trigger)
}

/// The number of threads in this process.
fn thread_count() -> usize {
    ::std::fs::read_dir("/proc/self/task").unwrap().count()
}

/// Polls `condition` every millisecond until it holds; fails once LIMIT has passed.
fn eventually(label: &str, mut condition: impl FnMut() -> bool) {
    let deadline = ::std::time::Instant::now() + LIMIT;
    while !condition() {
        ::std::assert!(::std::time::Instant::now() < deadline, "{label}: not observed within {LIMIT:?}");
        ::std::thread::sleep(::std::time::Duration::from_millis(1));
    }
}

fn wait_for_threads(expected: usize, label: &str) {
    eventually(label, || thread_count() == expected);
}

/// Swaps NONE into the trigger until `events` TIMER values were read; every value read must be NONE or TIMER.
fn read_timer_events(alarm: &Alarm, events: usize, label: &str) {
    let deadline = ::std::time::Instant::now() + LIMIT;
    let mut seen = 0;
    while seen < events {
        let read = alarm.trigger.swap(ALARM_TRIGGER_NONE, ORDER);
        ::std::assert!(read == ALARM_TRIGGER_NONE || read == ALARM_TRIGGER_TIMER, "{label}: read {read}");
        if read == ALARM_TRIGGER_TIMER {
            seen += 1;
        } else {
            ::std::assert!(::std::time::Instant::now() < deadline,
                "{label}: {seen} of {events} TIMER values read within {LIMIT:?}");
            ::std::thread::sleep(::std::time::Duration::from_micros(100));
        }
    }
}
'''
CASES = {
    'long_intervals_leave_the_trigger_unset_while_a_zero_interval_fires': r'''
    let hour = Alarm::with_interval(HOUR);
    let almost_hour = Alarm::with_interval(::std::time::Duration::new(3599, 999_999_999));
    let day = Alarm::with_interval(::std::time::Duration::from_secs(86_400));
    let longest = Alarm::with_interval(::std::time::Duration::from_nanos(u64::MAX));
    let threads = thread_count();
    let busy = Alarm::with_interval(::std::time::Duration::ZERO);
    read_timer_events(&busy, 2, "zero interval");
    ::std::thread::sleep(::std::time::Duration::from_millis(20));
    ::std::assert_eq!([value(&hour), value(&almost_hour), value(&day), value(&longest)], [ALARM_TRIGGER_NONE; 4],
        "triggers for intervals of 3600 s, 3599.999999999 s, 86400 s and 18446744073.709551615 s after a zero interval fired twice");
    ::std::mem::drop(busy);
    wait_for_threads(threads, "threads after dropping the zero-interval alarm");
    ''',
    'new_trigger_has_one_weak_reference_held_by_the_thread': r'''
    let alarm = Alarm::with_interval(HOUR);
    ::std::assert_eq!(weak_count(&alarm), 1, "weak references right after the call");
    eventually("two strong references", || strong_count(&alarm) == 2);
    ::std::thread::sleep(::std::time::Duration::from_millis(20));
    ::std::assert_eq!((strong_count(&alarm), weak_count(&alarm), value(&alarm)), (2, 1, ALARM_TRIGGER_NONE),
        "strong references, weak references and trigger 20 ms after two strong references were observed");
    ''',
    'each_call_starts_one_thread': r'''
    let before = thread_count();
    let first = Alarm::with_interval(::std::time::Duration::from_millis(1));
    let after_first = thread_count();
    let second = Alarm::with_interval(HOUR);
    let after_second = thread_count();
    ::std::assert_eq!(after_first, before + 1, "threads after the first call");
    ::std::assert_eq!(after_second, before + 2, "threads after the second call");
    read_timer_events(&first, 3, "1 ms interval");
    ::std::assert_eq!(thread_count(), before + 2, "threads while both alarms are held");
    ::std::assert_eq!(value(&second), ALARM_TRIGGER_NONE, "3600 s trigger after three 1 ms events");
    ::std::mem::drop(first);
    wait_for_threads(before + 1, "threads after dropping the 1 ms alarm");
    ''',
    'zero_interval_sets_the_timer_event_again_after_each_read': r'''
    let before = thread_count();
    let alarm = Alarm::with_interval(::std::time::Duration::ZERO);
    read_timer_events(&alarm, 50, "zero interval");
    ::std::assert_eq!(weak_count(&alarm), 1, "weak references after 50 events");
    ::std::mem::drop(alarm);
    wait_for_threads(before, "threads after dropping the alarm");
    ''',
    'short_interval_replaces_a_pending_value_with_the_timer_event': r'''
    let before = thread_count();
    let alarm = Alarm::with_interval(::std::time::Duration::from_millis(1));
    for pending in [ALARM_TRIGGER_SIGNAL, ALARM_TRIGGER_SIGNAL, 3, 0x80, u8::MAX] {
        alarm.trigger.store(pending, ORDER);
        eventually(&::std::format!("TIMER after {pending} was stored"), || value(&alarm) == ALARM_TRIGGER_TIMER);
    }
    ::std::mem::drop(alarm);
    wait_for_threads(before, "threads after dropping the alarm");
    ''',
    'dropping_the_alarm_ends_the_thread_and_frees_the_trigger': r'''
    let before = thread_count();
    let alarm = Alarm::with_interval(::std::time::Duration::from_nanos(1));
    let watcher = ::std::sync::Arc::downgrade(&alarm.trigger);
    ::std::assert_eq!(thread_count(), before + 1, "threads right after the call");
    read_timer_events(&alarm, 3, "1 ns interval");
    ::std::assert_eq!(thread_count(), before + 1, "threads after three events while the alarm is held");
    ::std::mem::drop(alarm);
    eventually("no strong references after dropping the alarm", || watcher.strong_count() == 0);
    wait_for_threads(before, "threads after dropping the alarm");
    ::std::assert!(watcher.upgrade().is_none(), "trigger allocation after the thread ended");
    ''',
    'dropped_alarm_trigger_stays_allocated_while_the_thread_sleeps': r'''
    let before = thread_count();
    let alarm = Alarm::with_interval(HOUR);
    eventually("two strong references", || strong_count(&alarm) == 2);
    ::std::thread::sleep(::std::time::Duration::from_millis(20));
    let watcher = ::std::sync::Arc::downgrade(&alarm.trigger);
    ::std::mem::drop(alarm);
    ::std::assert_eq!(watcher.strong_count(), 1, "strong references after dropping the alarm");
    ::std::assert_eq!(watcher.weak_count(), 2, "weak references after dropping the alarm");
    ::std::assert_eq!(watcher.upgrade().map(|trigger| trigger.load(ORDER)), Some(ALARM_TRIGGER_NONE),
        "trigger value after dropping the alarm");
    ::std::assert_eq!(thread_count(), before + 1, "threads after dropping the alarm");
    ''',
    'calls_create_independent_triggers': r'''
    let first = Alarm::with_interval(HOUR);
    let second = Alarm::with_interval(HOUR);
    ::std::assert!(!::std::sync::Arc::ptr_eq(&first.trigger, &second.trigger), "trigger allocations of two calls");
    ::std::thread::sleep(::std::time::Duration::from_millis(20));
    ::std::assert_eq!([value(&first), value(&second)], [ALARM_TRIGGER_NONE; 2], "both triggers 20 ms after the calls");
    first.trigger.store(ALARM_TRIGGER_SIGNAL, ORDER);
    ::std::assert_eq!(value(&second), ALARM_TRIGGER_NONE, "second trigger after SIGNAL was stored in the first");
    second.trigger.store(0x41, ORDER);
    ::std::assert_eq!(value(&first), ALARM_TRIGGER_SIGNAL, "first trigger after 65 was stored in the second");
    ::std::assert_eq!([weak_count(&first), weak_count(&second)], [1, 1], "weak references of the two triggers");
    ''',
    'thread_keeps_firing_while_another_alarm_shares_the_trigger': r'''
    let before = thread_count();
    let alarm = Alarm::with_interval(::std::time::Duration::from_micros(100));
    let twin = Alarm { trigger: ::std::sync::Arc::clone(&alarm.trigger) };
    ::std::mem::drop(alarm);
    read_timer_events(&twin, 3, "100 us interval through the remaining alarm");
    ::std::assert_eq!(thread_count(), before + 1, "threads while the remaining alarm is held");
    ::std::mem::drop(twin);
    wait_for_threads(before, "threads after dropping the remaining alarm");
    ''',
}
