package codegreen.runtime;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.Closeable;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.FilenameFilter;
import java.io.IOException;
import java.io.RandomAccessFile;
import java.io.StringReader;
import java.nio.ByteBuffer;
import java.nio.charset.Charset;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.concurrent.ConcurrentHashMap;
import java.util.List;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.lang.management.ManagementFactory;
import java.lang.management.ThreadMXBean;
import java.lang.reflect.Method;
import java.util.concurrent.atomic.AtomicReference;
import java.util.regex.Pattern;

/**
 * CodeGreen Standalone Runtime for Java (no JNI).
 *
 * Probes aggregate in thread-local state (no lock on the hot path) and flush ONCE on shutdown. Per (thread, frame
 * name) the runtime keeps the CG_CP_SUM v2 sums (schemas/cp_sum.schema.json): calls, child calls, inclusive and
 * exclusive wall and thread CPU ns, and W_E / W_T, the energy and wall time weighted by the share of the process CPU
 * the thread used (design: attribution.probe_energy). A segment is the stretch of one thread between two consecutive
 * probe events, owned by the frame on top of its stack; a frame's exclusive energy dE (uJ) and wall time dt are the
 * sums over its segments. At the frame's exit its call-window ratio r = dc / dC (dc thread CPU ns by ThreadMXBean,
 * dC process CPU ns over the call window, r <= 1) weights them: excl W_E += r * dE, excl W_T += r * dt, and the
 * outermost activation's window adds r * dE_window, r * dt_window to the inclusive sums. The process CPU clock
 * (com.sun.management through reflection) ticks at 10 ms on every JDK tested (META probe.process_cpu_resolution_ns), so
 * a window's own dC would be 0 for almost every call shorter than a tick and r would drop its energy. The poller reads
 * that clock instead and publishes a rate; the process CPU at an event is the integral V of that rate, continuous across
 * polls and held for at most one mean poll period past the last poll, so a window gets dC = rate * dt and each poll
 * interval's energy is shared among the windows inside it by their thread CPU over the process CPU. The rate is the
 * clock's slope over the last cpu_slope_ms plus a pull of V back into the band the clock reading C allows, [C, C + q)
 * (q its step, the smallest advance seen), at (distance out of the band) / (cpu_track_polls poll periods). The slope
 * alone lags a change in the number of busy threads by half its span, so V would trail the clock and windows after a
 * thread start or stop would get the wrong share; the pull keeps V within one step of the clock, and inside the band
 * it is 0, so the tick adds no noise to the rate. A window whose dC is not positive (no process CPU over the rate's
 * span) has no ratio: it adds nothing and counts in cpu_unresolved_calls. The energy at an event time is extrapolated from the
 * poller's last counter advance (power over the last slope_updates advances, held for at most one mean advance period),
 * so probes never read sysfs. Inclusive values accrue at the outermost activation of a name in a thread only (recursion safe).
 *
 * Calibration: at the first probe of the run (instrumentation.calibration in config.json) the real probe path times
 * an empty frame and a frame with one empty child on that thread, and META publishes c_self / c_child (wall and
 * thread CPU ns) and the process CPU clock's resolution.
 *
 * Output: appended to the file named by CG_CP_CHECKPOINT_FILE (set by the CLI per run); System.err only when it is
 * unset. Every line is "CG_CP_META|" or "CG_CP_SUM|" followed by one JSON object (keys by name, units in names).
 *
 * Settings (system property, else environment variable; no defaults, the CLI exports them from
 * runtime_injection.env in configs/java.json):
 *   codegreen.rapl.root / CODEGREEN_RAPL_ROOT, .zone / _ZONE, .superset / _SUPERSET, .disjoint / _DISJOINT,
 *   .poll_ms / _POLL_MS, .max_consecutive_failures / _MAX_CONSECUTIVE_FAILURES   the poller (zone rule as NEMB's intel_rapl)
 *   codegreen.gap.threshold_factor / CODEGREEN_GAP_THRESHOLD_FACTOR, .edges_factor / _EDGES_FACTOR   gap statistics
 *   codegreen.probe.slope_updates / CODEGREEN_PROBE_SLOPE_UPDATES   advances the energy slope spans
 *   codegreen.probe.cpu_slope_ms / CODEGREEN_PROBE_CPU_SLOPE_MS, .cpu_track_polls / _CPU_TRACK_POLLS   the process CPU rate
 *   codegreen.calibration.enabled / pairs / blocks / namespace (CODEGREEN_CALIBRATION_*)   the calibration
 * META is shaped like the native sampler block (marker_reads "last_poll"; gaps are between polls, judged against the
 * poll period, so gap_indices are poll indices; the poller cannot pin itself (no JNI) so sampler_cpu is null; it does
 * not join the host session registry (the registry is native), so registry is null and concurrent_sessions empty).
 * A frame whose window spans a poller gap (or a poll older than the gap threshold at its exit) counts in
 * gap_spanned_calls: its extrapolated energy crosses missing readings.
 * With -Dcodegreen.standalone.legacy=true every probe event is also written to System.err as
 * CG_CP|type|name|id|ts_ns|raw_uj|os_tid|thread_cpu_ns|process_cpu_est_ns|energy_est_uj (the aggregate's own inputs).
 *
 * Java 6 source and APIs only: this file is copied into the instrumented project's source tree,
 * and old projects compile with -source 6 (netty 4.1 netty-common). tests/test_java_runtime_source_level.py.
 */
public class CodeGreenStandaloneRuntime {

    private static final Charset ASCII = Charset.forName("US-ASCII");
    private static final Charset UTF8 = Charset.forName("UTF-8");
    private static final boolean LEGACY_EMIT =
        Boolean.parseBoolean(System.getProperty("codegreen.standalone.legacy", "false"));
    // The poller sums the domains openDomains() selects. The counter advances once per RAPL update period, so a
    // per-call sysfs read returns no more than the latest periodic reading while costing a syscall pair on every
    // enter and exit. One poller thread reads the counters every POLL_NS and publishes (a) the cumulative raw energy
    // (raplUj, the legacy last-polled value behind incl_uj_raw/excl_uj_raw) and (b) a Snap taken at each counter
    // advance, from which probes extrapolate the energy at their own timestamp.
    private static final String RAPL_ROOT = setting("codegreen.rapl.root", "CODEGREEN_RAPL_ROOT");
    private static final Pattern RAPL_ZONE = Pattern.compile(setting("codegreen.rapl.zone", "CODEGREEN_RAPL_ZONE"));
    private static final Pattern RAPL_SUPERSET =
        Pattern.compile(setting("codegreen.rapl.superset", "CODEGREEN_RAPL_SUPERSET"), Pattern.CASE_INSENSITIVE);
    private static final Pattern RAPL_DISJOINT =
        Pattern.compile(setting("codegreen.rapl.disjoint", "CODEGREEN_RAPL_DISJOINT"), Pattern.CASE_INSENSITIVE);
    private static final long POLL_NS = Long.parseLong(setting("codegreen.rapl.poll_ms", "CODEGREEN_RAPL_POLL_MS")) * 1000000L;
    private static final long LOST_AFTER = Long.parseLong(setting("codegreen.rapl.max_consecutive_failures", "CODEGREEN_RAPL_MAX_CONSECUTIVE_FAILURES"));
    private static final long GAP_NS = (long) (Double.parseDouble(setting("codegreen.gap.threshold_factor", "CODEGREEN_GAP_THRESHOLD_FACTOR")) * POLL_NS);
    private static final long[] GAP_EDGES_NS = edgesNs(setting("codegreen.gap.edges_factor", "CODEGREEN_GAP_EDGES_FACTOR"));
    private static final int SLOPE_UPDATES = Integer.parseInt(setting("codegreen.probe.slope_updates", "CODEGREEN_PROBE_SLOPE_UPDATES"));
    private static final long CPU_SLOPE_NS = Long.parseLong(setting("codegreen.probe.cpu_slope_ms", "CODEGREEN_PROBE_CPU_SLOPE_MS")) * 1000000L;
    private static final double CPU_TRACK_NS = Double.parseDouble(setting("codegreen.probe.cpu_track_polls", "CODEGREEN_PROBE_CPU_TRACK_POLLS")) * POLL_NS;
    private static final boolean CAL_ENABLED = Boolean.parseBoolean(setting("codegreen.calibration.enabled", "CODEGREEN_CALIBRATION_ENABLED"));
    private static final int CAL_PAIRS = Integer.parseInt(setting("codegreen.calibration.pairs", "CODEGREEN_CALIBRATION_PAIRS"));
    private static final int RES_CHANGES = Integer.parseInt(setting("codegreen.calibration.resolution_changes", "CODEGREEN_CALIBRATION_RESOLUTION_CHANGES"));
    private static final int CAL_BLOCKS = Integer.parseInt(setting("codegreen.calibration.blocks", "CODEGREEN_CALIBRATION_BLOCKS"));
    private static final String CAL_NS = setting("codegreen.calibration.namespace", "CODEGREEN_CALIBRATION_NAMESPACE");
    private static final String CAL_EMPTY = CAL_NS + ".empty", CAL_PARENT = CAL_NS + ".parent", CAL_CHILD = CAL_NS + ".child";
    private static final int AFFINITY_CPUS = allowedCpus("/proc/self/status");
    private static final long PID = procId("/proc/self/stat");
    // The one provider the poller reads (powercap, named as NEMB names it): its records carry it in provider_uj.
    private static final String PROVIDER = "intel_rapl";

    private static final ThreadMXBean TMX = ManagementFactory.getThreadMXBean();
    private static volatile long pollerTid;  // the cg-rapl poller: its CPU time is the runtime's own, reported as codegreen_cpu_ns
    private static final boolean THREAD_CPU = threadCpu();
    private static final Object OS_BEAN = ManagementFactory.getOperatingSystemMXBean();
    private static final Method PROCESS_CPU = processCpuMethod();

    private static volatile long raplUj = 0L;
    private static volatile long lastPoll = System.nanoTime();
    private static volatile int gapEpoch = 0;
    private static volatile int sink = 0;

    /** Energy knot published at a counter advance: cumulative energy e (uJ) at t, slope rho (uJ/ns) over the last slope_updates advances, horizon (ns) the mean advance period. */
    private static final class Snap {
        final long t, horizon;
        final double e, rho;
        Snap(long t, double e, double rho, long horizon) { this.t = t; this.e = e; this.rho = rho; this.horizon = horizon; }
    }

    /** Process CPU knot published at every poll: the integral v (ns) of the rate at t, the rate rho (process CPU ns per ns), horizon (ns) the mean poll period. */
    private static final class CpuSnap {
        final long t, horizon;
        final double v, rho;
        CpuSnap(long t, double v, double rho, long horizon) { this.t = t; this.v = v; this.rho = rho; this.horizon = horizon; }
    }

    /** Poller coverage, one immutable snapshot per poll so the shutdown hook reads a consistent set. */
    private static final class Stats {
        final long polls, firstNs, lastNs, maxGapNs, failed, partial, advances, firstAdv, lastAdv, gaps, lostNs, samplerCpus;
        final boolean lost;
        final long[] hist;
        Stats(long[] v, boolean lost, long[] hist) {
            polls = v[0]; firstNs = v[1]; lastNs = v[2]; maxGapNs = v[3]; failed = v[4]; partial = v[5]; advances = v[6];
            firstAdv = v[7]; lastAdv = v[8]; gaps = v[9]; lostNs = v[10]; samplerCpus = v[11];
            this.lost = lost; this.hist = hist;
        }
    }

    private static volatile Snap snap = new Snap(0L, 0.0, 0.0, 0L);
    private static volatile CpuSnap cpuSnap = new CpuSnap(0L, 0.0, 0.0, 0L);
    private static volatile Stats stats = new Stats(new long[12], false, new long[GAP_EDGES_NS.length + 1]);
    private static final ArrayList<Long> GAP_INDICES = new ArrayList<Long>();
    private static volatile boolean calibrated = !CAL_ENABLED;
    private static Thread calibrator;
    private static String calibration = null;
    private static long processCpuResolutionNs = -1L;
    private static long calibrationCpuNs = -1L;  // CPU of the calibrating thread: the resolution spin plus every calibration probe

    /** Aggregate of one frame name in one thread. Exclusive values are sums over segments (the stretches between two
     *  probe events of the thread, owned by the frame on top of the stack), inclusive values accrue at the outermost
     *  activation of the name in the thread only (recursion safe). W_E = sum dc*dE/dC, W_T = sum dc*dt/dC (dc thread
     *  CPU, dC the estimated process CPU, dE the extrapolated energy in uJ, dt wall) over the same segments and windows. */
    private static final class Agg {
        final String name;
        long calls, childCalls, inclWall, exclWall, inclCpu, exclCpu, inclRaw, exclRaw, gapSpanned, cpuUnresolved;
        int active;
        double exclWe, exclWt, inclWe, inclWt;
        Agg(String name) { this.name = name; }
    }

    private static final class Frame {
        Agg agg;
        long t0, c0, raw0, exT;
        double p0, e0, exE;
        int epoch;
        boolean outer;
    }

    private static final class State {
        final long tid = procId("/proc/thread-self/stat");
        final String name = Thread.currentThread().getName();
        // concurrent so the exit hook can read every thread's aggregates while that thread still runs (System.exit from another thread)
        final ConcurrentHashMap<String, Agg> agg = new ConcurrentHashMap<String, Agg>();
        Frame[] stack = new Frame[32];
        int depth;
        long lt, lc, lraw;
        double le;

        /** Charge the segment since the previous event to the frame on top of the stack and start the next one. */
        void charge(long t, long c, double e, long raw) {
            if (depth > 0) {
                Frame f = stack[depth - 1];
                long dt = t - lt;
                f.agg.exclWall += dt;
                f.agg.exclCpu += c - lc;
                f.agg.exclRaw += raw - lraw;
                f.exE += e - le;
                f.exT += dt;
            }
            lt = t; lc = c; le = e; lraw = raw;
        }

        void enter(String fn, long t, long c, double p, double e, long raw) {
            charge(t, c, e, raw);
            if (depth > 0) stack[depth - 1].agg.childCalls++;
            Agg a = agg.get(fn);
            if (a == null) {
                a = new Agg(fn);
                agg.put(fn, a);
            }
            a.calls++;
            if (depth == stack.length) stack = Arrays.copyOf(stack, depth * 2);
            Frame f = stack[depth];
            if (f == null) stack[depth] = f = new Frame();
            depth++;
            f.agg = a; f.t0 = t; f.c0 = c; f.p0 = p; f.e0 = e; f.raw0 = raw; f.exE = 0.0; f.exT = 0L; f.epoch = gapEpoch;
            f.outer = ++a.active == 1;
        }

        void exit(String fn, long t, long c, double p, double e, long raw) {
            charge(t, c, e, raw);
            int i = depth - 1;
            while (i >= 0 && !stack[i].agg.name.equals(fn)) i--;
            if (i < 0) return;
            for (int k = depth - 1; k > i; k--) stack[k].agg.active--;
            Frame f = stack[i];
            Agg a = f.agg;
            a.active--;
            if (f.epoch != gapEpoch || t - lastPoll > GAP_NS) a.gapSpanned++;
            long dc = c - f.c0;
            double dp = p - f.p0, r = 0.0;
            if (dp > 0.0) r = Math.min(dc, dp) / dp; else a.cpuUnresolved++;
            a.exclWe += r * f.exE;
            a.exclWt += r * f.exT;
            if (f.outer) {
                a.inclWall += t - f.t0;
                a.inclCpu += dc;
                a.inclRaw += raw - f.raw0;
                a.inclWe += r * (e - f.e0);
                a.inclWt += r * (t - f.t0);
            }
            depth = i;
        }
    }

    private static final ThreadLocal<State> tl = new ThreadLocal<State>() {
        @Override protected State initialValue() {
            State s = new State();
            registry.add(s);
            root.compareAndSet(null, s);
            return s;
        }
    };
    private static final ConcurrentLinkedQueue<State> registry = new ConcurrentLinkedQueue<State>();
    private static final AtomicReference<State> root = new AtomicReference<State>();

    private static final class Domain {
        final String name;
        final RandomAccessFile fd;
        final long range;
        final byte[] buf = new byte[32];
        long last;

        Domain(File dir) throws IOException {
            name = zoneName(dir);
            fd = new RandomAccessFile(new File(dir, "energy_uj"), "r");
            range = Long.parseLong(new String(readAll(new File(dir, "max_energy_range_uj")), ASCII).trim());
            last = read();
        }

        long read() throws IOException {
            fd.seek(0);
            int n = fd.read(buf);
            return Long.parseLong(new String(buf, 0, Math.max(n, 0), ASCII).trim());
        }

        long delta() throws IOException {
            long cur = read();
            long d = cur >= last ? cur - last : cur + range - last;
            last = cur;
            return d;
        }
    }

    // try-with-resources semantics: close always runs; a close failure propagates only when the body succeeded,
    // otherwise the body's own exception stays the one thrown.
    private static void close(Closeable c, boolean bodyOk) throws IOException {
        if (bodyOk) {
            c.close();
            return;
        }
        try {
            c.close();
        } catch (Throwable suppressed) {
        }
    }

    // Files.readAllBytes: the whole file, read to end of file.
    private static byte[] readAll(File f) throws IOException {
        FileInputStream in = new FileInputStream(f);
        boolean ok = false;
        try {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] b = new byte[4096];
            for (int n; (n = in.read(b)) != -1; ) out.write(b, 0, n);
            ok = true;
            return out.toByteArray();
        } finally {
            close(in, ok);
        }
    }

    private static String setting(String prop, String env) {
        String v = System.getProperty(prop, System.getenv(env));
        if (v == null || v.isEmpty()) {
            throw new IllegalStateException("CodeGreen: " + env + " (or -D" + prop + ") is unset; `codegreen project`"
                + " exports it from runtime_injection.env in configs/java.json.");
        }
        return v;
    }

    // "[4.0, 8.0, 16.0]" (factors of the poll period) -> bin edges in ns.
    private static long[] edgesNs(String list) {
        String[] parts = list.replace("[", "").replace("]", "").split(",");
        long[] out = new long[parts.length];
        for (int i = 0; i < out.length; i++) out[i] = (long) (Double.parseDouble(parts[i].trim()) * POLL_NS);
        return out;
    }

    // The id a /proc stat file starts with: /proc/self/stat the pid, /proc/thread-self/stat the OS thread id of the caller.
    // Read, not resolved as a link: JDK 8-11 cache canonical paths, so every thread resolved /proc/thread-self to the first one's.
    private static long procId(String stat) {
        try {
            String v = new String(readAll(new File(stat)), ASCII);
            return Long.parseLong(v.substring(0, v.indexOf(' ')));
        } catch (IOException e) {
            throw new IllegalStateException("CodeGreen: cannot read " + stat + " (" + e + ")", e);
        }
    }

    private static boolean threadCpu() {
        if (!TMX.isCurrentThreadCpuTimeSupported()) return false;
        if (!TMX.isThreadCpuTimeEnabled()) TMX.setThreadCpuTimeEnabled(true);
        return true;
    }

    // com.sun.management is not part of the Java 6 API surface javac checks, and a JVM without it has no process CPU
    // time: reflection, null when unavailable.
    private static Method processCpuMethod() {
        try {
            Method m = Class.forName("com.sun.management.OperatingSystemMXBean").getMethod("getProcessCpuTime");
            return ((Long) m.invoke(OS_BEAN)).longValue() >= 0L ? m : null;
        } catch (Exception e) {
            return null;
        }
    }

    private static long processCpu() {
        try {
            return ((Long) PROCESS_CPU.invoke(OS_BEAN)).longValue();
        } catch (Exception e) {
            throw new IllegalStateException("CodeGreen: process CPU time read failed (" + e + ")", e);
        }
    }

    // CPUs in the Cpus_allowed_list of a /proc status file (process or calling thread).
    private static int allowedCpus(String status) {
        try {
            // Files.readAllLines: the whole file strictly decoded (malformed input throws), then split into lines.
            BufferedReader lines = new BufferedReader(new StringReader(
                ASCII.newDecoder().decode(ByteBuffer.wrap(readAll(new File(status)))).toString()));
            for (String line; (line = lines.readLine()) != null; ) {
                if (!line.startsWith("Cpus_allowed_list:")) continue;
                int n = 0;
                for (String part : line.substring(18).trim().split(",")) {
                    String[] r = part.split("-");
                    n += r.length == 1 ? 1 : Integer.parseInt(r[1]) - Integer.parseInt(r[0]) + 1;
                }
                return n;
            }
        } catch (IOException e) {
            throw affinityError(status, e);
        } catch (NumberFormatException e) {
            throw affinityError(status, e);
        }
        throw new IllegalStateException("CodeGreen: no Cpus_allowed_list in " + status);
    }

    private static IllegalStateException affinityError(String status, Exception e) {
        return new IllegalStateException("CodeGreen: cannot read the CPU affinity from " + status + " (" + e + ")", e);
    }

    private static File[] zones(final Pattern dirName) {
        File[] dirs = new File(RAPL_ROOT).listFiles(new FilenameFilter() {
            public boolean accept(File d, String n) { return dirName.matcher(n).matches(); }
        });
        if (dirs == null) return new File[0];
        Arrays.sort(dirs);
        return dirs;
    }

    private static String zoneName(File dir) {
        try {
            return new String(readAll(new File(dir, "name")), ASCII).trim();
        } catch (IOException e) {
            throw new IllegalStateException("CodeGreen: cannot read RAPL zone name " + dir + " (" + e + ")", e);
        }
    }

    private static Domain[] openDomains() {
        File[] top = zones(RAPL_ZONE);
        List<File> picked = new ArrayList<File>();
        for (File z : top) if (RAPL_SUPERSET.matcher(zoneName(z)).matches()) picked.add(z);
        if (picked.isEmpty()) {
            for (File z : top) {
                picked.add(z);
                for (File s : zones(Pattern.compile(Pattern.quote(z.getName()) + ":\\d+")))
                    if (RAPL_DISJOINT.matcher(zoneName(s)).matches()) picked.add(s);
            }
        }
        if (picked.isEmpty()) {
            throw new IllegalStateException("CodeGreen: no zone matching " + RAPL_ZONE + " under " + RAPL_ROOT
                + "; per-function energy is unavailable on this host.");
        }
        List<Domain> out = new ArrayList<Domain>();
        for (File dir : picked) {
            try {
                out.add(new Domain(dir));
            } catch (IOException e) {
                throw domainError(dir, e);
            } catch (NumberFormatException e) {
                throw domainError(dir, e);
            }
        }
        return out.toArray(new Domain[0]);
    }

    private static IllegalStateException domainError(File dir, Exception e) {
        return new IllegalStateException("CodeGreen: cannot read RAPL domain " + dir
            + " (" + e + "); per-function energy would be wrong. Grant read access to energy_uj.", e);
    }

    /** Energy (uJ) at t: the last knot plus its slope times the time since it, within one advance period either side. */
    private static double energyAt(long t) {
        Snap s = snap;
        long d = t - s.t;
        if (d > s.horizon) d = s.horizon;
        else if (d < -s.horizon) d = -s.horizon;
        return s.e + s.rho * d;
    }

    /** Process CPU (ns) at t: the published integral of the process CPU rate, continued at its rate within one mean poll period either side. */
    private static double processCpuAt(long t) {
        CpuSnap s = cpuSnap;
        long d = t - s.t;
        if (d > s.horizon) d = s.horizon;
        else if (d < -s.horizon) d = -s.horizon;
        return s.v + s.rho * d;
    }

    /**
     * Public checkpoint API (the signature {@code _rewrite_instrumented_for_standalone} rewrites to). Only "enter"
     * and "exit" open and close frames; other types are ignored, as in the event replay. With
     * {@code -Dcodegreen.standalone.legacy=true} each event is also written to System.err as
     * {@code CG_CP|type|name|id|ts_ns|raw_uj|os_tid|thread_cpu_ns|process_cpu_est_ns|energy_est_uj} with the very values
     * the aggregate uses, so a replay of the events reproduces the aggregate.
     */
    public static void checkpoint(String id, String name, String type) {
        if (!calibrated) calibrateOnce();
        boolean enter = "enter".equals(type);
        if (!enter && !"exit".equals(type)) return;
        State s = tl.get();
        long t = System.nanoTime();
        long c = THREAD_CPU ? TMX.getCurrentThreadCpuTime() : 0L;
        double p = processCpuAt(t);
        double e = energyAt(t);
        long raw = raplUj;
        if (LEGACY_EMIT) {
            System.err.println("CG_CP|" + type + "|" + name + "|" + id + "|" + t + "|" + raw + "|" + s.tid
                + "|" + c + "|" + p + "|" + e);
        }
        if (enter) s.enter(name, t, c, p, e, raw); else s.exit(name, t, c, p, e, raw);
    }

    private static void calEmpty() {
        checkpoint("c", CAL_EMPTY, "enter");
        try { sink++; } finally { checkpoint("c", CAL_EMPTY, "exit"); }
    }

    private static void calChild() {
        checkpoint("c", CAL_CHILD, "enter");
        try { sink++; } finally { checkpoint("c", CAL_CHILD, "exit"); }
    }

    private static void calParent() {
        checkpoint("c", CAL_PARENT, "enter");
        try { calChild(); } finally { checkpoint("c", CAL_PARENT, "exit"); }
    }

    // The smallest step of the process CPU clock: its first RES_CHANGES changes while this thread spins (the
    // OperatingSystemMXBean advances in 10 ms ticks on every JDK tested: the poller's process CPU rate spans
    // cpu_slope_ms so that a tick is a small part of it).
    private static long processCpuResolution() {
        if (PROCESS_CPU == null) return -1L;
        long prev = processCpu(), min = Long.MAX_VALUE;
        for (int changes = 0; changes < RES_CHANGES; ) {
            long v = processCpu();
            if (v == prev) continue;
            min = Math.min(min, v - prev);
            prev = v;
            changes++;
        }
        return min;
    }

    private static double[] exclOf(State s, String name) {
        Agg a = s.agg.get(name);
        return a == null ? new double[2] : new double[] { a.exclWall, a.exclCpu };
    }

    private static double median(double[] v) {
        double[] c = v.clone();
        Arrays.sort(c);
        return c.length % 2 == 1 ? c[c.length / 2] : (c[c.length / 2 - 1] + c[c.length / 2]) / 2;
    }

    /**
     * Calibration through the real probe path on the calling thread: per block, the exclusive wall and
     * thread CPU per call of an empty frame (c_self) and of a frame with one empty child (the parent's excess over
     * the child's own is c_child); medians over the blocks. The calibration frames are removed afterwards.
     */
    // First probe of the run, after class initialization (code compiled inside a static initializer keeps class-init
    // checks and costs several times the steady state): the first thread to probe calibrates, the others wait.
    private static synchronized void calibrateOnce() {
        if (calibrated || calibrator == Thread.currentThread()) return;
        calibrator = Thread.currentThread();
        calibration = calibrate();
        calibrated = true;
    }

    private static String calibrate() {
        long cpu0 = THREAD_CPU ? TMX.getCurrentThreadCpuTime() : 0L;
        processCpuResolutionNs = processCpuResolution();
        State s = tl.get();
        double[] selfW = new double[CAL_BLOCKS], selfC = new double[CAL_BLOCKS], childW = new double[CAL_BLOCKS], childC = new double[CAL_BLOCKS];
        for (int b = 0; b < CAL_BLOCKS; b++) {
            double[] e0 = exclOf(s, CAL_EMPTY);
            for (int i = 0; i < CAL_PAIRS; i++) calEmpty();
            double[] e1 = exclOf(s, CAL_EMPTY);
            selfW[b] = (e1[0] - e0[0]) / CAL_PAIRS;
            selfC[b] = (e1[1] - e0[1]) / CAL_PAIRS;
            double[] p0 = exclOf(s, CAL_PARENT), k0 = exclOf(s, CAL_CHILD);
            for (int i = 0; i < CAL_PAIRS; i++) calParent();
            double[] p1 = exclOf(s, CAL_PARENT), k1 = exclOf(s, CAL_CHILD);
            childW[b] = ((p1[0] - p0[0]) - (k1[0] - k0[0])) / CAL_PAIRS;
            childC[b] = ((p1[1] - p0[1]) - (k1[1] - k0[1])) / CAL_PAIRS;
        }
        s.agg.remove(CAL_EMPTY);
        s.agg.remove(CAL_PARENT);
        s.agg.remove(CAL_CHILD);
        if (THREAD_CPU) calibrationCpuNs = TMX.getCurrentThreadCpuTime() - cpu0;
        return "{\"enabled\":true,\"pairs\":" + CAL_PAIRS + ",\"blocks\":" + CAL_BLOCKS
            + ",\"c_self_wall_ns\":" + median(selfW) + ",\"c_child_wall_ns\":" + median(childW)
            + (THREAD_CPU ? ",\"c_self_cpu_ns\":" + median(selfC) + ",\"c_child_cpu_ns\":" + median(childC)
                          : ",\"c_self_cpu_ns\":null,\"c_child_cpu_ns\":null") + "}";
    }

    private static void str(StringBuilder sb, String v) {
        sb.append('"');
        for (int i = 0; i < v.length(); i++) {
            char ch = v.charAt(i);
            if (ch == '"' || ch == '\\') sb.append('\\').append(ch);
            else if (ch < 0x20) sb.append(String.format("\\u%04x", (int) ch));
            else sb.append(ch);
        }
        sb.append('"');
    }

    private static void list(StringBuilder sb, long[] v) {
        sb.append('[');
        for (int i = 0; i < v.length; i++) sb.append(i > 0 ? "," : "").append(v[i]);
        sb.append(']');
    }

    private static void meta(StringBuilder sb, Domain[] domains) {
        // The gap from the last poll to shutdown counts too: a poller that died or never ran shows as one large gap.
        Stats s = stats;
        long now = System.nanoTime();
        double updateMs = (s.advances > 1L ? (double) (s.lastAdv - s.firstAdv) / (s.advances - 1L) : (double) (s.lastNs - s.firstNs)) / 1e6;
        sb.append("CG_CP_META|{\"schema_version\":\"2\",\"pid\":").append(PID)
          .append(",\"marker_reads\":\"last_poll\",\"interval_ms\":").append(POLL_NS / 1e6)
          .append(",\"readings\":").append(s.polls).append(",\"failed_reads\":").append(s.failed)
          .append(",\"partial_readings\":").append(s.partial)
          .append(",\"first_ns\":").append(s.firstNs).append(",\"last_ns\":").append(s.lastNs)
          .append(",\"max_gap_ns\":").append(Math.max(s.maxGapNs, now - s.lastNs))
          .append(",\"affinity_cpus\":").append(AFFINITY_CPUS).append(",\"sampler_affinity_cpus\":").append(s.samplerCpus)
          .append(",\"sampler_cpu\":null,\"codegreen_cpu_ns\":").append(THREAD_CPU && pollerTid != 0L ? String.valueOf(TMX.getThreadCpuTime(pollerTid)) : "null")
          .append(",\"calibration_cpu_ns\":").append(calibrationCpuNs < 0L ? "null" : String.valueOf(calibrationCpuNs))
          .append(",\"gap_threshold_ns\":").append(GAP_NS)
          .append(",\"gaps_over_threshold\":").append(s.gaps).append(",\"gap_hist\":{\"edges_ns\":");
        list(sb, GAP_EDGES_NS);
        sb.append(",\"counts\":");
        list(sb, s.hist);
        sb.append("},\"gap_indices\":[");
        synchronized (GAP_INDICES) {
            for (int i = 0; i < GAP_INDICES.size(); i++) sb.append(i > 0 ? "," : "").append(GAP_INDICES.get(i));
        }
        sb.append("],\"registry\":null,\"concurrent_sessions\":[],\"providers\":[{\"name\":\"" + PROVIDER + "\",\"hardware_type\":\"cpu\",")
          .append("\"energy_source\":\"counter\",\"boundary_source\":\"counter\",\"update_interval_ms\":").append(updateMs)
          .append(",\"counter_group\":\"cpu_package\",\"rejected\":0,\"held\":0,\"lost\":").append(s.lost)
          .append(",\"lost_ns\":").append(s.lostNs).append(",\"domains\":[");
        for (int i = 0; i < domains.length; i++) {
            sb.append(i > 0 ? "," : "");
            str(sb, domains[i].name);
        }
        sb.append("]}],\"calibration\":").append(calibration)
          .append(",\"probe\":{\"thread_cpu\":").append(THREAD_CPU).append(",\"process_cpu\":").append(PROCESS_CPU != null)
          .append(",\"process_cpu_resolution_ns\":").append(processCpuResolutionNs < 0L ? "null" : String.valueOf(processCpuResolutionNs))
          .append(",\"energy_rate\":").append(s.advances > 1L).append(",\"legacy_events\":").append(LEGACY_EMIT).append("}}\n");
    }

    private static void record(StringBuilder sb, State st, Agg a, boolean wt, boolean we, boolean isRoot) {
        sb.append("CG_CP_SUM|{\"schema_version\":\"2\",\"pid\":").append(PID).append(",\"os_tid\":").append(st.tid)
          .append(",\"thread_name\":");
        str(sb, st.name);
        sb.append(",\"name\":");
        str(sb, a.name);
        sb.append(",\"file\":\"\",\"line\":null,\"calls\":").append(a.calls).append(",\"child_calls\":").append(a.childCalls)
          .append(",\"incl_wall_ns\":").append(a.inclWall).append(",\"excl_wall_ns\":").append(a.exclWall)
          .append(",\"incl_cpu_ns\":").append(THREAD_CPU ? String.valueOf(a.inclCpu) : "null")
          .append(",\"excl_cpu_ns\":").append(THREAD_CPU ? String.valueOf(a.exclCpu) : "null")
          .append(",\"excl_we_j\":").append(we ? String.valueOf(a.exclWe / 1e6) : "null")
          .append(",\"excl_wt_ns\":").append(wt ? String.valueOf(a.exclWt) : "null")
          .append(",\"incl_we_j\":").append(we ? String.valueOf(a.inclWe / 1e6) : "null")
          .append(",\"incl_wt_ns\":").append(wt ? String.valueOf(a.inclWt) : "null")
          .append(",\"incl_uj_raw\":").append(a.inclRaw).append(",\"excl_uj_raw\":").append(a.exclRaw)
          .append(",\"gap_spanned_calls\":").append(a.gapSpanned)
          .append(",\"cpu_unresolved_calls\":").append(a.cpuUnresolved).append(",\"open_at_exit\":").append(a.active > 0)
          .append(",\"root_thread\":").append(isRoot)
          .append(",\"provider_uj\":{\"").append(PROVIDER).append("\":{\"incl\":").append(a.inclRaw).append(",\"excl\":").append(a.exclRaw)
          .append(",\"incl_we_j\":").append(we ? String.valueOf(a.inclWe / 1e6) : "null")
          .append(",\"excl_we_j\":").append(we ? String.valueOf(a.exclWe / 1e6) : "null").append("}}}\n");
    }

    private static void flushOnExit(Domain[] domains) {
        // One CG_CP_META line, then one CG_CP_SUM line per (thread, frame), appended in a single write to the file
        // named by CG_CP_CHECKPOINT_FILE (set by the CLI per run). stderr is not reliable here: a JMH-forked JVM's
        // System.err is JMH's forwarding link, which may already be closed when shutdown hooks run, and that
        // silently dropped the hot methods of whole forks. O_APPEND keeps blocks from concurrent forks intact.
        // Threads may still run (System.exit from another thread): their aggregates are read as they stand, and a frame
        // still open (its time since the thread's last event is not charged, its inclusive values not yet accrued) is
        // flagged open_at_exit in its record.
        StringBuilder sb = new StringBuilder(8 * 1024);
        meta(sb, domains);
        boolean wt = THREAD_CPU && PROCESS_CPU != null, we = wt && stats.advances > 1L;
        State rootState = root.get();
        for (State st : registry) {
            for (Agg a : st.agg.values()) {
                if (!a.name.startsWith(CAL_NS)) record(sb, st, a, wt, we, st == rootState);
            }
        }
        String path = System.getenv("CG_CP_CHECKPOINT_FILE");
        try {
            if (path != null && !path.isEmpty()) {
                FileOutputStream out = new FileOutputStream(path, true);
                boolean ok = false;
                try {
                    out.write(sb.toString().getBytes(UTF8));
                    ok = true;
                } finally {
                    close(out, ok);
                }
            } else {
                System.err.print(sb);
                System.err.flush();
            }
        } catch (Exception ex) {
            // Shutdown-hook errors must not crash the JVM; the CLI rejects a
            // run whose instrumented points produced no records.
        }
    }

    private static void poll(final Domain[] domains) {
        long total = 0L, polls = 0L, firstNs = 0L, lastNs = 0L, maxGapNs = 0L, failed = 0L, partial = 0L, consecutive = 0L;
        long advances = 0L, firstAdv = 0L, lastAdv = 0L, gaps = 0L, lostNs = 0L, cpu0 = 0L;
        boolean lost = false;
        double rho = 0.0, cpuV = 0.0, cpuRho = 0.0, cpuQ = Double.POSITIVE_INFINITY;
        final long[] cpuT = new long[(int) (CPU_SLOPE_NS / POLL_NS) + 2], cpuC = new long[cpuT.length];
        final long[] knotT = new long[SLOPE_UPDATES + 1], knotE = new long[SLOPE_UPDATES + 1];
        long[] hist = new long[GAP_EDGES_NS.length + 1];
        final long samplerCpus = allowedCpus("/proc/thread-self/status");
        while (true) {
            long before = total, failedBefore = failed;
            long t0 = System.nanoTime();
            // A failed read leaves that domain's last value in place, so the next good read
            // carries its energy; every failure is counted and reported (failed_reads).
            for (Domain d : domains) {
                try {
                    total += d.delta();
                } catch (IOException e) {
                    failed++;
                } catch (NumberFormatException e) {
                    failed++;
                }
            }
            long now = t0 + (System.nanoTime() - t0) / 2;
            raplUj = total;
            if (failed != failedBefore) { partial++; consecutive++; } else consecutive = 0L;
            lost = consecutive >= LOST_AFTER;
            if (polls == 0L) {
                firstNs = now;
            } else {
                long gap = now - lastNs;
                maxGapNs = Math.max(maxGapNs, gap);
                if (lost) lostNs += gap;
                if (gap > GAP_NS) {
                    int bin = 0;
                    while (bin < GAP_EDGES_NS.length && gap > GAP_EDGES_NS[bin]) bin++;
                    hist[bin]++;
                    gaps++;
                    synchronized (GAP_INDICES) { GAP_INDICES.add(Long.valueOf(polls)); }
                    gapEpoch++;
                }
            }
            lastNs = now;
            polls++;
            if (total != before) {
                if (advances == 0L) firstAdv = now;
                knotT[(int) (advances % knotT.length)] = now;
                knotE[(int) (advances % knotT.length)] = total;
                advances++;
                lastAdv = now;
                if (advances > 1L) {
                    int old = (int) (advances > knotT.length ? advances % knotT.length : 0L);
                    rho = (double) (total - knotE[old]) / (now - knotT[old]);
                }
                snap = new Snap(now, (double) total, rho, advances > 1L ? (lastAdv - firstAdv) / (advances - 1L) : POLL_NS);
            }
            if (PROCESS_CPU != null) {
                long c = processCpu();
                if (polls == 1L) cpu0 = c;
                else {
                    long step = c - cpuC[(int) ((polls - 2L) % cpuT.length)], j = Math.max(0L, polls - 1L - cpuT.length);
                    if (step > 0L && step < cpuQ) cpuQ = step;
                    while (j < polls - 2L && now - cpuT[(int) (j % cpuT.length)] > CPU_SLOPE_NS) j++;
                    int old = (int) (j % cpuT.length);
                    cpuV += cpuRho * (now - cpuSnap.t);
                    double pull = Math.max(0.0, c - cpu0 - cpuV) + Math.min(0.0, c - cpu0 + cpuQ - cpuV);
                    cpuRho = Math.max(0.0, (double) (c - cpuC[old]) / (now - cpuT[old]) + pull / CPU_TRACK_NS);
                }
                cpuT[(int) ((polls - 1L) % cpuT.length)] = now;
                cpuC[(int) ((polls - 1L) % cpuT.length)] = c;
                cpuSnap = new CpuSnap(now, cpuV, cpuRho, polls > 1L ? (now - firstNs) / (polls - 1L) : POLL_NS);
            }
            lastPoll = now;
            stats = new Stats(new long[] { polls, firstNs, lastNs, maxGapNs, failed, partial, advances, firstAdv, lastAdv, gaps, lostNs, samplerCpus },
                              lost, hist.clone());
            java.util.concurrent.locks.LockSupport.parkNanos(POLL_NS);
        }
    }

    static {
        final Domain[] domains = openDomains();
        Runtime.getRuntime().addShutdownHook(new Thread(new Runnable() {
            public void run() { flushOnExit(domains); }
        }, "cg-flush"));
        lastPoll = System.nanoTime();
        Thread poller = new Thread(new Runnable() { public void run() { poll(domains); } }, "cg-rapl");
        poller.setDaemon(true);
        pollerTid = poller.getId();
        poller.start();
    }
}
