//! Reuse class hook checks while their exact dictionaries remain unchanged.
//!
//! The GIL serializes readers with dictionary writes. CPython notifies *before*
//! changing a dictionary, so an atomic counter alone cannot make this safe in
//! a free-threaded build. Keep the ordinary identity checks there.

use super::Hooks;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyDict, PyString};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

// Only a previously clean slot can invalidate other guards. Still notice
// any mutation that happens during this guard's live Python comparisons.
static EPOCH: AtomicU64 = AtomicU64::new(1);
static WRITES: AtomicU64 = AtomicU64::new(0);
static REGISTERING: AtomicBool = AtomicBool::new(false);
static WATCH: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

// Another dictionary watcher can fail and reenter Python through the
// unraisable hook *between* our notification and the actual change. Never
// bless the old contents at the new epoch. Once a dictionary changes, keep
// checking its rows directly. Collisions and address reuse only cost a
// missed optimization. The callback doesn't allocate or store any pointers.
static CHANGED: [AtomicU64; 128] = [const { AtomicU64::new(0) }; 128];

fn changed_slot(dict: *mut pyo3::ffi::PyObject) -> (&'static AtomicU64, u64) {
    let index = (dict as usize >> 4) ^ (dict as usize >> 17);
    (&CHANGED[(index >> 6) % CHANGED.len()], 1 << (index % 64))
}

// PyDict_WatchCallback. Do not call Python or retain any borrowed arguments,
// including the dictionary being destroyed in a DEALLOCATED event.
extern "C" fn invalidate(
    _event: std::ffi::c_int,
    dict: *mut pyo3::ffi::PyObject,
    _key: *mut pyo3::ffi::PyObject,
    _value: *mut pyo3::ffi::PyObject,
) -> std::ffi::c_int {
    let (word, bit) = changed_slot(dict);
    if word.fetch_or(bit, Ordering::Relaxed) & bit == 0 {
        EPOCH.fetch_add(1, Ordering::Relaxed);
    }
    WRITES.fetch_add(1, Ordering::Relaxed);
    0
}

#[pyfunction]
pub(super) fn _orm_watch_classes(py: Python<'_>, register: &Bound<'_, PyAny>) -> PyResult<()> {
    // Registration runs Python code. A nested configure() must not
    // allocate another interpreter slot before we publish the first.
    if WATCH.get(py).is_some() || REGISTERING.swap(true, Ordering::Relaxed) {
        return Ok(());
    }
    let registration = register.call1((invalidate as *const () as usize,));
    REGISTERING.store(false, Ordering::Relaxed);
    let watch = registration?;
    if watch.is_callable() {
        let _ = WATCH.set(py, watch.unbind());
    }
    Ok(())
}

// A guard may include modules and mutable mappings as well as types.
// Always check unobserved rows, in their original order.
pub(super) struct Classes {
    dictionaries: Vec<(usize, Py<PyDict>)>,
    live: Vec<AtomicU64>,
    seen: AtomicU64,
}

impl Classes {
    pub(super) fn get<'a>(
        py: Python<'_>,
        slot: &'a PyOnceLock<Self>,
        checks: &[Hooks],
    ) -> PyResult<Option<&'a Self>> {
        if let Some(classes) = slot.get(py) {
            return Ok(Some(classes));
        }
        let Some(watch) = WATCH.get(py) else {
            return Ok(None);
        };
        let mut dictionaries = Vec::new();
        let live: Vec<_> = (0..checks.len().div_ceil(64))
            .map(|_| AtomicU64::new(0))
            .collect();
        for (index, row) in checks.iter().enumerate() {
            if let Some(owner) = &row.owner
                && row
                    .absent
                    .iter()
                    .chain(row.present.iter().map(|(k, _)| k))
                    .all(|key| key.bind(py).is_exact_instance_of::<PyString>())
                && let Ok(dict) = watch
                    .bind(py)
                    .call1((owner.bind(py),))?
                    .cast_into_exact::<PyDict>()
            {
                dictionaries.push((index, dict.unbind()));
            } else {
                live[index / 64].fetch_or(1 << (index % 64), Ordering::Relaxed);
            }
        }
        let _ = slot.set(
            py,
            Self {
                dictionaries,
                live,
                seen: AtomicU64::new(0),
            },
        );
        Ok(slot.get(py))
    }

    pub(super) fn epoch(&self) -> u64 {
        EPOCH.load(Ordering::Relaxed)
    }

    pub(super) fn writes(&self) -> u64 {
        WRITES.load(Ordering::Relaxed)
    }

    pub(super) fn valid(&self, epoch: u64) -> bool {
        self.seen.load(Ordering::Relaxed) == epoch
    }

    pub(super) fn live(&self) -> impl Iterator<Item = usize> + '_ {
        self.live.iter().enumerate().flat_map(|(i, word)| {
            let mut bits = word.load(Ordering::Relaxed);
            std::iter::from_fn(move || {
                if bits == 0 {
                    return None;
                }
                let row = i * 64 + bits.trailing_zeros() as usize;
                bits &= bits - 1;
                Some(row)
            })
        })
    }

    pub(super) fn remember(&self, py: Python<'_>, epoch: u64) {
        // A str subclass can change membership via __eq__ without editing the
        // dictionary. Only exact strings are stable over the whole interval.
        for (index, dict) in &self.dictionaries {
            let (word, bit) = changed_slot(dict.as_ptr());
            if word.load(Ordering::Relaxed) & bit != 0
                || !dict
                    .bind(py)
                    .iter()
                    .all(|(key, _)| key.is_exact_instance_of::<PyString>())
            {
                self.live[index / 64].fetch_or(1 << (index % 64), Ordering::Relaxed);
            }
        }
        if epoch == self.epoch() {
            self.seen.store(epoch, Ordering::Relaxed);
        }
    }
}
