import json
import os
import sys
import time
from array import array
from operator import mul

A, B = array("d", range(8192)), array("d", range(8192))
BUF = []


def vec(n):
    for _ in range(n):
        sum(map(mul, A, B))


def mem(n):
    if not BUF:
        BUF.extend((bytearray(1 << 27), bytearray(1 << 27)))
    for _ in range(n):
        BUF[0][:] = BUF[1]


def main():
    mode, rounds = sys.argv[1], int(sys.argv[2])
    cpu = {"vec": 0.0, "mem": 0.0}
    for _ in range(rounds):
        for name, f, n in (("vec", vec, int(sys.argv[3])), ("mem", mem, int(sys.argv[4]))):
            if mode in (name, "both"):
                t = time.thread_time()
                f(n)
                cpu[name] += time.thread_time() - t
    if "CODEGREEN_VALIDATE_TRUTH" in os.environ:
        with open(os.environ["CODEGREEN_VALIDATE_TRUTH"], "a") as f:
            f.write(json.dumps({"weights": cpu, "wall_s": {}}) + "\n")


if __name__ == "__main__":
    main()
