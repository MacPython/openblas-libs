"""Reproducer for numpy/numpy#29442: np.linalg.inv crashing or hanging on
Windows on ARM.

OpenBLAS's ?gesv has a WoA-only branch that forced 4 threads for mid-sized
matrices (n*n <= 1000; for complex, from n*n > 300), whatever the size of the
thread pool. With fewer than 4 threads at startup that crashes (1 thread) or
hangs (2-3 threads). Fixed upstream in OpenMathLib/OpenBLAS#6278 (this repo
carried it as patches-windows/gesv-woa-nthreads.patch before that).

Each (dtype, n) runs in its own process with OPENBLAS_NUM_THREADS set, since
what matters is the thread count when OpenBLAS initializes. A process that
exits non-zero is a crash; one that runs past the timeout is a hang.

Usage: python test_winarm_gesv.py [--threads 1] [--sizes 1-40] [--timeout 20]
"""
import argparse
import concurrent.futures
import os
import subprocess
import sys

DTYPES = ["float32", "float64", "complex64", "complex128"]

# Same shape as the SciPy test in the issue: a symmetric matrix, plus the
# identity, which is enough on its own to crash.
CHILD = """
import sys
import numpy as np
dtype, n = sys.argv[1], int(sys.argv[2])
rng = np.random.default_rng(1723059677121834)
A = rng.random((n, n))
if dtype.startswith("complex"):
    A = A + rng.random((n, n)) * 1j
A = A.astype(dtype)
A = A + A.T + n * np.eye(n, dtype=dtype)
np.linalg.inv(A)
np.linalg.solve(A, np.ones(n, dtype=dtype))
np.linalg.inv(np.eye(n, dtype=dtype))
"""


def parse_sizes(spec):
    sizes = []
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        sizes.extend(range(int(lo), int(hi or lo) + 1))
    return sizes


def run_one(dtype, n, threads, timeout):
    env = dict(os.environ, OPENBLAS_NUM_THREADS=str(threads))
    try:
        proc = subprocess.run(
            [sys.executable, "-c", CHILD, dtype, str(n)],
            env=env, capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return dtype, n, "hang", ""
    if proc.returncode != 0:
        code = proc.returncode & 0xFFFFFFFF
        return dtype, n, f"crash (0x{code:08X})", proc.stderr.strip()[-500:]
    return dtype, n, "ok", ""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--sizes", default="1-40")
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()

    sizes = parse_sizes(args.sizes)
    print(f"OPENBLAS_NUM_THREADS={args.threads}, sizes {args.sizes}, "
          f"timeout {args.timeout}s", flush=True)

    failures = []
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        futures = [pool.submit(run_one, d, n, args.threads, args.timeout)
                   for d in DTYPES for n in sizes]
        for fut in concurrent.futures.as_completed(futures):
            dtype, n, status, err = fut.result()
            if status != "ok":
                failures.append((dtype, n, status, err))

    for dtype in DTYPES:
        bad = sorted((n, s) for d, n, s, _ in failures if d == dtype)
        summary = ", ".join(f"{n}:{s}" for n, s in bad) or "all ok"
        print(f"{dtype:>10}: {summary}")
    for dtype, n, status, err in sorted(failures)[:3]:
        if err:
            print(f"--- {dtype} n={n} {status}\n{err}")

    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
