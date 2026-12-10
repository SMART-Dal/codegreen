package codegreen.runtime;

/**
 * CodeGreen Runtime for Java
 *
 * Provides lightweight energy measurement with automatic invocation tracking.
 * The NEMB C++ backend handles all invocation counting, keeping this runtime simple.
 */
public class CodeGreenRuntime {
    private static boolean initialized = false;

    static {
        String libPath = System.getProperty("codegreen.lib.path");
        if (libPath != null) {
            System.load(libPath);
        } else {
            System.loadLibrary("codegreen-nemb");
        }
        checkLibrary();
    }

    // The loaded library must be the ABI and version the launcher expects (-Dcodegreen.expected.abi, -Dcodegreen.expected.nemb:
    // "<version>" or "<version>+<build id>"), as the Python loader requires of every path.
    private static void checkLibrary() {
        int abi = Integer.getInteger("codegreen.expected.abi", -1);
        String expected = System.getProperty("codegreen.expected.nemb");
        if (abi < 0 || expected == null) {
            throw new IllegalStateException("NEMB_VERSION_MISMATCH: the launcher did not pass codegreen.expected.abi and codegreen.expected.nemb");
        }
        int actualAbi;
        String version;
        try {
            actualAbi = nemb_abi_version();
            version = nemb_version();
        } catch (UnsatisfiedLinkError e) {
            throw new IllegalStateException("NEMB_VERSION_MISMATCH: the loaded library exports no version (older than ABI 5); this runtime needs ABI "
                + abi + ", version " + expected, e);
        }
        String compared = expected.indexOf('+') >= 0 ? version : version.split("\\+")[0];
        if (actualAbi != abi || !compared.equals(expected)) {
            throw new IllegalStateException("NEMB_VERSION_MISMATCH: library is ABI " + actualAbi + ", version " + version
                + "; this runtime needs ABI " + abi + ", version " + expected);
        }
    }

    // Native methods from C++ API
    private static native void nemb_mark_checkpoint(String name);
    private static native void nemb_report_at_exit();
    private static native int nemb_abi_version();
    private static native String nemb_version();

    private static synchronized void initialize() {
        if (!initialized) {
            try {
                Runtime.getRuntime().addShutdownHook(new Thread(new Runnable() {
                    public void run() {
                        try {
                            nemb_report_at_exit();
                        } catch (UnsatisfiedLinkError e) {}
                    }
                }));
                initialized = true;
            } catch (Exception e) {}
        }
    }

    /**
     * Mark a checkpoint.
     *
     * Invocation tracking is handled automatically by the NEMB C++ backend.
     * Each call to the same checkpoint gets a unique invocation counter (#inv_N).
     *
     * @param id Unique checkpoint ID
     * @param name Function/block name
     * @param type Checkpoint type (enter, exit, etc.)
     */
    public static void checkpoint(String id, String name, String type) {
        if (!initialized) initialize();

        // Simple pass-through - invocation counter added by backend
        nemb_mark_checkpoint(type + ":" + name + ":" + id);
    }
}
