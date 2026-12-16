import java.io.FileWriter;
import java.lang.management.ManagementFactory;
import java.lang.management.ThreadMXBean;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Random;
import java.util.stream.LongStream;

public class Truth {
    static volatile long sink;
    static final ThreadMXBean MX = ManagementFactory.getThreadMXBean();

    static long a(long n) {
        long x = n | 1;
        for (long i = 0; i < n; i++) { x ^= x << 13; x ^= x >>> 7; x ^= x << 17; }
        return x;
    }

    static long b(long n) {
        long x = n | 1;
        for (long i = 0; i < n; i++) { x ^= x << 13; x ^= x >>> 7; x ^= x << 17; }
        return x;
    }

    static long leaf(long n) {
        long x = n | 1;
        for (long i = 0; i < n; i++) { x ^= x << 13; x ^= x >>> 7; x ^= x << 17; }
        return x;
    }

    static long p(long n) { return leaf(n); }

    static long q(long n) {
        long[] r = new long[1];
        LongStream.of(n).forEach(k -> r[0] = leaf(k));
        return r[0];
    }

    static void shuffler(List<Integer> xs, long k, Random rnd) { for (long i = 0; i < k; i++) Collections.shuffle(xs, rnd); }

    static long[] drive(long total, long call) {
        long cp = 0, cq = 0;
        for (long done = 0; done < total; done += 4 * call) {
            sink += p(call); sink += p(call); sink += p(call); cp += 3 * call;
            sink += q(call); cq += call;
        }
        List<Integer> xs = new ArrayList<>();
        for (int i = 0; i < 1000; i++) xs.add(i);
        shuffler(xs, total / 20000, new Random(1));
        return new long[] {cp, cq};
    }

    static void idle(long ms) throws InterruptedException { Thread.sleep(ms); }

    static void await(Thread[] ts) throws InterruptedException { for (Thread t : ts) t.join(); }

    static Thread spawn(Runnable r, long[] cpu, int i) {
        Thread t = new Thread(() -> { r.run(); cpu[i] = MX.getCurrentThreadCpuTime(); });
        t.start();
        return t;
    }

    static void emit(String weights, String wall) throws Exception {
        String path = System.getenv("CODEGREEN_VALIDATE_TRUTH");
        if (path == null) return;
        try (FileWriter w = new FileWriter(path, true)) { w.write("{\"weights\": " + weights + ", \"wall_s\": " + wall + "}\n"); }
    }

    public static void main(String[] args) throws Exception {
        String mode = args[0];
        long total = Long.parseLong(args[1]), call = Long.parseLong(args[2]);
        long ca = 0, cb = 0, t0, w0;
        switch (mode) {
            case "serial":
                for (long done = 0; done < total; done += 4 * call) {
                    sink += a(call); sink += a(call); sink += a(call); ca += 3 * call;
                    sink += b(call); cb += call;
                }
                emit("{\"a\": " + ca + ", \"b\": " + cb + "}", "{}");
                break;
            case "threads":
                long[] cpu = new long[4];
                Thread[] ts = new Thread[4];
                for (int i = 0; i < 4; i++) {
                    final boolean isA = i < 3;
                    ts[i] = spawn(() -> { try { idle(call); } catch (InterruptedException e) { throw new RuntimeException(e); } sink += isA ? a(total / 4) : b(total / 4); }, cpu, i);
                }
                await(ts);
                emit("{\"a\": " + (cpu[0] + cpu[1] + cpu[2]) + ", \"b\": " + cpu[3] + "}", "{}");
                break;
            case "idle":
                t0 = MX.getCurrentThreadCpuTime(); w0 = System.nanoTime(); idle(call);
                long ci = MX.getCurrentThreadCpuTime() - t0, wi = System.nanoTime() - w0;
                t0 = MX.getCurrentThreadCpuTime(); w0 = System.nanoTime(); sink += a(total);
                ca = MX.getCurrentThreadCpuTime() - t0;
                emit("{\"a\": " + ca + ", \"idle\": " + ci + "}", "{\"a\": " + (System.nanoTime() - w0) / 1e9 + ", \"idle\": " + wi / 1e9 + "}");
                break;
            case "calls":
                long[] c = drive(total, call);
                emit("{\"p\": " + c[0] + ", \"q\": " + c[1] + "}", "{}");
                break;
            default:
                throw new IllegalArgumentException(mode);
        }
    }
}
