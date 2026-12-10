#pragma once

#include <cstdint>
#include <string>
#include <map>
#include <vector>
#include <optional>
#include <set>
#include <chrono>

namespace codegreen::nemb {

/**
 * @brief Configuration loader for NEMB settings
 * 
 * Loads the nested keys NEMB reads from the CodeGreen config: the bundled config.json next to this library, deep-merged
 * with the active one ($CODEGREEN_CONFIG) exactly as the Python loader does (a null value overrides). There are no
 * compiled defaults: a key still missing after the merge throws, naming it.
 */
class ConfigLoader {
public:
    struct CoordinatorConfig {
        uint32_t measurement_interval_ms;
        double cross_validation_threshold;
        uint32_t measurement_buffer_size;
        bool auto_restart_failed_providers;
        std::chrono::milliseconds provider_restart_interval;  // config: milliseconds
        uint32_t max_consecutive_failures;
        bool real_time_filtering;  // EMA power reported next to (never instead of) raw power
        std::string sampler_cpu;   // "auto" | "off" | a CPU number (config: "auto", an integer or null)
    };

    struct NEMBConfig {
        std::string path;  // file the values came from
        CoordinatorConfig coordinator;
        std::set<std::string> disabled_providers;  // measurement.nemb.providers.<name>.enabled == false
        uint32_t max_checkpoints;  // measurement.report.max_checkpoints; markers beyond it are dropped and counted
        std::string probe_mode;    // measurement.nemb.probe_mode: aggregate | events
        uint32_t probe_slope_updates;  // instrumentation.probe.slope_updates
        std::string calibration_namespace;  // instrumentation.calibration.marker_namespace
        std::string rapl_superset_zone;     // measurement.nemb.providers.intel_rapl.superset_zone
        std::string rapl_disjoint_subzone;  // measurement.nemb.providers.intel_rapl.disjoint_subzone
        double gap_threshold_factor;        // measurement.report.validity.gap_threshold_factor
        std::vector<double> gap_edges_factor;  // measurement.report.validity.gap_histogram_edges_factor
        std::string session_registry_mechanism;  // measurement.nemb.session_registry_mechanism: auto | flock | none
        std::string session_registry_dir;  // measurement.nemb.session_registry_dir (flock mechanism only)
        std::string session_registry_fallback_dir;
        uint32_t session_registry_poll_ms;  // measurement.nemb.session_registry_poll_ms: rescan period for sessions that start and end inside this one
    };

    /**
     * @brief Load NEMB configuration: the bundled config merged with the active file
     * @param config_path Path of the active config file (empty: $CODEGREEN_CONFIG, else the bundled file alone)
     * @return Parsed configuration
     * @throws std::runtime_error when no bundled file is found, or naming the file when it cannot be read or parsed,
     *         or a key is missing or of the wrong type after the merge
     */
    static NEMBConfig load_config(const std::string& config_path = "");
    
    /**
     * @brief Config file the loader resolves: $CODEGREEN_CONFIG (must exist, else throws), then the
     * bundled config.json next to this library (<libdir>/../config.json, ../codegreen/config.json,
     * ../share/codegreen/config.json);
     * empty when none exists (load_config then throws).
     */
    static std::string find_config_file();

    /** @brief The bundled config.json next to this library (the search of find_config_file without $CODEGREEN_CONFIG); empty when none exists. */
    static std::string find_bundled_config_file();

private:
    static NEMBConfig parse_json_config(const std::string& json_content);
};

} // namespace codegreen::nemb