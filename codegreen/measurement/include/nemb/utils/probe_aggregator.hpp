#pragma once

#include <atomic>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

namespace codegreen::nemb::probe {

/**
 * Energy per provider at an arbitrary time from the sampler's readings, for probes that cannot wait for post-hoc
 * interpolation. The single writer (the sampler thread) publishes each reading's (time, cumulative joules per
 * provider); a reader gets each provider's latest reading plus its power over the last `slope_updates` readings times
 * the time since it, within one reading period either side (seqlock: probes take no lock). A provider absent from a
 * reading keeps its last value (its energy stops advancing: a lost provider adds nothing); before the first reading
 * every energy is 0.
 */
class EnergyKnots {
public:
    EnergyKnots(std::vector<std::string> providers, unsigned slope_updates);
    /** Writer only: readings are (provider id, cumulative joules) pairs of the providers that read successfully. */
    void publish(uint64_t t_ns, const std::vector<std::pair<std::string, double>>& readings);
    /** out[0..size()) = every provider's energy at t_ns; out is resized to 2*size() (the second half is scratch). */
    void at(uint64_t t_ns, std::vector<double>& out) const;
    size_t size() const { return names_.size(); }
    const std::vector<std::string>& names() const { return names_; }

private:
    std::vector<std::string> names_;
    std::vector<uint64_t> ring_t_;   // writer only: ring of reading times and per-provider energies
    std::vector<double> ring_e_, cur_;
    uint64_t count_{0};
    std::atomic<uint64_t> seq_{0}, t_{0}, horizon_{0};
    std::unique_ptr<std::atomic<uint64_t>[]> e_bits_, rho_bits_;
};

/** One CG_CP_SUM v2 record (schemas/cp_sum.schema.json); cpu values are -1 where the clock is unavailable. The
 *  energy sums are per provider (order of Aggregator::providers()): raw uJ deltas and W_E in J, inclusive and exclusive. */
struct Record {
    int64_t pid{0}, os_tid{0};
    std::string thread_name, name;
    uint64_t calls{0}, child_calls{0}, cpu_unresolved_calls{0};
    int64_t incl_wall_ns{0}, excl_wall_ns{0}, incl_cpu_ns{0}, excl_cpu_ns{0};
    double incl_wt_ns{0}, excl_wt_ns{0};
    std::vector<double> incl_uj, excl_uj, incl_we_j, excl_we_j;
    bool root_thread{false};
};

struct Window { bool any{false}; uint64_t first_ns{0}, last_ns{0}; };

/**
 * Thread-local aggregation of enter/exit markers into per-(thread, frame) sums: no lock and no event list on the
 * hot path (a lock is taken once per thread, at its first marker). Markers are "type:name:id"; "enter" opens a frame
 * keyed by "name:id" (the engine splits it, ids may contain ':'), "exit" closes the innermost open frame of the thread
 * (instrumented frames are properly nested: try/finally or RAII), other types are ignored. A segment is the stretch
 * of one thread between two consecutive markers, owned by the frame on top of its stack; its energy comes from
 * `EnergyKnots` at the two marker times. A frame's exclusive energy and wall time are weighted at its exit by
 * r = min(dc, dC)/dC (dc thread CPU, dC process CPU over its window), W_E = sum r*dE, W_T = sum r*dt; the outermost
 * activation of a name adds its window's own to the inclusive sums (recursion safe). A window in which the process
 * CPU clock did not advance has no ratio and counts in cpu_unresolved_calls. Frames whose key starts with
 * `calibration_namespace` are aggregated like any other but are not counted and not part of the root window.
 */
class Aggregator {
public:
    Aggregator(std::function<uint64_t()> wall_ns, const EnergyKnots& knots, std::string calibration_namespace);
    ~Aggregator();
    /** Fold one marker in; false when the marker is a calibration frame (the caller does not count it). */
    bool mark(std::string_view marker);
    /** Records of every thread: call once the probes are quiescent (at report time). */
    std::vector<Record> collect() const;
    /** CPU time of the calibrating threads: per thread, from its first to its last calibration marker (0 without calibration frames). */
    int64_t calibration_cpu_ns() const;
    /** First and last non-calibration marker time over all threads. */
    Window window() const;
    /** Most threads inside instrumented frames at once. */
    int peak_threads() const { return peak_.load(); }
    const std::vector<std::string>& providers() const { return knots_.names(); }
    static bool thread_cpu_available();
    static bool process_cpu_available();

private:
    struct ThreadState;
    ThreadState& state();
    std::function<uint64_t()> wall_;
    const EnergyKnots& knots_;
    std::string ns_;
    uint64_t gen_;
    mutable std::mutex registry_mutex_;
    std::vector<std::unique_ptr<ThreadState>> threads_;
    std::atomic<int> active_{0}, peak_{0};
};

}  // namespace codegreen::nemb::probe
