#include "nemb/config_loader.hpp"

#include <cstdint>
#include <type_traits>
#include <fstream>
#include <filesystem>
#include <stdexcept>
#include <algorithm>
#include <cstdlib>
#ifdef _WIN32
#include <windows.h>
#else
#include <dlfcn.h>
#endif

#include "../../third_party/nlohmann/json.hpp"

namespace codegreen::nemb {

namespace {
using json = nlohmann::json;

// The value at a dotted key path, or nullptr when any step is absent.
const json* at_path(const json& root, std::string path) {
    std::replace(path.begin(), path.end(), '.', '/');
    json::json_pointer ptr("/" + path);
    return root.contains(ptr) ? &root.at(ptr) : nullptr;
}

// A key missing after the bundled and active configs are merged is an error, as is one of the wrong type; either names it.
template <class T> void read(const json& root, const std::string& path, T& out) {
    const json* n = at_path(root, path);
    if (!n) throw std::invalid_argument("'" + path + "' is missing from the config (the bundled config.json defines it)");
    bool ok;
    if constexpr (std::is_same_v<T, bool>) ok = n->is_boolean();
    else if constexpr (std::is_same_v<T, std::string>) ok = n->is_string();
    else if constexpr (std::is_same_v<T, uint32_t>) ok = n->is_number_integer() && n->get<int64_t>() >= 0 && n->get<int64_t>() <= 4294967295LL;
    else ok = n->is_number();
    if (!ok) throw std::invalid_argument("'" + path + "' has the wrong type or range: " + n->dump());
    out = n->get<T>();
}

// Keys of earlier releases that nothing reads any more: a file still carrying one fails loud instead of being silently ignored.
const std::pair<const char*, const char*> REMOVED_KEYS[] = {
    {"developer", "removed in 0.6.0, nothing read it; delete it"},
    {"paths", "removed in 0.6.0, nothing read it; delete it"},
    {"performance", "removed in 0.6.0, nothing read it; delete it"},
    {"security", "removed in 0.6.0, nothing read it; delete it"},
    {"instrumentation.checkpoint_strategy", "removed in 0.6.0, nothing read it; delete it"},
    {"instrumentation.language_specific", "removed in 0.6.0, nothing read it (language settings live in instrumentation/configs/<language>.json); delete it"},
    {"instrumentation.track_invocations", "removed in 0.6.0, nothing read it; delete it"},
    {"instrumentation.track_threads", "removed in 0.6.0, nothing read it; delete it"},
    {"measurement.nemb.enabled", "removed in 0.6.0, nothing read it; delete it"},
    {"measurement.nemb.coordinator.cross_validation", "removed in 0.6.0, nothing read it (cross_validation_threshold stays); delete it"},
    {"measurement.nemb.timing", "removed in 0.6.0, nothing read it; delete it"},
    {"measurement.nemb.accuracy", "removed in 0.6.0, nothing read it; delete it"},
    {"measurement.report.run_id_bytes", "removed in 0.6.0, nothing read it; delete it"},
    {"measurement.report.schema_version", "replaced in 0.6.0 by report.schemas.<kind> (one version per document kind); delete it"},
    {"measurement.report.validity.min_window_samples", "renamed to min_window_updates in 0.6.0 (it now counts provider updates, default 5); rename it"},
};

// The merge the Python loader makes (codegreen_runtime._deep_merge): objects merge key by key, any other value, null included, replaces.
void merge(json& base, const json& over) {
    for (const auto& [k, v] : over.items()) {
        if (v.is_object() && base.contains(k) && base[k].is_object()) merge(base[k], v);
        else base[k] = v;
    }
}

json parse_file(const std::string& path) {
    std::ifstream file(path);
    if (!file.is_open()) throw std::runtime_error("NEMB config: cannot read " + path);
    try {
        return json::parse(file);
    } catch (const std::exception& e) {
        throw std::runtime_error("NEMB config: cannot parse " + path + ": " + e.what());
    }
}
}  // namespace

static const int library_anchor = 0;  // any address inside this library, for locating it on disk

static std::filesystem::path library_dir() {
#ifdef _WIN32
    HMODULE module = nullptr;
    char buf[MAX_PATH];
    if (GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                           reinterpret_cast<LPCSTR>(&library_anchor), &module) &&
        GetModuleFileNameA(module, buf, MAX_PATH) > 0)
        return std::filesystem::path(buf).parent_path();
#else
    Dl_info info;
    if (dladdr(&library_anchor, &info) && info.dli_fname)
        return std::filesystem::absolute(info.dli_fname).parent_path();
#endif
    return {};
}

std::string ConfigLoader::find_config_file() {
    if (const char* env = std::getenv("CODEGREEN_CONFIG"); env && *env) {
        if (!std::filesystem::is_regular_file(env)) throw std::runtime_error(std::string("CODEGREEN_CONFIG: no such file ") + env);
        return env;
    }
    return find_bundled_config_file();
}

std::string ConfigLoader::find_bundled_config_file() {
    auto dir = library_dir();
    if (dir.empty()) return "";
    for (const char* rel : {"../config.json", "../codegreen/config.json", "../share/codegreen/config.json"}) {
        auto p = dir / rel;
        if (std::filesystem::is_regular_file(p)) return std::filesystem::canonical(p).string();
    }
    return "";
}

ConfigLoader::NEMBConfig ConfigLoader::parse_json_config(const std::string& json_content) {
    NEMBConfig config{};
    const json root = json::parse(json_content);
    std::string stale;  // every removed or renamed key at once, with what to do about it
    for (const auto& [key, why] : REMOVED_KEYS)
        if (at_path(root, key)) stale += std::string("\n  '") + key + "': " + why;
    if (!stale.empty()) throw std::invalid_argument("the config carries keys that were removed or renamed; update it:" + stale);
    const std::string nemb = "measurement.nemb.", validity = "measurement.report.validity.";
    auto& c = config.coordinator;
    read(root, nemb + "coordinator.measurement_interval_ms", c.measurement_interval_ms);
    read(root, nemb + "coordinator.cross_validation_threshold", c.cross_validation_threshold);
    read(root, nemb + "coordinator.measurement_buffer_size", c.measurement_buffer_size);
    read(root, nemb + "coordinator.auto_restart_failed_providers", c.auto_restart_failed_providers);
    uint32_t restart_ms;
    read(root, nemb + "coordinator.provider_restart_interval", restart_ms);
    c.provider_restart_interval = std::chrono::milliseconds(restart_ms);
    read(root, nemb + "coordinator.max_consecutive_failures", c.max_consecutive_failures);
    read(root, nemb + "coordinator.real_time_filtering", c.real_time_filtering);
    const json* cpu = at_path(root, nemb + "coordinator.sampler_cpu");
    if (!cpu) throw std::invalid_argument("'" + nemb + "coordinator.sampler_cpu' is missing from the config (the bundled config.json defines it)");
    if (cpu->is_null()) c.sampler_cpu = "off";
    else if (cpu->is_string() && cpu->get<std::string>() == "auto") c.sampler_cpu = "auto";
    else if (cpu->is_number_integer() && cpu->get<int64_t>() >= 0) c.sampler_cpu = std::to_string(cpu->get<int64_t>());
    else throw std::invalid_argument("'" + nemb + "coordinator.sampler_cpu' must be \"auto\", a CPU number or null: " + cpu->dump());
    read(root, "measurement.report.max_checkpoints", config.max_checkpoints);
    read(root, nemb + "probe_mode", config.probe_mode);
    if (config.probe_mode != "aggregate" && config.probe_mode != "events")
        throw std::invalid_argument("'" + nemb + "probe_mode' must be aggregate or events: " + config.probe_mode);
    read(root, "instrumentation.probe.slope_updates", config.probe_slope_updates);
    read(root, "instrumentation.calibration.marker_namespace", config.calibration_namespace);
    if (const json* ps = at_path(root, nemb + "providers"); ps && ps->is_object())
        for (const auto& [name, p] : ps->items()) {
            if (!p.is_object()) throw std::invalid_argument("'" + nemb + "providers." + name + "' must be an object: " + p.dump());
            bool enabled = true;  // a provider the bundled config does not know is enabled unless it says otherwise
            if (p.contains("enabled")) read(p, "enabled", enabled);
            if (!enabled) config.disabled_providers.insert(name);
        }
    read(root, nemb + "providers.intel_rapl.superset_zone", config.rapl_superset_zone);
    read(root, nemb + "providers.intel_rapl.disjoint_subzone", config.rapl_disjoint_subzone);
    read(root, validity + "gap_threshold_factor", config.gap_threshold_factor);
    const json* edges = at_path(root, validity + "gap_histogram_edges_factor");
    if (!edges) throw std::invalid_argument("'" + validity + "gap_histogram_edges_factor' is missing from the config (the bundled config.json defines it)");
    if (!edges->is_array() || !std::all_of(edges->begin(), edges->end(), [](const json& v) { return v.is_number(); }))
        throw std::invalid_argument("'" + validity + "gap_histogram_edges_factor' must be an array of numbers");
    config.gap_edges_factor = edges->get<std::vector<double>>();
    double prev = config.gap_threshold_factor;
    if (prev <= 0) throw std::invalid_argument("'" + validity + "gap_threshold_factor' must be positive");
    for (double edge : config.gap_edges_factor) {
        if (edge <= prev) throw std::invalid_argument("'" + validity + "gap_histogram_edges_factor' must increase above gap_threshold_factor");
        prev = edge;
    }
    read(root, nemb + "session_registry_mechanism", config.session_registry_mechanism);
    if (config.session_registry_mechanism != "auto" && config.session_registry_mechanism != "flock" && config.session_registry_mechanism != "none")
        throw std::invalid_argument("'" + nemb + "session_registry_mechanism' must be auto, flock or none: " + config.session_registry_mechanism);
    read(root, nemb + "session_registry_poll_ms", config.session_registry_poll_ms);
    if (config.session_registry_poll_ms == 0) throw std::invalid_argument("'" + nemb + "session_registry_poll_ms' must be positive");
    read(root, nemb + "session_registry_dir", config.session_registry_dir);
    read(root, nemb + "session_registry_fallback_dir", config.session_registry_fallback_dir);
    return config;
}

ConfigLoader::NEMBConfig ConfigLoader::load_config(const std::string& config_path) {
    const std::string bundled = find_bundled_config_file();
    if (bundled.empty())
        throw std::runtime_error("NEMB config: no bundled config file found; install config.json at "
                                 "<library dir>/../config.json, ../codegreen/config.json or ../share/codegreen/config.json (library dir: " +
                                 library_dir().string() + ")");
    const std::string active = config_path.empty() ? find_config_file() : config_path;
    json merged = parse_file(bundled);
    if (!(std::filesystem::exists(active) && std::filesystem::equivalent(active, bundled))) merge(merged, parse_file(active));
    try {
        NEMBConfig config = parse_json_config(merged.dump());
        config.path = active;
        return config;
    } catch (const std::exception& e) {
        throw std::runtime_error("NEMB config: cannot parse " + active + ": " + e.what());
    }
}

}  // namespace codegreen::nemb
