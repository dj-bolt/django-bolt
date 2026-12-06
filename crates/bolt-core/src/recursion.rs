//! The C recursion limit of the threads that Bolt starts.
//!
//! msgspec decodes each nesting level of a JSON document with one C call, and
//! stops with `RecursionError` when `Py_EnterRecursiveCall` refuses the call.
//! On Python 3.12 and 3.13 that function counts down from 10,000 and does not
//! look at the stack. A Bolt thread has a 2 MiB stack, which holds about 5000
//! levels, so a deep request body stopped the process with SIGSEGV before the
//! count reached zero. Python 3.14 and later compare the stack pointer with the
//! real stack, and need no help.
//!
//! Each Bolt thread calls `limit_c_recursion` one time, when it gets its Python
//! thread state. The function lowers the count of that thread to
//! `C_RECURSION_LIMIT`, a depth that fits in the stack. The count is a field of
//! `PyThreadState` that the stable ABI does not show, so the function finds the
//! field: it is the one that `Py_EnterRecursiveCall` decrements.

use pyo3::ffi;
use std::sync::OnceLock;

/// The C recursion depth of a Bolt thread on Python 3.12 and 3.13.
///
/// The deepest msgspec decode that fits in 2 MiB has about 4900 levels, so this
/// limit keeps more than half of the stack free. CPython plans 10,000 levels for
/// an 8 MiB stack, which is 2500 levels for 2 MiB.
pub const C_RECURSION_LIMIT: i32 = 2000;

/// The search reads this many 32-bit words from the start of the thread state.
/// The count is in the first 16 words on Python 3.12 and 3.13.
const SEARCH_WORDS: usize = 32;

/// The index of the count in the thread state, in 32-bit words. `None`: this Python has no such count.
static COUNTER_INDEX: OnceLock<Option<usize>> = OnceLock::new();

/// Lower the C recursion count of the current thread to `C_RECURSION_LIMIT`.
///
/// # Safety
///
/// The current thread holds the GIL, and `tstate` is its thread state.
pub unsafe fn limit_c_recursion(tstate: *mut ffi::PyThreadState) {
    // SAFETY: the caller holds the GIL and gives the current thread state.
    let index = *COUNTER_INDEX.get_or_init(|| unsafe { find_counter(tstate) });
    if let Some(index) = index {
        // SAFETY: `find_counter` found the count at this index. The thread state
        // of each thread has the same layout, and only its own thread writes the count.
        unsafe {
            let counter = tstate.cast::<i32>().add(index);
            if counter.read() > C_RECURSION_LIMIT {
                counter.write(C_RECURSION_LIMIT);
            }
        }
    }
}

/// Find the word of the thread state that `Py_EnterRecursiveCall` decrements.
///
/// # Safety
///
/// The current thread holds the GIL, and `tstate` is its thread state.
unsafe fn find_counter(tstate: *mut ffi::PyThreadState) -> Option<usize> {
    // SAFETY: the caller holds the GIL.
    let version = unsafe { pyo3::Python::assume_attached() }.version_info();
    if (version.major, version.minor) >= (3, 14) {
        // This Python compares the stack pointer with the real stack.
        return None;
    }
    // SAFETY: the thread state of Python 3.12 and 3.13 has more than `SEARCH_WORDS`
    // words, and its alignment is that of a pointer.
    let read = || -> [i32; SEARCH_WORDS] {
        std::array::from_fn(|index| unsafe { tstate.cast::<i32>().add(index).read_volatile() })
    };
    let before = read();
    // SAFETY: the caller holds the GIL. One level of recursion is always free here.
    if unsafe { ffi::Py_EnterRecursiveCall(c"".as_ptr()) } != 0 {
        unsafe { ffi::PyErr_Clear() };
        return None;
    }
    let inside = read();
    // SAFETY: this call balances the call above.
    unsafe { ffi::Py_LeaveRecursiveCall() };
    let after = read();
    let mut matches = (0..SEARCH_WORDS).filter(|&index| {
        inside[index] == before[index].wrapping_sub(1) && after[index] == before[index]
    });
    match (matches.next(), matches.next()) {
        (Some(index), None) => Some(index),
        _ => {
            eprintln!(
                "[django-bolt] Warning: could not find the C recursion count of Python {}.{}. \
                 A JSON body with thousands of nested levels can overflow the stack of a worker thread.",
                version.major, version.minor
            );
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pyo3::Python;

    /// Count the nested `Py_EnterRecursiveCall` calls that Python accepts, up to `most`.
    fn accepted_recursive_calls(most: i32) -> i32 {
        let mut entered = 0;
        // SAFETY: the caller holds the GIL, and each accepted call gets its leave call.
        unsafe {
            while entered < most && ffi::Py_EnterRecursiveCall(c"".as_ptr()) == 0 {
                entered += 1;
            }
            if entered < most {
                ffi::PyErr_Clear();
            }
            for _ in 0..entered {
                ffi::Py_LeaveRecursiveCall();
            }
        }
        entered
    }

    #[test]
    fn a_new_thread_stops_c_recursion_at_the_limit() {
        Python::initialize();
        std::thread::spawn(|| {
            Python::attach(|py| {
                let version = py.version_info();
                if (version.major, version.minor) >= (3, 14) {
                    // This Python has no count. It reads the stack pointer.
                    // SAFETY: the thread holds the GIL.
                    unsafe { limit_c_recursion(ffi::PyThreadState_Get()) };
                    assert_eq!(*COUNTER_INDEX.get().unwrap(), None);
                    return;
                }
                // Without the limit, Python accepts more calls than the limit of Bolt.
                assert_eq!(
                    accepted_recursive_calls(C_RECURSION_LIMIT + 500),
                    C_RECURSION_LIMIT + 500
                );
                // SAFETY: the thread holds the GIL.
                unsafe { limit_c_recursion(ffi::PyThreadState_Get()) };
                // Python 3.13 accepts one call more than the count.
                let limited = accepted_recursive_calls(C_RECURSION_LIMIT + 500);
                assert!(
                    (C_RECURSION_LIMIT..=C_RECURSION_LIMIT + 1).contains(&limited),
                    "{limited}"
                );
                // A second call does not raise or lower the count.
                unsafe { limit_c_recursion(ffi::PyThreadState_Get()) };
                assert_eq!(accepted_recursive_calls(C_RECURSION_LIMIT + 500), limited);
            });
        })
        .join()
        .unwrap();
    }
}
