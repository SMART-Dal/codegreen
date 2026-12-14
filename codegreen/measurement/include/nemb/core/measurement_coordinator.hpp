#pragma once

#include "energy_provider.hpp"
#include <memory>
#include <vector>
#include <map>
#include <mutex>
#include <shared_mutex>
#include <thread>
#include <atomic>
#include <condition_variable>
#include <chrono>
#include <functional>
#include <future>
#include <string>

namespace codegreen::nemb {

/**
 * @brief Synchronized multi-source energy reading
 * 
 * Contains time-aligned measurements from multiple energy providers
 * with confidence metrics and validation status.
 */
struct SynchronizedReading {
    uint64_t common_timestamp_ns{0};                   ///< Aligned timestamp for all readings
    std::vector<EnergyReading> provider_readings;      ///< Every provider's measurement, valid or not (EnergyReading::valid)
    double total_system_power_watts{0.0};             ///< Aggregated system power of the valid providers (raw, never filtered)
    double filtered_system_power_watts{0.0};          ///< EMA of total_system_power_watts; set only when power_filtered
    bool power_filtered{false};                       ///< real-time filtering was on for this reading
    double total_system_energy_joules{0.0};           ///< Aggregated energy of the valid providers
    double measurement_confidence{0.0};               ///< Overall confidence (0-1)
    
    // Quality metrics
    uint32_t providers_active{0};                      ///< Number of active providers
    uint32_t providers_failed{0};                     ///< Number of failed providers
    bool temporal_alignment_valid{true};               ///< Time alignment succeeded
    double max_provider_uncertainty{0.0};             ///< Worst provider uncertainty
    
    // Cross-validation results
    bool cross_validation_passed{true};               ///< Provider readings are consistent
    double max_provider_deviation{0.0};               ///< Maximum deviation between providers
};

/**
 * @brief Configuration for measurement coordination
 */
struct CoordinatorConfig {
    std::chrono::milliseconds measurement_interval{10};  ///< Target measurement interval
    double cross_validation_threshold{0.1};              ///< 10% deviation threshold
    bool enable_real_time_filtering{false};              ///< Add an EMA power next to the raw power (never replaces it)
    bool enable_outlier_detection{true};                 ///< Remove measurement outliers
    uint32_t measurement_buffer_size{1000};              ///< Circular buffer size
    bool auto_restart_failed_providers{true};            ///< Restart failed providers
    std::chrono::milliseconds provider_restart_interval{30000};  ///< How often to retry failed providers
    uint32_t max_consecutive_failures{5};                ///< Failed reads (or devices' failed reads) before a provider/device is lost
    std::string sampler_cpu{"off"};                      ///< "auto" | "off" | CPU number the sampler thread is pinned to (see resolve_sampler_cpu)
    std::function<void(const SynchronizedReading&)> on_reading;  ///< Called by the sampler thread with every buffered reading
};

/**
 * @brief CPU for the sampler thread under `spec` ("auto" | "off" | number), -1 for none. "auto" is the first CPU of the
 * process's allowed set that is not in CODEGREEN_WORKLOAD_CPUS (taskset syntax, e.g. "0-3,8"; set by the launcher), none
 * when that variable is unset. CODEGREEN_SAMPLER_CPU, when set, replaces `spec` ("off" means no pin). A malformed spec throws
 * std::runtime_error. A CPU number outside the process's allowed set, or "auto" with every allowed CPU taken, does not
 * throw: -1 is returned and `shares` (when given) receives the reason, the sampler then sharing the workload's CPUs.
 * Linux only; elsewhere always -1.
 */
int resolve_sampler_cpu(const std::string& spec, std::string* shares = nullptr);

/**
 * @brief Central coordinator for multi-source energy measurements
 * 
 * Manages multiple energy providers, synchronizes their measurements,
 * performs cross-validation, and provides unified energy readings.
 * 
 * Key responsibilities:
 * - Multi-source measurement synchronization
 * - Temporal alignment of measurements with different update rates
 * - Cross-validation between providers
 * - Real-time noise filtering and outlier detection
 * - Automatic failover and provider management
 */
class MeasurementCoordinator {
public:
    explicit MeasurementCoordinator(const CoordinatorConfig& config = CoordinatorConfig{});
    ~MeasurementCoordinator();
    
    // Core functionality
    
    /**
     * @brief Add an initialized, self-tested provider (detect_available_providers does both)
     * @param provider Unique pointer to energy provider
     * @param name Key for the provider (registry name); empty = provider->get_name()
     * @return true if the provider is available and was added before start_measurements()
     */
    bool add_provider(std::unique_ptr<EnergyProvider> provider, const std::string& name = "");
    
    /**
     * @brief Remove a provider by name
     * @param provider_name Name of provider to remove
     * @return true if provider was found and removed
     */
    bool remove_provider(const std::string& provider_name);
    
    /**
     * @brief Start coordinated measurements
     * @return true if measurement system started successfully
     */
    bool start_measurements();
    
    /**
     * @brief Stop coordinated measurements
     */
    void stop_measurements();
    
    /**
     * @brief Get current synchronized reading from all providers (boundary: their get_boundary_reading(shared))
     * @return SynchronizedReading with aligned measurements
     */
    SynchronizedReading get_synchronized_reading(bool boundary = false, bool shared = false);

    /**
     * @brief Take one sampler reading now. A failed provider read is counted in that provider's rejected count and
     * leaves the reading's other providers valid (per-provider validity); the reading is rejected (counted in
     * rejected_readings(), returns false) only when no provider read succeeded.
     */
    bool sample_now(SynchronizedReading& out);
    
    /**
     * @brief Get time-aligned measurements over a specific duration
     * @param duration Duration to collect measurements
     * @return Vector of synchronized readings
     */
    std::vector<SynchronizedReading> collect_measurements_for_duration(
        std::chrono::milliseconds duration);
    
    // Provider management
    
    /**
     * @brief Get list of active provider names
     * @return Vector of provider names currently active
     */
    std::vector<std::string> get_active_providers() const;
    
    /**
     * @brief Get list of failed provider names
     * @return Vector of provider names currently failed
     */
    std::vector<std::string> get_failed_providers() const;
    
    /**
     * @brief Get provider specifications
     * @return Map of provider name to specification
     */
    std::map<std::string, EnergyProviderSpec> get_provider_specifications() const;
    
    /**
     * @brief Manually restart a failed provider
     * @param provider_name Name of provider to restart
     * @return true if restart was successful
     */
    bool restart_provider(const std::string& provider_name);
    
    /**
     * @brief Get all currently buffered readings
     * @return Vector of synchronized readings in chronological order
     */
    std::vector<SynchronizedReading> get_buffered_readings() const;
    /** Readings at or after since_ns, chronological; copies only those (a drain costs its new readings, not the buffer) and
     *  marks them read: overwriting a read reading is no loss (buffer_wrapped). */
    std::vector<SynchronizedReading> get_readings_since(uint64_t since_ns) const;
    
    /**
     * @brief Resize the circular buffer, keeping the newest readings in order. Readings that no
     * longer fit are dropped and reported through buffer_wrapped(). Returns false for size 0.
     */
    bool set_buffer_size(size_t size);

    /**
     * @brief Set the sampling interval at runtime (safe while sampling).
     * @param interval_ms New interval in milliseconds; clamped to [1, 60000]
     */
    void set_measurement_interval_ms(int interval_ms);

    /** @brief Per-provider counts keyed by provider name; inputs for the sampler report. */
    struct ProviderCounts {
        uint64_t rejected{0};   ///< sampler readings rejected because this provider's read failed
        uint64_t held{0};       ///< device reads the provider answered with a held value
        uint64_t boundary_held{0}, boundary_held_max_ns{0};  ///< boundary reads answered from the previous one; longest span
        uint64_t restarts{0};   ///< re-initializations; each is a discontinuity in its cumulative energy
        std::map<std::string, CounterCheck> counter_check;  ///< EnergyProvider::counter_checks()
        uint64_t readings{0};      ///< successful non-boundary reads (sampler, one-shot)
        uint64_t last_ns{0};       ///< monotonic time of the last successful non-boundary read
        uint64_t max_stall_ns{0};  ///< longest span its cumulative energy did not change across those reads (incl. the tail)
        bool lost{false};          ///< marked failed (more than max_consecutive_failures failed reads) and not restarted since
        uint64_t lost_ns{0};       ///< monotonic time it was last marked failed, 0 = never
        std::vector<std::string> domains;  ///< energy domains of its last valid reading
    };
    std::map<std::string, ProviderCounts> provider_counts() const;

    // Statistics and diagnostics
    
    /**
     * @brief Get measurement statistics
     */
    struct CoordinatorStatistics {
        uint64_t total_synchronized_readings{0};
        uint64_t failed_synchronizations{0};
        double average_measurement_latency_ms{0.0};
        double average_temporal_alignment_error_ms{0.0};
        uint32_t cross_validation_failures{0};
        std::map<std::string, uint64_t> provider_success_counts;
        std::map<std::string, uint64_t> provider_failure_counts;
    };
    
    CoordinatorStatistics get_statistics() const;
    
    /**
     * @brief Reset all statistics counters
     */
    void reset_statistics();
    
    /**
     * @brief Check if coordinator is running
     * @return true if measurement coordination is active
     */
    bool is_running() const { return running_.load(); }

    /** @brief True once the ring buffer has overwritten its oldest reading. */
    bool buffer_wrapped() const { return lost_unread_.load(); }  ///< a reading was overwritten before any reader had it
    /** @brief Sampler readings not buffered because a provider failed. */
    uint64_t rejected_readings() const { return rejected_readings_.load(); }
    std::chrono::milliseconds measurement_interval() const { return std::chrono::milliseconds(interval_ms_.load()); }
    /** @brief Smallest and largest sampling interval in effect since start_measurements(). */
    int64_t interval_ms_min() const { return interval_ms_min_.load(); }
    int64_t interval_ms_max() const { return interval_ms_max_.load(); }
    uint32_t buffer_capacity() const { std::lock_guard<std::mutex> l(readings_mutex_); return config_.measurement_buffer_size; }
    /** @brief CPUs in the process affinity mask and in the sampler thread's mask, captured at start (-1 unreadable). */
    int affinity_cpus() const { return affinity_cpus_.load(); }
    int sampler_affinity_cpus() const { return sampler_affinity_cpus_.load(); }
    /** @brief CPU the sampler thread is pinned to, -1 when not pinned. */
    int sampler_cpu() const { return sampler_cpu_.load(); }
    /** @brief OS thread id of the sampler thread (-1 where there is none), so a caller can leave it out when it moves the process's other threads. */
    int sampler_tid() const { return sampler_tid_; }
    /** @brief CPU time (ns) NEMB's own threads (sampler, provider health) have used: live while running, else the total at stop. */
    uint64_t own_cpu_ns();
    /** @brief Sampler-placement warnings found at start (code -> message): SAMPLER_SHARES_WORKLOAD_CPUS when the sampler could
     * not be kept off the workload's CPUs, WORKLOAD_CPUS_OUTSIDE_MASK when CODEGREEN_WORKLOAD_CPUS names CPUs the process may not use. */
    const std::map<std::string, std::string>& sampler_warnings() const { return sampler_warnings_; }
    /**
     * @brief Placement check at report time: the start warnings plus SAMPLER_SHARES_WORKLOAD_CPUS when any other thread of the
     * process (/proc/self/task, each Cpus_allowed_list) may still run on the sampler's CPU. `thread_check` is "not_pinned" (no
     * sampler CPU), "ok", "shared", or "unavailable" (not Linux).
     */
    struct CpuReport { std::string thread_check; std::map<std::string, std::string> warnings; };
    CpuReport sampler_cpu_report() const;
    /** @brief A task run by the health thread every `interval` (before start_measurements); used for the session registry rescan. */
    void set_periodic(std::function<void()> task, std::chrono::milliseconds interval) { periodic_ = std::move(task); periodic_interval_ = interval; }

private:
    // Configuration
    CoordinatorConfig config_;
    
    // Provider management
    struct ProviderState {
        std::unique_ptr<EnergyProvider> provider;
        bool active{false};
        bool failed{false};
        std::chrono::steady_clock::time_point last_successful_reading;
        std::chrono::steady_clock::time_point last_restart_attempt;
        uint32_t consecutive_failures{0};
        uint64_t rejected{0};
        uint64_t restarts{0};
        uint64_t readings{0}, last_ns{0}, advance_ns{0}, max_stall_ns{0}, lost_ns{0};  // see ProviderCounts
        double last_j{0};
        std::vector<std::string> domains;
        EnergyReading last_reading;
    };
    
    std::map<std::string, ProviderState> providers_;
    mutable std::shared_mutex providers_mutex_;
    
    // Measurement coordination
    std::atomic<bool> running_{false};
    std::thread measurement_thread_;
    std::thread provider_health_thread_;
    
    // Synchronization and buffering
    mutable std::mutex readings_mutex_;
    std::condition_variable readings_condition_;
    std::vector<SynchronizedReading> readings_buffer_;
    mutable std::mutex pending_mutex_;                 ///< guards pending_; taken after readings_mutex_, never before it
    std::vector<SynchronizedReading> pending_;         ///< readings taken while a reader held readings_mutex_, oldest first
    std::atomic<size_t> buffer_write_index_{0};
    std::atomic<bool> buffer_full_{false};
    std::atomic<bool> lost_unread_{false};
    mutable std::atomic<int64_t> read_upto_ns_{0};      ///< newest timestamp a get_readings_since caller received
    std::atomic<uint64_t> rejected_readings_{0};
    std::atomic<int64_t> interval_ms_, interval_ms_min_, interval_ms_max_;
    std::atomic<uint64_t> interval_gen_{0};  // bumped on every interval change; wakes a sleeping sampler
    std::atomic<int> affinity_cpus_{-1}, sampler_affinity_cpus_{-1}, sampler_cpu_{-1};
    std::atomic<uint64_t> own_cpu_ns_{0};
    std::map<std::string, std::string> sampler_warnings_;  // set at start, before the sampler thread exists
    std::promise<int> sampler_tid_promise_;                // the sampler thread's tid, set by measurement_loop
    int sampler_tid_{-1};
    std::function<void()> periodic_;
    std::chrono::milliseconds periodic_interval_{0};

    // Shutdown synchronization
    mutable std::mutex shutdown_mutex_;
    std::condition_variable shutdown_cv_;
    
    // Statistics
    mutable std::mutex stats_mutex_;
    CoordinatorStatistics statistics_;

    // Real-time filtering state (non-static for thread safety)
    double filtered_power_{0.0};
    bool filter_first_reading_{true};
    
    // Private methods
    
    /**
     * @brief Main measurement loop (runs in separate thread)
     */
    void measurement_loop();
    
    /**
     * @brief Provider health monitoring loop (runs in separate thread)
     */
    void provider_health_loop();
    
    /**
     * @brief Collect readings from all active providers
     * @return Map of provider name to reading
     */
    std::map<std::string, EnergyReading> collect_provider_readings(bool boundary = false, bool shared = false);
    
    /**
     * @brief Time-align measurements from different providers
     * @param provider_readings Raw readings from providers
     * @return Time-aligned synchronized reading
     */
    SynchronizedReading align_measurements(
        const std::map<std::string, EnergyReading>& provider_readings);
    
    /**
     * @brief Cross-validate measurements between providers
     * @param reading Synchronized reading to validate
     * @return true if cross-validation passed
     */
    bool cross_validate_measurements(SynchronizedReading& reading);
    
    /**
     * @brief Apply real-time filtering to measurements
     * @param reading Synchronized reading to filter
     */
    void apply_real_time_filtering(SynchronizedReading& reading);
    
    /**
     * @brief Add reading to circular buffer
     * @param reading Synchronized reading to buffer
     */
    void buffer_reading(const SynchronizedReading& reading);
    void append_locked(const SynchronizedReading& reading);  ///< caller holds readings_mutex_

    /** @brief Buffered readings in chronological order; caller holds readings_mutex_. */
    std::vector<SynchronizedReading> ordered_readings_locked() const;

    /**
     * @brief Check and restart failed providers
     */
    void check_provider_health();
    
    /**
     * @brief Update measurement statistics
     * @param reading Processed synchronized reading
     * @param success Whether measurement was successful
     */
    void update_statistics(const SynchronizedReading& reading, bool success);
};

} // namespace codegreen::nemb