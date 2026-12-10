import java.io.FileWriter;
import java.lang.management.ManagementFactory;
import java.lang.management.ThreadMXBean;
import java.util.Random;

public class Energy {
    static volatile float sink;
    static final ThreadMXBean MX = ManagementFactory.getThreadMXBean();
    static final float[] X = new float[4096], Y = new float[4096], Z = new float[4096];
    static int[] chain;

    static void vec(long n) {
        for (long r = 0; r < n; r++) for (int i = 0; i < X.length; i++) Z[i] = X[i] * Y[i] + Z[i];
        sink += Z[0];
    }

    static void mem(long n) {
        if (chain == null) {
            chain = new int[1 << 26];
            int[] p = new int[chain.length];
            for (int i = 0; i < p.length; i++) p[i] = i;
            Random rnd = new Random(1);
            for (int i = p.length - 1; i > 0; i--) { int j = rnd.nextInt(i + 1), t = p[i]; p[i] = p[j]; p[j] = t; }
            for (int i = 0; i < p.length; i++) chain[p[i]] = p[(i + 1) % p.length];
        }
        int at = 0;
        for (long i = 0; i < n; i++) at = chain[at];
        sink += at;
    }

    public static void main(String[] args) throws Exception {
        String mode = args[0];
        int rounds = Integer.parseInt(args[1]);
        long nv = Long.parseLong(args[2]), nm = Long.parseLong(args[3]), cv = 0, cm = 0, t;
        for (int r = 0; r < rounds; r++) {
            if (!mode.equals("mem")) { t = MX.getCurrentThreadCpuTime(); vec(nv); cv += MX.getCurrentThreadCpuTime() - t; }
            if (!mode.equals("vec")) { t = MX.getCurrentThreadCpuTime(); mem(nm); cm += MX.getCurrentThreadCpuTime() - t; }
        }
        String path = System.getenv("CODEGREEN_VALIDATE_TRUTH");
        if (path != null) try (FileWriter w = new FileWriter(path, true)) { w.write("{\"weights\": {\"vec\": " + cv + ", \"mem\": " + cm + "}, \"wall_s\": {}}\n"); }
    }
}
