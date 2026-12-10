"""Ground-truth GPU program: kernels of known relative work launched from distinct functions, a host sleep with the
GPU idle, and kernels on two overlapping streams. Truth and sizes: config validate.programs.gpu. With CODEGREEN_GPU_TRACE=<file>
the phases run under TorchTrace.capture, which writes the kernel trace (host stacks, clock bracket) to that file."""
import contextlib
import os
import time

import torch

from codegreen.analysis import gpu_metrics
from codegreen.instrumentation.language_runtimes.python.codegreen_runtime import load_config

CFG = load_config()["validate"]["programs"]["gpu"]


def matmuls(x, reps):
    for _ in range(reps):
        torch.mm(x, x)


def heavy(x, reps):
    for _ in range(reps):  # launched here, not through a shared helper: the launching frame is the truth function
        torch.mm(x, x)
    torch.cuda.synchronize()


def light(x, reps):
    for _ in range(reps):  # launched here, not through a shared helper: the launching frame is the truth function
        torch.mm(x, x)
    torch.cuda.synchronize()


def host_sleep(seconds):
    time.sleep(seconds)


def overlap_a(x, reps, stream):
    with torch.cuda.stream(stream):
        for _ in range(reps):
            torch.mm(x, x)


def overlap_b(x, reps, stream):
    with torch.cuda.stream(stream):
        for _ in range(reps):
            torch.mm(x, x)


def overlap(x, reps_a, reps_b, streams, chunk):
    for i in range(0, max(reps_a, reps_b), chunk):
        overlap_a(x, max(min(chunk, reps_a - i), 0), streams[0])
        overlap_b(x, max(min(chunk, reps_b - i), 0), streams[1])
    torch.cuda.synchronize()


def phases(inputs):
    w, unit, n = CFG["truth"], CFG["unit_reps"], CFG["overlap_unit_reps"]
    heavy(inputs["big"], w["heavy"] * unit)
    light(inputs["big"], w["light"] * unit)
    host_sleep(CFG["sleep_s"])
    overlap(inputs["small"], w["overlap_a"] * n, w["overlap_b"] * n, inputs["streams"], CFG["overlap_chunk"])


def main():
    big, small = (torch.randn(m, m, device="cuda") for m in (CFG["matrix_n"], CFG["overlap_matrix_n"]))
    inputs = {"big": big, "small": small, "streams": [torch.cuda.Stream(), torch.cuda.Stream()]}
    matmuls(big, CFG["unit_reps"]), matmuls(small, CFG["overlap_chunk"])
    torch.cuda.synchronize()
    path = os.environ.get("CODEGREEN_GPU_TRACE")
    with gpu_metrics.GPU_FRAMEWORKS.get("torch").capture(path) if path else contextlib.nullcontext():
        phases(inputs)


if __name__ == "__main__":
    main()
