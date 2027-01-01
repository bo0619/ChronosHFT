"""CPython and OS scheduling helpers for latency-sensitive runtime processes.

Imports only Python stdlib so every package (data, risk, infrastructure,
entrypoints) can share these helpers without dependency cycles.
"""

from __future__ import annotations

import gc
import os
import sys
from collections.abc import Iterable

# CPython hands the GIL to a waiting thread only every switch interval
# (5 ms by default). While any thread computes, an event queued for another
# lane waits up to that long; 0.5 ms bounds the wait at a small throughput
# cost.
GIL_SWITCH_INTERVAL_SEC = 0.0005

SINGLE_THREAD_BLAS_ENV = (
    ("OPENBLAS_NUM_THREADS", "1"),
    ("OMP_NUM_THREADS", "1"),
    ("MKL_NUM_THREADS", "1"),
    ("NUMEXPR_NUM_THREADS", "1"),
    ("VECLIB_MAXIMUM_THREADS", "1"),
    ("MALLOC_ARENA_MAX", "2"),
)


def configure_single_thread_blas() -> dict[str, str]:
    """Ensure BLAS/OpenMP pools and glibc arenas stay bounded outside systemd.

    Uses ``setdefault`` so explicit operator overrides always win.
    """
    effective: dict[str, str] = {}
    for key, value in SINGLE_THREAD_BLAS_ENV:
        effective[key] = os.environ.setdefault(key, value)
    return effective


def normalize_cpu_affinity(cpus: Iterable[int] | None) -> tuple[int, ...]:
    """Validate and canonicalize an optional sequence of Linux CPU indices."""
    if cpus is None:
        return ()
    if isinstance(cpus, (str, bytes)):
        raise ValueError("cpu_affinity must be a sequence of non-negative integers")
    try:
        items = list(cpus)
    except TypeError as exc:
        raise ValueError(
            "cpu_affinity must be a sequence of non-negative integers"
        ) from exc
    normalized: set[int] = set()
    for item in items:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError(
                "cpu_affinity entries must be non-negative integers"
            )
        normalized.add(int(item))
    return tuple(sorted(normalized))


def apply_cpu_affinity(
    cpus: Iterable[int] | None,
) -> tuple[tuple[int, ...] | None, str]:
    """Pin the calling process/thread to the requested logical CPUs if supported."""
    normalized = normalize_cpu_affinity(cpus)
    if not normalized:
        return None, "disabled"

    sched_setaffinity = getattr(os, "sched_setaffinity", None)
    if not callable(sched_setaffinity):
        return None, "unsupported_platform"

    try:
        sched_setaffinity(0, set(normalized))
    except OSError as exc:
        return None, f"sched_setaffinity_failed:{type(exc).__name__}:{exc}"

    sched_getaffinity = getattr(os, "sched_getaffinity", None)
    effective = (
        tuple(sorted(sched_getaffinity(0)))
        if callable(sched_getaffinity)
        else normalized
    )
    return effective, "applied"


def tune_interpreter_for_runtime(
    *,
    cpu_affinity: Iterable[int] | None = None,
) -> tuple[tuple[int, ...] | None, str]:
    """Apply once startup is complete and before the control loop runs.

    ``gc.freeze`` moves every object that survived startup (modules, config,
    contracts, caches) into the permanent generation, so later full
    collections no longer stop all threads to rescan them.
    """
    sys.setswitchinterval(GIL_SWITCH_INTERVAL_SEC)
    gc.collect()
    gc.freeze()
    if cpu_affinity:
        return apply_cpu_affinity(cpu_affinity)
    return None, "disabled"
