import json
import os
import random
import sched
import sys
import threading
import time


def a(n):
    x = n | 1
    for _ in range(n):
        x = (x ^ (x << 13)) & 0xFFFFFFFFFFFFFFFF
        x ^= x >> 7
        x = (x ^ (x << 17)) & 0xFFFFFFFFFFFFFFFF
    return x


def b(n):
    x = n | 1
    for _ in range(n):
        x = (x ^ (x << 13)) & 0xFFFFFFFFFFFFFFFF
        x ^= x >> 7
        x = (x ^ (x << 17)) & 0xFFFFFFFFFFFFFFFF
    return x


def leaf(n):
    x = n | 1
    for _ in range(n):
        x = (x ^ (x << 13)) & 0xFFFFFFFFFFFFFFFF
        x ^= x >> 7
        x = (x ^ (x << 17)) & 0xFFFFFFFFFFFFFFFF
    return x


def p(n):
    return leaf(n)


def q(n):
    s = sched.scheduler()
    s.enter(0, 1, lambda: leaf(n))
    s.run()


def shuffler(xs, k):
    for _ in range(k):
        random.shuffle(xs)


def drive(total, call):
    cp = cq = 0
    for _ in range(0, total, 4 * call):
        p(call)
        p(call)
        p(call)
        q(call)
        cp, cq = cp + 3 * call, cq + call
    shuffler(list(range(1000)), total // 10000)
    return cp, cq


def idle(s):
    time.sleep(s)


def timed(f, *args):
    c, w = time.thread_time(), time.perf_counter()
    f(*args)
    return time.thread_time() - c, time.perf_counter() - w


def worker(f, n, out, i, nap=0.0):
    idle(nap)
    f(n)
    out[i] = time.thread_time()


def wait(ts):
    for t in ts:
        t.join()


def emit(weights, wall=None):
    if "CODEGREEN_VALIDATE_TRUTH" in os.environ:
        with open(os.environ["CODEGREEN_VALIDATE_TRUTH"], "a") as f:
            f.write(json.dumps({"weights": weights, "wall_s": wall or {}}) + "\n")


def main():
    mode, total, call = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    if mode == "serial":
        ca = cb = 0
        for _ in range(0, total, 4 * call):
            a(call)
            a(call)
            a(call)
            b(call)
            ca, cb = ca + 3 * call, cb + call
        emit({"a": ca, "b": cb})
    elif mode == "threads":
        out = [0.0] * 4
        ts = [threading.Thread(target=worker, args=(a if i < 3 else b, total // 4, out, i, call / 1000)) for i in range(4)]
        for t in ts:
            t.start()
        wait(ts)
        emit({"a": sum(out[:3]), "b": out[3]})
    elif mode == "idle":
        ci, wi = timed(idle, call / 1000)
        ca, wa = timed(a, total)
        emit({"idle": ci, "a": ca}, {"idle": wi, "a": wa})
    elif mode == "calls":
        cp, cq = drive(total, call)
        emit({"p": cp, "q": cq})
    else:
        raise ValueError(mode)


if __name__ == "__main__":
    main()
