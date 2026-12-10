#pragma once

/**
 * @file codegreen_energy.hpp
 * @brief CodeGreen Energy Measurement API - Industry Standard Interface
 * 
 * This is the main API for CodeGreen's Native Energy Measurement Backend (NEMB).
 * Designed for maximum accuracy, minimal overhead, and ease of use.
 * 
 * Key Features:
 * - Sub-microsecond precision timing
 * - <0.1% measurement overhead 
 * - <1% typical measurement uncertainty
 * - Automatic hardware detection and configuration
 * - Industry-standard API design
 * 
 * Usage Examples:
 * 
 * Simple measurement:
 * @code
 * #include <codegreen_energy.hpp>
 * 
 * codegreen::EnergyMeter meter;
 * auto baseline = meter.read();
 * // ... run workload ...
 * auto result = meter.read();
 * double energy_joules = result.energy - baseline.energy;
 * @endcode
 * 
 * Scoped measurement:
 * @code
 * {
 *     codegreen::ScopedEnergyMeter meter("workload_name");
 *     // ... run workload ...
 * } // Automatically prints results
 * @endcode
 */

#include <cstdint>
#include <string>
#include <chrono>
#include <vector>
#include <map>
#include <memory>
#include <optional>
#include <set>

namespace codegreen {

namespace nemb { struct SynchronizedReading; }


/**
 * @brief Energy measurement result
 * 
 * Contains energy readings with accuracy and context information.
 * All values are normalized to standard units (Joules, Watts, etc.)
 */
struct EnergyResult {
    // Primary measurements
    double energy_joules{0.0};              ///< Total energy consumption in Joules
    double power_watts{0.0};                ///< Current power consumption in Watts
    uint64_t timestamp_ns{0};               ///< High-precision timestamp
    
    // Quality metrics
    double uncertainty_percent{0.0};        ///< Measurement uncertainty (0-100%)
    double confidence{1.0};                 ///< Confidence level (0-1)
    bool is_valid{false};                   ///< Whether measurement is valid
    
    // Hardware context
    double cpu_temperature_c{0.0};          ///< CPU temperature in Celsius  
    uint32_t cpu_frequency_mhz{0};          ///< CPU frequency in MHz
    
    // Component breakdown (when available)
    std::map<std::string, double> components; ///< Per-domain energy of the valid providers; signed, a failed domain reads negative
    uint32_t negative_components{0};          ///< Components with a negative value (failed domain reads)
    std::map<std::string, std::string> domain_provider;               ///< domain -> the provider that reports it
    std::map<std::string, double> provider_energy_joules;             ///< valid providers' cumulative energy; energy_joules is their sum
    std::map<std::string, std::vector<std::string>> lost_providers;   ///< providers whose read failed, with their domains
    
    // Metadata
    std::string provider_info;              ///< Hardware provider information
    std::string error_message;              ///< Error details (if any)
    
    /**
     * @brief Check if measurement meets accuracy requirements
     * @param max_uncertainty_percent Maximum acceptable uncertainty
     * @return true if measurement is sufficiently accurate
     */
    bool is_accurate(double max_uncertainty_percent = 5.0) const {
        return is_valid && uncertainty_percent <= max_uncertainty_percent && confidence >= 0.9;
    }
    
    /**
     * @brief Get human-readable summary
     * @return Formatted string with key metrics
     */
    std::string summary() const;
};

/**
 * @brief Energy measurement difference
 * 
 * Result of subtracting two EnergyResult measurements to get energy consumed
 * during a specific time period.
 */
struct EnergyDifference {
    double energy_joules{0.0};              ///< Energy consumed in Joules
    double average_power_watts{0.0};        ///< Average power consumption
    double duration_seconds{0.0};           ///< Time duration of measurement
    double uncertainty_percent{0.0};        ///< Combined measurement uncertainty
    bool is_valid{false};                   ///< Whether difference is valid
    
    // Component breakdown
    std::map<std::string, double> component_energy; ///< Energy per component; signed, never dropped
    std::map<std::string, double> component_power;  ///< Average power per component
    uint32_t negative_components{0};                ///< Components with a negative delta or a negative (failed) end/start value
    std::vector<std::string> lost_providers;        ///< providers whose read failed at the start or the end: no energy of theirs is in the total
    std::vector<std::string> lost_domains;          ///< their domains: no value, never a zero
    std::map<std::string, double> provider_energy;  ///< energy delta of each provider that read at both ends (energy_joules is their sum)
    std::map<std::string, std::vector<std::string>> provider_domains;  ///< every provider seen (lost ones included) with its domains
    
    std::string summary() const;
};

/**
 * @brief Configuration for NEMB energy measurements
 * 
 * Allows customization of measurement behavior. Most users should use
 * the defaults, which are optimized for accuracy.
 */
struct NEMBConfig {
    // Performance settings  
    bool minimize_overhead{true};            ///< Optimize for minimal impact
    bool prefer_accuracy_over_speed{true};  ///< Prioritize accuracy vs speed
    std::chrono::milliseconds timeout{5000}; ///< Maximum initialization time
    
    // Provider selection (usually auto-detected)
    std::vector<std::string> preferred_providers; ///< Provider preference order
    bool allow_fallback_providers{true};     ///< Use fallback if preferred unavailable
    
    // Advanced settings (expert use only)
    std::optional<uint32_t> measurement_frequency_hz; ///< Override sampling frequency
    bool enable_debug_logging{false};        ///< Enable detailed logging
    
    /**
     * @brief Create default configuration optimized for accuracy
     */
    static NEMBConfig accuracy_optimized();
    
    /**
     * @brief Create configuration optimized for minimal overhead
     */
    static NEMBConfig performance_optimized();
    
    /**
     * @brief Load configuration from CodeGreen config file
     * @param config_path Optional path to config file
     */
    static NEMBConfig from_config_file(const std::string& config_path = "");
};

/**
 * @brief Main energy measurement interface
 * 
 * Thread-safe energy meter with automatic hardware detection and configuration.
 * Designed for both interactive use and embedded in larger applications.
 */
class EnergyMeter {
public:
    /**
     * @brief Create energy meter with default configuration
     * 
     * Automatically detects available hardware and loads configuration
     * from CodeGreen config file. This is the recommended constructor
     * for most use cases.
     */
    EnergyMeter();
    
    /**
     * @brief Create energy meter with custom configuration
     * @param config Custom measurement configuration
     */
    explicit EnergyMeter(const NEMBConfig& config);
    
    /**
     * @brief Destructor - ensures clean shutdown
     */
    ~EnergyMeter();
    
    // Disable copy construction (use move semantics)
    EnergyMeter(const EnergyMeter&) = delete;
    EnergyMeter& operator=(const EnergyMeter&) = delete;
    
    // Enable move semantics
    EnergyMeter(EnergyMeter&&) noexcept;
    EnergyMeter& operator=(EnergyMeter&&) noexcept;
    
    /**
     * @brief Check if energy measurement is available
     * @return true if energy measurement hardware is detected and functional
     */
    bool is_available() const;
    
    /**
     * @brief Get information about detected energy providers
     * @return Vector of provider names and capabilities
     */
    std::vector<std::string> get_provider_info() const;
    
    /**
     * @brief Take an energy measurement
     * @return Current energy state with accuracy metrics
     * 
     * This is the primary measurement API. The returned EnergyResult contains
     * cumulative energy consumption since system boot (or provider initialization).
     * 
     * For workload measurement, take a baseline reading before the workload
     * and subtract it from the post-workload reading.
     */
    EnergyResult read();
    
    /**
     * @brief Measure energy consumption of a function/lambda
     * @param workload Function to measure
     * @param name Optional name for logging/reporting
     * @return Energy consumed during function execution
     * 
     * Example:
     * @code
     * auto energy = meter.measure([]() {
     *     // workload code here
     * }, "matrix_multiply");
     * @endcode
     */
    template<typename Func>
    EnergyDifference measure(Func&& workload, const std::string& name = "");
    
    /**
     * @brief Start continuous measurement session
     * @param name Session name for logging
     * @return Session ID for later reference
     * 
     * Use this for long-running measurements where you want to track
     * energy consumption over time with minimal overhead.
     */
    uint64_t start_session(const std::string& name = "");
    
    /**
     * @brief End measurement session and get results
     * @param session_id Session ID from start_session()
     * @return Energy consumed during the entire session
     */
    EnergyDifference end_session(uint64_t session_id);

    /**
     * @brief Get sampled time-series readings buffered since a timestamp
     * @param since_ts_ns Lower bound (ns since epoch); 0 = all buffered
     */
    std::vector<nemb::SynchronizedReading> get_time_series_since(uint64_t since_ts_ns) const;

    /** @brief Resize the circular sampling buffer keeping the newest readings; dropped ones set sampler.wrapped. */
    bool set_buffer_size(size_t n);

    /** @brief Set sampling interval at runtime; clamped to [1, 60000] ms. */
    void set_measurement_interval_ms(int ms);

    /**
     * @brief Get current measurement configuration
     * @return Current configuration settings
     */
    const NEMBConfig& get_config() const;
    
    /**
     * @brief Run self-test to validate measurement accuracy
     * @return true if self-test passes
     * 
     * Performs internal validation to ensure measurement accuracy.
     * Recommended to run once after initialization in production systems.
     */
    bool self_test();
    
    /**
     * @brief Mark a named checkpoint in the measurement stream
     * @param name Name of the checkpoint
     * 
     * Extremely lightweight call that just records a timestamp and name.
     * Use this for high-accuracy profiling with minimal overhead.
     */
    void mark_checkpoint(const std::string& name);

    /** @brief In a fork child: surrender the session registration (close only); the parent's measurement is untouched. */
    void after_fork_child();
    /** @brief Run id of this process: CODEGREEN_RUN_ID, or one generated in memory (the environment is never written). */
    std::string run_id() const;
    
    /**
     * @brief Get all recorded checkpoint measurements correlated with high-res energy data
     * @return Vector of correlated checkpoint measurements
     */
    struct CorrelatedCheckpoint {
        std::string name;
        uint64_t timestamp_ns;
        double cumulative_energy_joules{0};
        double instantaneous_power_watts{0};
        size_t ri{0};                       // index of the upper bracketing reading (== readings.size() after the last)
        std::string clamp{"none"};          // none | before_first | after_last
        std::map<std::string, double> provider_j;  // cumulative joules per provider, interpolated between that provider's own valid readings; cumulative_energy_joules is their sum less the excluded (lost) providers
        std::vector<std::string> provider_clamped; // providers in the total with no valid reading on one side of the marker: their value is their nearest valid one
        // Per-checkpoint exact perf counters (macOS kpc only, zero on other platforms)
        uint64_t cycles{0};
        uint64_t instructions{0};
        uint64_t cache_misses{0};
        uint64_t branch_misses{0};
    };
    /** @brief One selected provider: facts from its EnergyProviderSpec plus per-provider sampler counts. */
    struct ProviderInfo {
        std::string name, hardware_type, energy_source, boundary_source, counter_group;  // boundary_source: session start/stop reads
        double update_interval_ms{0};  // 0 = unknown
        uint64_t rejected{0}, held{0}, boundary_held{0}, boundary_held_max_ns{0};
        struct CounterCheck { double counter_j{0}, integral_j{0}; uint64_t span_ns{0}, reads{0}; };
        std::map<std::string, CounterCheck> counter_check;  // per domain: boundary counter vs power integral, same span
        uint64_t readings{0}, last_ns{0}, max_stall_ns{0};  // non-boundary reads: count, last time, longest unchanged span
        bool lost{false};                                   // marked failed and not restarted: its share of the total is missing
        uint64_t lost_ns{0};                                // monotonic time it was last marked failed, 0 = never
        std::vector<std::string> domains;                   // its energy domains (those a lost provider no longer reports)
        double window_updates{0};  // the root window (first to last marker; the sampler's span without two markers) in this provider's resolutions, max(sampler interval, update_interval_ms)
    };
    struct Peer { int pid{0}; std::string name; };
    struct SamplerStats {
        int64_t interval_ms{0}, interval_ms_min{0}, interval_ms_max{0};
        size_t buffer_capacity{0}, readings{0};
        bool wrapped{false};
        uint64_t rejected_readings{0}, failed_reads{0}, provider_restarts{0}, dropped_checkpoints{0};
        uint64_t first_ns{0}, last_ns{0}, median_gap_ns{0}, max_gap_ns{0};  // gaps: readings bracketing the markers
        int affinity_cpus{0}, sampler_affinity_cpus{0}, sampler_cpu{-1};  // sampler_cpu: CPU the sampler is pinned to, -1 none
        uint64_t own_cpu_ns{0};  // CPU time NEMB's own threads (sampler, provider health) used: the measurement's share of the process CPU time
        std::map<std::string, std::string> warnings;  // sampler-placement facts, code -> message (SAMPLER_SHARES_WORKLOAD_CPUS, WORKLOAD_CPUS_OUTSIDE_MASK)
        std::string sampler_thread_check;             // "not_pinned" | "ok" | "shared" | "unavailable": other threads' Cpus_allowed_list vs the sampler CPU
        uint64_t partial_readings{0};  // kept readings in which a provider's read failed
        // Gaps over the range of median/max_gap_ns, judged per provider on its own valid readings: a gap is the time between
        // two consecutive valid readings of one provider (so readings it missed, interpolated across linearly, are one gap)
        // longer than gap_threshold_factor x max(interval_ms_max, that provider's update interval); a gap every provider
        // shares (a sampler stall) is one event. gap_threshold_ns is the sampler-interval threshold (the floor of all of them),
        // gaps_over_threshold counts events, gap_counts[i] those of duration in (edge_{i-1}, edge_i] (edge_{-1} the threshold,
        // the last bucket unbounded), and gap_indices lists the reading indices k a marker's ri can take inside a gap, so a
        // marker with ri in gap_indices is interpolated across missing readings. Providers marked lost are not judged.
        uint64_t gap_threshold_ns{0}, gaps_over_threshold{0};
        std::vector<uint64_t> gap_edges_ns, gap_counts;
        std::vector<uint64_t> gap_indices;
        std::string registry_mechanism{"none"};  // abstract_socket | flock | none (utils::SessionRegistry)
        std::string registry_dir;      // flock mechanism: the directory in use, "" otherwise
        bool registry_shared{false};   // sessions of all users are visible to this one
        std::vector<std::string> excluded_domains;  // domains of lost providers: left out of every marker's joules
        std::vector<Peer> concurrent_sessions;  // other live measurement sessions on the host during this one
        std::string marker_reads{"interpolated"};  // markers are interpolated between bracketing readings
        std::vector<ProviderInfo> providers;
        std::string config_path;
    };
    /** @brief Correlate checkpoints (name/timestamp set) with time-ordered readings; fills energy, ri, clamp, provider_j. */
    /** @param excluded providers left out of every marker's cumulative_energy_joules (lost ones; their provider_j stays) */
    static void correlate(const std::vector<nemb::SynchronizedReading>& readings, std::vector<CorrelatedCheckpoint>& cps,
                          const std::set<std::string>& excluded = {});
    /** @brief Buffered readings plus one final synchronous reading, correlated with all markers. */
    std::vector<CorrelatedCheckpoint> get_checkpoint_measurements(SamplerStats* sampler = nullptr);
    /** @brief The aggregated probe sums (measurement.nemb.probe_mode aggregate) as a JSON object {mode, thread_cpu, process_cpu, peak_threads, calibration_cpu_ns, window, sums: [CG_CP_SUM v2 records]}; "null" in events mode. */
    std::string probe_json() const;
    bool probe_aggregating() const;
    /** @brief OS thread id of the sampler thread, -1 where there is none. */
    int sampler_tid() const;

    /**
     * @brief Get measurement statistics and diagnostics
     * @return Map of diagnostic information
     */
    std::map<std::string, std::string> get_diagnostics() const;

private:
    class Impl; // PIMPL pattern for ABI stability
    std::unique_ptr<Impl> impl_;
};

/**
 * @brief RAII-style energy measurement
 * 
 * Automatically measures energy consumption from construction to destruction.
 * Prints results when destroyed (unless disabled).
 */
class ScopedEnergyMeter {
public:
    /**
     * @brief Start measuring energy consumption
     * @param name Name for this measurement (used in output)
     * @param print_results Whether to print results on destruction
     */
    explicit ScopedEnergyMeter(const std::string& name = "ScopedMeasurement", 
                              bool print_results = true);
    
    /**
     * @brief Stop measuring and optionally print results
     */
    ~ScopedEnergyMeter();
    
    /**
     * @brief Get current energy consumption (without stopping measurement)
     * @return Energy consumed so far
     */
    EnergyDifference current() const;
    
    /**
     * @brief Stop measurement and get final results
     * @return Total energy consumed
     */
    EnergyDifference stop();
    
private:
    std::string name_;
    bool print_results_;
    mutable EnergyMeter meter_;
    EnergyResult baseline_;
    bool stopped_{false};
};

/**
 * @brief Utility functions for energy calculations
 */
namespace energy_utils {
    /**
     * @brief Calculate energy difference between two measurements
     * @param end_reading Later measurement
     * @param start_reading Earlier measurement  
     * @return Energy consumed between measurements
     */
    EnergyDifference calculate_difference(const EnergyResult& end_reading,
                                        const EnergyResult& start_reading);
    
    /**
     * @brief Convert energy units
     * @param energy_joules Energy in Joules
     * @param target_unit Target unit ("mJ", "kJ", "Wh", "kWh")
     * @return Energy in target units
     */
    double convert_energy(double energy_joules, const std::string& target_unit);
    
    /**
     * @brief Format energy for human reading
     * @param energy_joules Energy in Joules
     * @return Formatted string with appropriate units
     */
    std::string format_energy(double energy_joules);
    
    /**
     * @brief Format power for human reading
     * @param power_watts Power in Watts
     * @return Formatted string with appropriate units  
     */
    std::string format_power(double power_watts);
    
    /**
     * @brief Check if system supports energy measurement
     * @return true if energy measurement hardware is available
     */
    bool is_energy_measurement_supported();
    
    /**
     * @brief Get list of available energy providers
     * @return Vector of provider names
     */
    std::vector<std::string> get_available_providers();
    
    /**
     * @brief Validate measurement accuracy against known load
     * @param duration_seconds Duration of validation test
     * @return Estimated measurement accuracy (uncertainty %)
     */
    double validate_measurement_accuracy(double duration_seconds = 5.0);
}

// Template implementation
template<typename Func>
EnergyDifference EnergyMeter::measure(Func&& workload, const std::string& name) {
    auto start_reading = read();
    
    try {
        workload();
    } catch (...) {
        // Ensure we still take end reading even if workload throws
        auto end_reading = read();
        auto result = energy_utils::calculate_difference(end_reading, start_reading);
        result.is_valid = false; // Mark as invalid due to exception
        throw; // Re-throw the original exception
    }
    
    auto end_reading = read();
    auto result = energy_utils::calculate_difference(end_reading, start_reading);
    
    // Add metadata if name provided
    if (!name.empty()) {
        // This would be logged or stored depending on configuration
    }
    
    return result;
}

/**
 * @brief Convenience macro for scoped energy measurement
 * 
 * Usage: CODEGREEN_MEASURE_ENERGY("operation_name");
 * This creates a ScopedEnergyMeter that automatically measures energy
 * for the current scope.
 */
#define CODEGREEN_MEASURE_ENERGY(name) \
    codegreen::ScopedEnergyMeter _codegreen_energy_meter(name)

/**
 * @brief Convenience macro for function energy measurement
 * 
 * Usage: CODEGREEN_MEASURE_FUNCTION();
 * This measures energy for the entire function scope using the function name.
 */
#define CODEGREEN_MEASURE_FUNCTION() \
    codegreen::ScopedEnergyMeter _codegreen_energy_meter(__FUNCTION__)

} // namespace codegreen