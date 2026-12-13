#include "nemb/codegreen_energy.hpp"
#include "nemb/config_loader.hpp"
#include "nemb/core/measurement_coordinator.hpp"
#include "nemb/core/energy_provider.hpp"
#include "nemb/utils/precision_timer.hpp"
#include "nemb/utils/session_registry.hpp"
#include "nemb/utils/probe_aggregator.hpp"
#ifdef __APPLE__
#include "nemb/drivers/darwin_kpc_provider.hpp"
#endif
#ifdef HAVE_JNI
#include <jni.h>
#endif

#include <sstream>
#include <iomanip>
#include <thread>
#include <atomic>
#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <stdexcept>
#ifdef _WIN32
#include <process.h>
#include <io.h>
static int _nemb_getpid() { return _getpid(); }
#else
#include <unistd.h>
#include <fcntl.h>
#include <cerrno>
#include <cstdio>
#include <pthread.h>
#include <sched.h>
static int _nemb_getpid() { return getpid(); }
#endif
#include <iostream>
#include <mutex>
#include <map>
#include <set>

namespace codegreen {

static bool debug_logging(bool configured) {
    const char* env = std::getenv("CODEGREEN_DEBUG");
    return configured || (env && std::string(env) == "1");
}

namespace {
// Mutes std::cout/std::cerr (provider init chatter) for its lifetime when `mute` is set.
struct QuietStreams {
    std::streambuf* out;
    std::streambuf* err;
    std::ostringstream sink;
    bool mute;
    explicit QuietStreams(bool m) : out(std::cout.rdbuf()), err(std::cerr.rdbuf()), mute(m) {
        if (mute) { std::cout.rdbuf(sink.rdbuf()); std::cerr.rdbuf(sink.rdbuf()); }
    }
    ~QuietStreams() { if (mute) { std::cout.rdbuf(out); std::cerr.rdbuf(err); } }
};
}  // namespace

// Implementation details hidden using PIMPL pattern
class EnergyMeter::Impl {
public:
    explicit Impl(const NEMBConfig& config);
    ~Impl();
    
    bool is_available() const;
    std::vector<std::string> get_provider_info() const;
    EnergyResult read(bool boundary = false, bool shared = false);
    uint64_t start_session(const std::string& name);
    EnergyDifference end_session(uint64_t session_id);
    void mark_checkpoint(const std::string& name);
    void after_fork_child() { if (registry_) registry_->after_fork_child(); }
    std::string run_id() const { return registry_->run_id(); }
    std::vector<EnergyMeter::CorrelatedCheckpoint> get_checkpoint_measurements(EnergyMeter::SamplerStats* sampler);
    std::string probe_json() const;
    bool probe_aggregating() const { return probes_ != nullptr; }
    int sampler_tid() const { return coordinator_->sampler_tid(); }
    std::vector<nemb::SynchronizedReading> get_time_series_since(uint64_t since_ts_ns) const;
    bool set_buffer_size(size_t n);
    void set_measurement_interval_ms(int ms);
    const NEMBConfig& get_config() const;
    bool self_test();
    std::map<std::string, std::string> get_diagnostics() const;
    
private:
    struct Session {
        std::string name;
        EnergyResult baseline;
        uint64_t start_time_ns;
        bool active{true};
    };
    
    struct Marker {
        std::string name;
        uint64_t timestamp_ns;
#ifdef __APPLE__
        uint64_t kpc_cycles{0};
        uint64_t kpc_instructions{0};
        uint64_t kpc_cache_misses{0};
        uint64_t kpc_branch_misses{0};
#endif
    };
    
    NEMBConfig config_;
    std::unique_ptr<nemb::MeasurementCoordinator> coordinator_;
    nemb::utils::PrecisionTimer timer_;
    std::map<uint64_t, Session> active_sessions_;
    std::atomic<uint64_t> next_session_id_{1};
    mutable std::mutex sessions_mutex_;
    
    std::vector<Marker> markers_;
    mutable std::mutex markers_mutex_;
    std::string config_path_;
    uint64_t max_checkpoints_{0};
    std::atomic<uint64_t> checkpoint_calls_{0};
    std::string calibration_namespace_;
    std::unique_ptr<nemb::probe::EnergyKnots> knots_;       // aggregate probe mode only
    std::unique_ptr<nemb::probe::Aggregator> probes_;
    std::vector<EnergyMeter::CorrelatedCheckpoint> probe_window_;  // first and last probe marker, correlated by get_checkpoint_measurements
    
    std::unique_ptr<nemb::utils::SessionRegistry> registry_;
    double gap_threshold_factor_{0};
    std::vector<double> gap_edges_factor_;

    EnergyResult convert_synchronized_reading(const nemb::SynchronizedReading& sync_reading) const;
};

EnergyMeter::Impl::Impl(const NEMBConfig& config)
    : config_(config), timer_() {
    timer_.initialize(nemb::utils::PrecisionTimer::ClockSource::MONOTONIC);
    
    auto nemb_config = nemb::ConfigLoader::load_config();

    nemb::CoordinatorConfig coordinator_config;
    coordinator_config.measurement_interval = std::chrono::milliseconds(nemb_config.coordinator.measurement_interval_ms);
    coordinator_config.cross_validation_threshold = nemb_config.coordinator.cross_validation_threshold;
    coordinator_config.measurement_buffer_size = nemb_config.coordinator.measurement_buffer_size;
    if (const char* b = std::getenv("CODEGREEN_BUFFER_SIZE"); b && *b)  // a launcher's choice for this run wins over the config
        coordinator_config.measurement_buffer_size = static_cast<uint32_t>(std::stoul(b));
    coordinator_config.auto_restart_failed_providers = nemb_config.coordinator.auto_restart_failed_providers;
    coordinator_config.provider_restart_interval = nemb_config.coordinator.provider_restart_interval;
    coordinator_config.max_consecutive_failures = nemb_config.coordinator.max_consecutive_failures;
    coordinator_config.enable_real_time_filtering = nemb_config.coordinator.real_time_filtering;
    coordinator_config.sampler_cpu = nemb_config.coordinator.sampler_cpu;
    gap_threshold_factor_ = nemb_config.gap_threshold_factor;
    gap_edges_factor_ = nemb_config.gap_edges_factor;
    config_path_ = nemb_config.path;
    max_checkpoints_ = nemb_config.max_checkpoints;
    calibration_namespace_ = nemb_config.calibration_namespace;
    const bool aggregate = nemb_config.probe_mode == "aggregate";
    if (aggregate)  // the sampler starts after the knots exist (below), so the hook needs no lock
        coordinator_config.on_reading = [this](const nemb::SynchronizedReading& r) {
            std::vector<std::pair<std::string, double>> ok;
            for (const auto& e : r.provider_readings)
                if (e.valid && !e.provider_id.empty() && e.energy_joules >= 0) ok.emplace_back(e.provider_id, e.energy_joules);
            knots_->publish(r.common_timestamp_ns, ok);
        };
    markers_.reserve(10000);
    {
        // Provider init chatter is shown only with debug logging (config flag or CODEGREEN_DEBUG=1 from CLI --verbose).
        QuietStreams quiet(!debug_logging(config.enable_debug_logging));
        coordinator_ = std::make_unique<nemb::MeasurementCoordinator>(coordinator_config);
        registry_ = std::make_unique<nemb::utils::SessionRegistry>(nemb_config.session_registry_dir, nemb_config.session_registry_fallback_dir, "", nemb_config.session_registry_mechanism);
        if (registry_->mechanism() != "none")  // sessions that start and end inside this one's window are seen by a periodic rescan
            coordinator_->set_periodic([this] { registry_->peers(); }, std::chrono::milliseconds(nemb_config.session_registry_poll_ms));
        for (auto& [name, provider] : nemb::detect_available_providers(nullptr, nemb_config.disabled_providers))
            if (!coordinator_->add_provider(std::move(provider), name))
                throw std::runtime_error("NEMB: provider '" + name + "' could not be added");
        if (aggregate) {
            std::vector<std::string> names;
            for (auto& [name, spec] : coordinator_->get_provider_specifications()) names.push_back(name);
            knots_ = std::make_unique<nemb::probe::EnergyKnots>(names, nemb_config.probe_slope_updates);
            probes_ = std::make_unique<nemb::probe::Aggregator>([this] { return timer_.get_timestamp_ns(); }, *knots_, calibration_namespace_);
        }
        if (!coordinator_->start_measurements()) throw std::runtime_error("Failed to start NEMB measurement coordinator");
#ifdef __APPLE__
        // Initialize kpc for hybrid checkpoint counters (cycles, IPC, cache misses)
        nemb::drivers::DarwinKPCProvider::initialize();
#endif
    }

    auto start_time = std::chrono::steady_clock::now();
    while (coordinator_->get_active_providers().empty() && 
           std::chrono::steady_clock::now() - start_time < config.timeout) {
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
}

EnergyMeter::Impl::~Impl() {
    if (coordinator_) coordinator_->stop_measurements();  // its threads call into registry_ and knots_, which are destroyed before coordinator_
    std::lock_guard<std::mutex> lock(sessions_mutex_);
    active_sessions_.clear();
}

void EnergyMeter::Impl::mark_checkpoint(const std::string& name) {
    if (probes_) {  // aggregate: thread-local sums, no lock, no marker list, no cap
        probes_->mark(name);
        return;
    }
    const size_t colon = name.find(':');
    if (!calibration_namespace_.empty() && colon != std::string::npos && name.compare(colon + 1, calibration_namespace_.size(), calibration_namespace_) == 0)
        return;  // calibration frames of the runtimes: discarded, outside the cap
    uint64_t call = checkpoint_calls_.fetch_add(1, std::memory_order_relaxed);
    if (call >= max_checkpoints_) {
        if (call == max_checkpoints_)
            std::cerr << "NEMB checkpoint cap reached (" << max_checkpoints_ << "); further checkpoints dropped" << std::endl;
        return;
    }
    // Invocation tracking - thread_local for zero-lock performance
    thread_local std::unordered_map<std::string, uint32_t> invocation_counters;

    // Get thread ID for multi-thread uniqueness (computed once per thread)
    thread_local std::hash<std::thread::id> hasher;
    thread_local size_t thread_hash = hasher(std::this_thread::get_id());

    // Get and increment invocation counter
    uint32_t invocation = ++invocation_counters[name];

    // Get timestamp BEFORE lock to minimize critical section
    uint64_t ts = timer_.get_timestamp_ns();

    // Hybrid checkpoint: also read kpc perf counters on macOS (~200ns)
#ifdef __APPLE__
    uint64_t kpc_cyc = 0, kpc_ins = 0, kpc_cm = 0, kpc_bm = 0;
    if (nemb::drivers::DarwinKPCProvider::is_available()) {
        auto snap = nemb::drivers::DarwinKPCProvider::read_thread_counters();
        kpc_cyc = snap.cycles;
        kpc_ins = snap.instructions;
        kpc_cm = snap.l1d_cache_misses;
        kpc_bm = snap.branch_misses;
    }
#endif

    thread_local char enhanced_buffer[512];
    int len = snprintf(enhanced_buffer, sizeof(enhanced_buffer),
                       "%s#inv_%u_t%zu", name.c_str(), invocation, thread_hash);

    if (len < 0 || len >= static_cast<int>(sizeof(enhanced_buffer))) {
        std::lock_guard<std::mutex> lock(markers_mutex_);
        Marker m{name + "#inv_" + std::to_string(invocation) + "_t" + std::to_string(thread_hash), ts};
#ifdef __APPLE__
        m.kpc_cycles = kpc_cyc; m.kpc_instructions = kpc_ins;
        m.kpc_cache_misses = kpc_cm; m.kpc_branch_misses = kpc_bm;
#endif
        markers_.push_back(std::move(m));
    } else {
        std::lock_guard<std::mutex> lock(markers_mutex_);
        Marker m{std::string(enhanced_buffer, len), ts};
#ifdef __APPLE__
        m.kpc_cycles = kpc_cyc; m.kpc_instructions = kpc_ins;
        m.kpc_cache_misses = kpc_cm; m.kpc_branch_misses = kpc_bm;
#endif
        markers_.push_back(std::move(m));
    }
}

// x + w*(y-x) is exact at w == 0 and when x == y, so a flat or rising series stays non-decreasing.
static double lerp(double x, double y, double w) {
    double v = x + w * (y - x);
    return x <= y ? std::min(v, y) : v;
}

void EnergyMeter::correlate(const std::vector<nemb::SynchronizedReading>& R, std::vector<CorrelatedCheckpoint>& cps,
                            const std::set<std::string>& excluded) {
    if (R.empty()) throw std::invalid_argument("correlate: no readings");
    // Each provider interpolates over its own valid readings: a failed read of one provider never moves the others.
    struct Point { uint64_t t; double j; };
    std::map<std::string, std::vector<Point>> series;
    for (const auto& r : R)
        for (const auto& p : r.provider_readings)
            if (p.valid) series[p.provider_id].push_back({r.common_timestamp_ns, p.energy_joules});
    for (auto& cc : cps) {
        size_t ri = std::lower_bound(R.begin(), R.end(), cc.timestamp_ns,
            [](const nemb::SynchronizedReading& r, uint64_t ts) { return r.common_timestamp_ns < ts; }) - R.begin();
        cc.clamp = ri == R.size() ? "after_last" : R[ri].common_timestamp_ns == cc.timestamp_ns ? "none" : ri == 0 ? "before_first" : "none";
        cc.ri = ri;
        cc.provider_j.clear();
        cc.provider_clamped.clear();
        for (const auto& [id, pts] : series) {
            size_t i = std::lower_bound(pts.begin(), pts.end(), cc.timestamp_ns, [](const Point& p, uint64_t ts) { return p.t < ts; }) - pts.begin();
            size_t a = i, b = i;
            double w = 0.0;
            const bool counted = !excluded.count(id);  // an excluded provider is in no total, so its clamping affects none
            if (i == pts.size()) { a = b = i - 1; if (counted) cc.provider_clamped.push_back(id); }
            else if (pts[i].t == cc.timestamp_ns) {}
            else if (i == 0) { if (counted) cc.provider_clamped.push_back(id); }
            else {
                a = i - 1;
                w = static_cast<double>(cc.timestamp_ns - pts[a].t) / static_cast<double>(pts[b].t - pts[a].t);
            }
            cc.provider_j[id] = lerp(pts[a].j, pts[b].j, w);
        }
        cc.cumulative_energy_joules = 0.0;
        for (auto& [id, j] : cc.provider_j) if (!excluded.count(id)) cc.cumulative_energy_joules += j;
        size_t a = ri, b = ri;
        double w = 0.0;
        if (ri == R.size()) a = b = ri - 1;
        else if (R[ri].common_timestamp_ns != cc.timestamp_ns && ri > 0) {
            a = ri - 1;
            w = static_cast<double>(cc.timestamp_ns - R[a].common_timestamp_ns) /
                static_cast<double>(R[b].common_timestamp_ns - R[a].common_timestamp_ns);
        }
        cc.instantaneous_power_watts = lerp(R[a].total_system_power_watts, R[b].total_system_power_watts, w);
    }
}

std::vector<EnergyMeter::CorrelatedCheckpoint> EnergyMeter::Impl::get_checkpoint_measurements(EnergyMeter::SamplerStats* st) {
    auto readings = coordinator_->get_buffered_readings();
    bool wrapped = coordinator_->buffer_wrapped();
    nemb::SynchronizedReading last;
    bool sampled = coordinator_->sample_now(last);
    bool last_ok = sampled && (readings.empty() || last.common_timestamp_ns > readings.back().common_timestamp_ns);
    if (last_ok) readings.push_back(std::move(last));

    const auto counts = coordinator_->provider_counts();
    std::set<std::string> excluded;  // lost providers: left out of every marker's total, before and after the loss alike
    for (const auto& [name, c] : counts) if (c.lost) excluded.insert(name);

    std::vector<EnergyMeter::CorrelatedCheckpoint> cps;
    if (!readings.empty()) {
        std::lock_guard<std::mutex> lock(markers_mutex_);
        cps.reserve(markers_.size());
        for (const auto& m : markers_) {
            EnergyMeter::CorrelatedCheckpoint cc;
            cc.name = m.name;
            cc.timestamp_ns = m.timestamp_ns;
#ifdef __APPLE__
            cc.cycles = m.kpc_cycles;
            cc.instructions = m.kpc_instructions;
            cc.cache_misses = m.kpc_cache_misses;
            cc.branch_misses = m.kpc_branch_misses;
#endif
            cps.push_back(std::move(cc));
        }
        const auto w = probes_ ? probes_->window() : nemb::probe::Window{};
        if (w.any)  // the root window of the aggregated probes is correlated like markers; the last two entries
            for (uint64_t ts : {w.first_ns, w.last_ns}) { EnergyMeter::CorrelatedCheckpoint cc; cc.name = "window"; cc.timestamp_ns = ts; cps.push_back(std::move(cc)); }
        EnergyMeter::correlate(readings, cps, excluded);
    }
    const bool windowed = !readings.empty() && probes_ && probes_->window().any;
    if (st) {
        *st = EnergyMeter::SamplerStats{};
        st->interval_ms = coordinator_->measurement_interval().count();
        st->interval_ms_min = coordinator_->interval_ms_min();
        st->interval_ms_max = coordinator_->interval_ms_max();
        st->buffer_capacity = coordinator_->buffer_capacity();
        st->readings = readings.size();
        st->wrapped = wrapped;
        st->rejected_readings = coordinator_->rejected_readings() + (sampled && !last_ok ? 1 : 0);
        uint64_t calls = checkpoint_calls_.load();
        st->dropped_checkpoints = calls > max_checkpoints_ ? calls - max_checkpoints_ : 0;
        // Gaps over the readings bracketing the root window (first to last marker); the whole sampler life without
        // markers. Setup before the window or a pause after it does not starve the window's interpolation.
        size_t lo = 0, hi = readings.empty() ? 0 : readings.size() - 1;
        if (!cps.empty()) {
            auto [f, l] = std::minmax_element(cps.begin(), cps.end(),
                [](const auto& a, const auto& b) { return a.timestamp_ns < b.timestamp_ns; });
            lo = f->ri - (f->ri == readings.size() || (f->ri > 0 && readings[f->ri].common_timestamp_ns > f->timestamp_ns));
            hi = std::min(l->ri, hi);
        }
        std::vector<uint64_t> gaps;
        const double interval_ns = static_cast<double>(st->interval_ms_max) * 1e6;
        st->gap_threshold_ns = static_cast<uint64_t>(gap_threshold_factor_ * interval_ns);
        for (double f : gap_edges_factor_) st->gap_edges_ns.push_back(static_cast<uint64_t>(f * interval_ns));
        st->gap_counts.assign(st->gap_edges_ns.size() + 1, 0);
        for (size_t i = lo + 1; i <= hi; ++i) gaps.push_back(readings[i].common_timestamp_ns - readings[i - 1].common_timestamp_ns);
        // Gaps per provider over its own valid readings: what a marker interpolates across.
        std::set<std::pair<size_t, size_t>> events;
        std::set<uint64_t> indices;
        for (const auto& [name, spec] : coordinator_->get_provider_specifications()) {
            if (excluded.count(name)) continue;
            const double threshold = gap_threshold_factor_ * std::max(interval_ns, spec.update_interval.count() * 1e3);
            size_t prev = SIZE_MAX;
            for (size_t i = lo; i <= hi && i < readings.size(); ++i) {
                bool valid = false;
                for (const auto& p : readings[i].provider_readings) valid |= p.provider_id == name && p.valid;
                if (!valid) continue;
                if (prev != SIZE_MAX) {
                    uint64_t gap = readings[i].common_timestamp_ns - readings[prev].common_timestamp_ns;
                    if (gap > threshold && events.insert({prev, i}).second) {
                        ++st->gaps_over_threshold;
                        ++st->gap_counts[std::lower_bound(st->gap_edges_ns.begin(), st->gap_edges_ns.end(), gap) - st->gap_edges_ns.begin()];
                    }
                    if (gap > threshold) for (size_t k = prev + 1; k <= i; ++k) indices.insert(k);
                }
                prev = i;
            }
        }
        st->gap_indices.assign(indices.begin(), indices.end());
        for (const auto& r : readings) st->partial_readings += r.providers_failed > 0;
        if (!readings.empty()) { st->first_ns = readings.front().common_timestamp_ns; st->last_ns = readings.back().common_timestamp_ns; }
        if (!gaps.empty()) {
            st->max_gap_ns = *std::max_element(gaps.begin(), gaps.end());
            std::nth_element(gaps.begin(), gaps.begin() + gaps.size() / 2, gaps.end());
            st->median_gap_ns = gaps[gaps.size() / 2];
        }
        st->affinity_cpus = coordinator_->affinity_cpus();
        st->sampler_affinity_cpus = coordinator_->sampler_affinity_cpus();
        st->sampler_cpu = coordinator_->sampler_cpu();
        st->own_cpu_ns = coordinator_->own_cpu_ns();
        auto placement = coordinator_->sampler_cpu_report();
        st->warnings = placement.warnings;
        st->sampler_thread_check = placement.thread_check;
        st->registry_mechanism = registry_->mechanism();
        st->registry_dir = registry_->dir();
        st->registry_shared = registry_->shared();
        for (const auto& name : excluded)
            for (const auto& d : counts.at(name).domains) st->excluded_domains.push_back(d);
        for (const auto& p : registry_->peers()) st->concurrent_sessions.push_back({p.pid, p.name});
        st->providers.clear();
        for (const auto& [name, spec] : coordinator_->get_provider_specifications()) {
            const auto& c = counts.at(name);
            st->providers.push_back({name, spec.hardware_type, spec.energy_source,
                                     spec.boundary_source.empty() ? spec.energy_source : spec.boundary_source,
                                     spec.counter_group, spec.update_interval.count() / 1000.0, c.rejected, c.held,
                                     c.boundary_held, c.boundary_held_max_ns, {}, c.readings, c.last_ns, c.max_stall_ns, c.lost, c.lost_ns,
                                     c.domains.empty() ? spec.measurement_domains : c.domains});
            for (const auto& [dom, k] : c.counter_check) st->providers.back().counter_check[dom] = {k.counter_j, k.integral_j, k.span_ns, k.reads};
            st->failed_reads += c.rejected;
            st->provider_restarts += c.restarts;
        }
        uint64_t window_ns = st->last_ns - st->first_ns;
        if (cps.size() >= 2) {
            auto [f, l] = std::minmax_element(cps.begin(), cps.end(), [](const auto& a, const auto& b) { return a.timestamp_ns < b.timestamp_ns; });
            window_ns = l->timestamp_ns - f->timestamp_ns;
        }
        for (auto& p : st->providers)
            p.window_updates = window_ns / (std::max<double>(static_cast<double>(st->interval_ms_max), p.update_interval_ms) * 1e6);
        st->config_path = config_path_;
    }
    if (windowed) {
        probe_window_.assign(cps.end() - 2, cps.end());
        cps.resize(cps.size() - 2);
    }
    return cps;
}

static std::string json_str(const std::string& s) {
    std::string o = "\"";
    for (char c : s) {
        if (static_cast<unsigned char>(c) < 0x20) { char u[8]; std::snprintf(u, sizeof(u), "\\u%04x", c); o += u; continue; }
        if (c == '"' || c == '\\') o += '\\';
        o += c;
    }
    return o + "\"";
}

static std::string json_array(const std::vector<std::string>& v) {
    std::string o = "[";
    for (size_t i = 0; i < v.size(); ++i) o += (i ? ", " : "") + json_str(v[i]);
    return o + "]";
}

// One correlated marker as the result block's `measurements` entry (ABI 4).
static void write_checkpoint(std::ostringstream& ss, const EnergyMeter::CorrelatedCheckpoint& c, const std::string& id) {
    ss << "{\"checkpoint_id\": " << json_str(id) << ", \"timestamp\": " << c.timestamp_ns
       << ", \"joules\": " << c.cumulative_energy_joules << ", \"watts\": " << c.instantaneous_power_watts
       << ", \"ri\": " << c.ri << ", \"clamp\": \"" << c.clamp << "\", \"provider_j\": {";
    bool first = true;
    for (const auto& [pid, j] : c.provider_j) { ss << (first ? "" : ", ") << json_str(pid) << ": " << j; first = false; }
    ss << "}";
    if (!c.provider_clamped.empty()) ss << ", \"provider_clamped\": " << json_array(c.provider_clamped);
    ss << "}";
}

std::string EnergyMeter::Impl::probe_json() const {
    if (!probes_) return "null";
    const bool cpu = nemb::probe::Aggregator::thread_cpu_available(), pcpu = cpu && nemb::probe::Aggregator::process_cpu_available();
    const auto& names = probes_->providers();
    std::ostringstream ss;
    ss << std::setprecision(17) << "{\"mode\": \"aggregate\", \"thread_cpu\": " << (cpu ? "true" : "false") << ", \"process_cpu\": " << (pcpu ? "true" : "false")
       << ", \"peak_threads\": " << probes_->peak_threads() << ", \"calibration_cpu_ns\": " << (cpu ? std::to_string(probes_->calibration_cpu_ns()) : "null") << ", \"providers\": [";
    for (size_t k = 0; k < names.size(); ++k) ss << (k ? ", " : "") << json_str(names[k]);
    ss << "], \"window\": ";
    if (probe_window_.size() == 2) {  // the first and last probe marker as correlated markers: enter, exit of one frame
        ss << "[";
        write_checkpoint(ss, probe_window_[0], "enter:__probe_window__:w#inv_1_t0");
        ss << ", ";
        write_checkpoint(ss, probe_window_[1], "exit:__probe_window__:w#inv_1_t0");
        ss << "]";
    } else ss << "null";
    ss << ", \"sums\": [";
    bool first = true;
    auto sum = [](const std::vector<double>& v) { double t = 0; for (double x : v) t += x; return t; };
    auto num = [](double v) { std::ostringstream o; o << std::setprecision(17) << v; return o.str(); };
    for (const auto& r : probes_->collect()) {
        auto cpu_or_null = [&](int64_t v) { return v < 0 ? std::string("null") : std::to_string(v); };
        auto w_or_null = [&](double v) { return pcpu ? num(v) : std::string("null"); };
        ss << (first ? "" : ", ") << "{\"schema_version\": \"2\", \"pid\": " << r.pid << ", \"os_tid\": " << r.os_tid << ", \"thread_name\": " << json_str(r.thread_name)
           << ", \"name\": " << json_str(r.name) << ", \"file\": \"\", \"line\": null, \"calls\": " << r.calls << ", \"child_calls\": " << r.child_calls
           << ", \"incl_wall_ns\": " << r.incl_wall_ns << ", \"excl_wall_ns\": " << r.excl_wall_ns
           << ", \"incl_cpu_ns\": " << cpu_or_null(r.incl_cpu_ns) << ", \"excl_cpu_ns\": " << cpu_or_null(r.excl_cpu_ns)
           << ", \"excl_we_j\": " << w_or_null(sum(r.excl_we_j)) << ", \"excl_wt_ns\": " << w_or_null(r.excl_wt_ns)
           << ", \"incl_we_j\": " << w_or_null(sum(r.incl_we_j)) << ", \"incl_wt_ns\": " << w_or_null(r.incl_wt_ns)
           << ", \"incl_uj_raw\": " << std::llround(sum(r.incl_uj)) << ", \"excl_uj_raw\": " << std::llround(sum(r.excl_uj))
           << ", \"cpu_unresolved_calls\": " << r.cpu_unresolved_calls << ", \"root_thread\": " << (r.root_thread ? "true" : "false") << ", \"provider_uj\": {";
        for (size_t k = 0; k < names.size(); ++k)
            ss << (k ? ", " : "") << json_str(names[k]) << ": {\"incl\": " << std::llround(r.incl_uj[k]) << ", \"excl\": " << std::llround(r.excl_uj[k])
               << ", \"incl_we_j\": " << w_or_null(r.incl_we_j[k]) << ", \"excl_we_j\": " << w_or_null(r.excl_we_j[k]) << "}";
        ss << "}}";
        first = false;
    }
    ss << "]}";
    return ss.str();
}

EnergyResult EnergyMeter::Impl::read(bool boundary, bool shared) {
    if (!coordinator_ || coordinator_->get_active_providers().empty()) {
        EnergyResult res; res.is_valid = false; res.error_message = "Unavailable"; return res;
    }
    auto sync_reading = coordinator_->get_synchronized_reading(boundary, shared);
    return convert_synchronized_reading(sync_reading);
}

EnergyResult EnergyMeter::Impl::convert_synchronized_reading(const nemb::SynchronizedReading& sync_reading) const {
    EnergyResult result;
    if (sync_reading.provider_readings.empty()) { result.is_valid = false; return result; }
    result.energy_joules = sync_reading.total_system_energy_joules;
    result.power_watts = sync_reading.total_system_power_watts;
    result.timestamp_ns = sync_reading.common_timestamp_ns;
    result.is_valid = sync_reading.providers_active > 0;  // a failed provider is a lost domain, not a failed reading
    std::map<std::string, nemb::MeasurementCoordinator::ProviderCounts> counts;
    for (auto& pr : sync_reading.provider_readings) {
        if (!pr.valid) {
            if (counts.empty()) counts = coordinator_->provider_counts();
            result.lost_providers[pr.provider_id] = counts[pr.provider_id].domains;
            continue;
        }
        result.provider_energy_joules[pr.provider_id] = pr.energy_joules;
        // Per-domain breakdown, signed: a failed domain is kept and counted, not dropped
        for (auto& [domain, joules] : pr.domain_energy_joules) {
            result.components[domain] = joules;
            result.domain_provider[domain] = pr.provider_id;
            if (joules < 0) result.negative_components++;
        }
    }
    return result;
}

uint64_t EnergyMeter::Impl::start_session(const std::string& name) {
    std::lock_guard<std::mutex> lock(sessions_mutex_);
    uint64_t id = next_session_id_++;
    // A boundary read while another session is open is shared: it must not disturb that session's counter.
    active_sessions_[id] = {name, read(true, !active_sessions_.empty()), timer_.get_timestamp_ns(), true};
    return id;
}

EnergyDifference EnergyMeter::Impl::end_session(uint64_t id) {
    std::lock_guard<std::mutex> lock(sessions_mutex_);
    auto it = active_sessions_.find(id);
    if (it == active_sessions_.end()) return {0,0,0,0,false};
    auto diff = energy_utils::calculate_difference(read(true, active_sessions_.size() > 1), it->second.baseline);
    active_sessions_.erase(it);
    return diff;
}

std::vector<nemb::SynchronizedReading> EnergyMeter::Impl::get_time_series_since(uint64_t since_ts_ns) const {
    if (!coordinator_) return {};
    auto all = coordinator_->get_buffered_readings();
    if (since_ts_ns == 0) return all;
    std::vector<nemb::SynchronizedReading> filtered;
    filtered.reserve(all.size());
    for (auto& r : all) {
        if (r.common_timestamp_ns >= since_ts_ns) filtered.push_back(r);
    }
    return filtered;
}

bool EnergyMeter::Impl::set_buffer_size(size_t n) {
    return coordinator_ && coordinator_->set_buffer_size(n);
}

void EnergyMeter::Impl::set_measurement_interval_ms(int ms) {
    if (coordinator_) coordinator_->set_measurement_interval_ms(ms);
}

const NEMBConfig& EnergyMeter::Impl::get_config() const { return config_; }
bool EnergyMeter::Impl::is_available() const { return coordinator_ && !coordinator_->get_active_providers().empty(); }
std::vector<std::string> EnergyMeter::Impl::get_provider_info() const { return coordinator_ ? coordinator_->get_active_providers() : std::vector<std::string>{}; }
bool EnergyMeter::Impl::self_test() { return is_available() && read().is_valid; }
std::map<std::string, std::string> EnergyMeter::Impl::get_diagnostics() const {
    std::map<std::string, std::string> d; d["available"] = is_available()?"true":"false"; return d;
}

// Public API
EnergyMeter::EnergyMeter() : EnergyMeter(NEMBConfig::accuracy_optimized()) {}
EnergyMeter::EnergyMeter(const NEMBConfig& c) : impl_(std::make_unique<Impl>(c)) {}
EnergyMeter::~EnergyMeter() = default;
EnergyMeter::EnergyMeter(EnergyMeter&&) noexcept = default;
EnergyMeter& EnergyMeter::operator=(EnergyMeter&&) noexcept = default;
void EnergyMeter::mark_checkpoint(const std::string& n) { impl_->mark_checkpoint(n); }
void EnergyMeter::after_fork_child() { impl_->after_fork_child(); }
std::string EnergyMeter::run_id() const { return impl_->run_id(); }
std::vector<EnergyMeter::CorrelatedCheckpoint> EnergyMeter::get_checkpoint_measurements(SamplerStats* s) { return impl_->get_checkpoint_measurements(s); }
std::string EnergyMeter::probe_json() const { return impl_->probe_json(); }
bool EnergyMeter::probe_aggregating() const { return impl_->probe_aggregating(); }
int EnergyMeter::sampler_tid() const { return impl_->sampler_tid(); }
bool EnergyMeter::is_available() const { return impl_->is_available(); }
std::vector<std::string> EnergyMeter::get_provider_info() const { return impl_->get_provider_info(); }
EnergyResult EnergyMeter::read() { return impl_->read(); }
uint64_t EnergyMeter::start_session(const std::string& n) { return impl_->start_session(n); }
EnergyDifference EnergyMeter::end_session(uint64_t i) { return impl_->end_session(i); }
std::vector<nemb::SynchronizedReading> EnergyMeter::get_time_series_since(uint64_t since_ts_ns) const { return impl_->get_time_series_since(since_ts_ns); }
bool EnergyMeter::set_buffer_size(size_t n) { return impl_->set_buffer_size(n); }
void EnergyMeter::set_measurement_interval_ms(int ms) { impl_->set_measurement_interval_ms(ms); }
const NEMBConfig& EnergyMeter::get_config() const { return impl_->get_config(); }
bool EnergyMeter::self_test() { return impl_->self_test(); }
std::map<std::string, std::string> EnergyMeter::get_diagnostics() const { return impl_->get_diagnostics(); }

// Config
NEMBConfig NEMBConfig::accuracy_optimized() {
    NEMBConfig c; c.prefer_accuracy_over_speed = true; c.timeout = std::chrono::milliseconds(5000); return c;
}
NEMBConfig NEMBConfig::performance_optimized() {
    NEMBConfig c; c.prefer_accuracy_over_speed = false; c.timeout = std::chrono::milliseconds(1000); return c;
}
NEMBConfig NEMBConfig::from_config_file(const std::string& p) { return accuracy_optimized(); }

// Result/Utility
std::string EnergyResult::summary() const { return "Energy: " + std::to_string(energy_joules) + " J"; }
std::string EnergyDifference::summary() const { return "Diff: " + std::to_string(energy_joules) + " J"; }

ScopedEnergyMeter::ScopedEnergyMeter(const std::string& n, bool p) : name_(n), print_results_(p) { baseline_ = meter_.read(); }
ScopedEnergyMeter::~ScopedEnergyMeter() { if(!stopped_) stop(); }
EnergyDifference ScopedEnergyMeter::current() const { return energy_utils::calculate_difference(meter_.read(), baseline_); }
EnergyDifference ScopedEnergyMeter::stop() { stopped_=true; return energy_utils::calculate_difference(meter_.read(), baseline_); }

namespace energy_utils {
EnergyDifference calculate_difference(const EnergyResult& e, const EnergyResult& s) {
    EnergyDifference d; d.is_valid = e.is_valid && s.is_valid;
    if(!d.is_valid) return d;
    d.duration_seconds = (e.timestamp_ns - s.timestamp_ns) / 1e9;
    // A provider counts only when it read at both ends: its energy and domains are in the delta, else it is lost, never a zero
    std::set<std::string> lost, lost_dom;
    for (const auto* r : {&e, &s})
        for (const auto& [p, doms] : r->lost_providers) { lost.insert(p); lost_dom.insert(doms.begin(), doms.end()); }
    for (const auto& [p, end_j] : e.provider_energy_joules) {
        auto it = s.provider_energy_joules.find(p);
        if (it == s.provider_energy_joules.end()) { lost.insert(p); continue; }
        if (!lost.count(p)) { d.energy_joules += end_j - it->second; d.provider_energy[p] = end_j - it->second; }
    }
    for (const auto& [p, start_j] : s.provider_energy_joules)
        if (!e.provider_energy_joules.count(p)) lost.insert(p);
    if (d.duration_seconds > 0) d.average_power_watts = d.energy_joules / d.duration_seconds;
    // Per-domain delta, signed and never dropped; a negative delta or a failed (negative) end/start value is counted
    for (auto& [domain, end_j] : e.components) {
        auto owner = e.domain_provider.find(domain);
        if (lost_dom.count(domain) || (owner != e.domain_provider.end() && lost.count(owner->second))) { lost_dom.insert(domain); continue; }
        auto it = s.components.find(domain);
        if (it == s.components.end()) { lost_dom.insert(domain); continue; }  // absent at the start: lost, never a zero start
        const double start_j = it->second;
        double delta = end_j - start_j;
        d.component_energy[domain] = delta;
        if (d.duration_seconds > 0) d.component_power[domain] = delta / d.duration_seconds;
        if (delta < 0 || end_j < 0 || start_j < 0) d.negative_components++;
    }
    for (const auto* r : {&e, &s}) {
        for (const auto& [domain, p] : r->domain_provider) { auto& v = d.provider_domains[p]; if (std::find(v.begin(), v.end(), domain) == v.end()) v.push_back(domain); }
        for (const auto& [p, doms] : r->lost_providers) { auto& v = d.provider_domains[p]; for (const auto& x : doms) if (std::find(v.begin(), v.end(), x) == v.end()) v.push_back(x); }
    }
    d.lost_providers.assign(lost.begin(), lost.end());
    d.lost_domains.assign(lost_dom.begin(), lost_dom.end());
    return d;
}
double convert_energy(double j, const std::string& u) {
    if (u == "mJ") return j * 1e3;
    if (u == "uJ") return j * 1e6;
    if (u == "kWh") return j / 3.6e6;
    return j;
}
std::string format_energy(double j) { return std::to_string(j) + " J"; }
std::string format_power(double w) { return std::to_string(w) + " W"; }
bool is_energy_measurement_supported() { return true; }
std::vector<std::string> get_available_providers() { return {}; }
double validate_measurement_accuracy(double d) { return 0.99; }
}
} // namespace codegreen

extern "C" {
    static std::unique_ptr<codegreen::EnergyMeter> c_api_meter;
    static std::mutex c_api_mutex;
    static int c_api_init_pid = 0;
    // Aggregate probe mode: marks bypass c_api_mutex through this pointer; c_api_inflight lets the exit report wait them out.
    static std::atomic<codegreen::EnergyMeter*> c_api_lockfree{nullptr};
    static std::atomic<int> c_api_inflight{0};
    static bool c_api_reported = false;  // nemb_report_at_exit ran: no meter is created after it (guarded by c_api_mutex)

    // Private copy of fd 1 taken at init: the result block survives a workload closing stdout.
    static int c_api_result_fd = -1;
    static void nemb_save_result_fd() {
        if (c_api_result_fd >= 0) return;
#ifdef _WIN32
        c_api_result_fd = _dup(1);
#else
        c_api_result_fd = fcntl(1, F_DUPFD_CLOEXEC, 3);
#endif
    }
    static bool nemb_write_result(const std::string& s) {
        if (c_api_result_fd < 0) return false;
        for (size_t off = 0; off < s.size();) {
#ifdef _WIN32
            int n = _write(c_api_result_fd, s.data() + off, static_cast<unsigned>(s.size() - off));
#else
            ssize_t n = write(c_api_result_fd, s.data() + off, s.size() - off);
            if (n < 0 && errno == EINTR) continue;
#endif
            if (n <= 0) return false;
            off += static_cast<size_t>(n);
        }
        return true;
    }
    static bool c_api_is_forked_child = false;

    // Fork safety: abandon NEMB resources in child without destructing.
    // After fork(), the coordinator's background threads are dead, mutexes may
    // be inconsistent, and RAPL file descriptors are shared with the parent.
    // Calling destructors would close those shared FDs, breaking the parent.
    // release() surrenders ownership without invoking destructors -- the small
    // leak in the short-lived child is reclaimed by the OS on exit.
    static void nemb_after_fork_child() {
        c_api_is_forked_child = true;
        if (c_api_meter) {
            c_api_meter->after_fork_child();  // close the registry fd only: a child outliving its parent must not keep the parent's session alive
            c_api_meter.release();
        }
    }

#ifndef _WIN32
    __attribute__((constructor))
    static void nemb_register_fork_handler() {
        pthread_atfork(nullptr, nullptr, nemb_after_fork_child);
    }
#endif

    int nemb_initialize() {
        if (c_api_is_forked_child) return 0;
        std::lock_guard<std::mutex> l(c_api_mutex);
        if(!c_api_meter) {
            if (c_api_reported) return 0;
            nemb_save_result_fd();  // before providers open files that could take a closed fd 1
            try {
                c_api_meter = std::make_unique<codegreen::EnergyMeter>();
                c_api_init_pid = _nemb_getpid();
            } catch (const std::exception& e) {
                std::cerr << "NEMB init failed: " << e.what() << std::endl;
                c_api_meter.reset();
                return 0;
            }
            if (c_api_meter->probe_aggregating()) c_api_lockfree.store(c_api_meter.get());
        }
        return c_api_meter->is_available() ? 1 : 0;
    }

    // OS thread id of the sampler thread, -1 without a meter: a caller that narrows the process's threads leaves it out.
    int nemb_sampler_tid() {
        if (c_api_is_forked_child) return -1;
        std::lock_guard<std::mutex> l(c_api_mutex);
        return c_api_meter ? c_api_meter->sampler_tid() : -1;
    }

    // Detects, initializes and self-tests providers exactly as nemb_initialize does (config,
    // CODEGREEN_PROVIDERS), then releases them: no sampler thread, no meter, no markers.
    // Returns the number of usable providers; 0 (reason on stderr) when none or on error.
    int nemb_probe() {
        if (c_api_is_forked_child) return 0;
        try {
            auto cfg = codegreen::nemb::ConfigLoader::load_config();  // a bad config fails here as it would at init
            codegreen::QuietStreams quiet(!codegreen::debug_logging(false));
            return static_cast<int>(codegreen::nemb::detect_available_providers(nullptr, cfg.disabled_providers).size());
        } catch (const std::exception& e) {
            std::cerr << "NEMB probe failed: " << e.what() << std::endl;
            return 0;
        }
    }

    uint64_t nemb_start_session(const char* n) {
        if (c_api_is_forked_child) return 0;
        std::lock_guard<std::mutex> l(c_api_mutex);
        return c_api_meter ? c_api_meter->start_session(n?n:"") : 0;
    }
    // Store last session diff for domain breakdown retrieval
    static codegreen::EnergyDifference last_session_diff;

    int nemb_abi_version() { return 5; }

    // This process's run id (CODEGREEN_RUN_ID when set, else generated in memory); "" before nemb_initialize.
    const char* nemb_run_id() {
        static thread_local std::string id;
        std::lock_guard<std::mutex> l(c_api_mutex);
        id = c_api_meter ? c_api_meter->run_id() : "";
        return id.c_str();
    }

#if !defined(CODEGREEN_VERSION) || !defined(NEMB_BUILD_ID)
#error "CODEGREEN_VERSION and NEMB_BUILD_ID must be defined by the build (CMake: the pyproject.toml version, the source digest)"
#endif
    // "<package version>+<build id>": the loader refuses a library whose package version differs from the runtime's, and in a
    // source tree one whose build id differs from the digest of the sources next to it.
    const char* nemb_version() { return CODEGREEN_VERSION "+" NEMB_BUILD_ID; }

    using codegreen::json_str;
    using codegreen::json_array;
    using codegreen::write_checkpoint;

    // The selection nemb_probe makes, per provider asked for (CODEGREEN_PROVIDERS, else every registered one):
    // {"providers": [{"name", "status", "counter_group", "detail"}], "error"}, status and detail as in
    // nemb::ProviderOutcome, error the reason the selection failed (else null). -required size when m is too small.
    int nemb_provider_status_json(char* b, int m) {
        if (c_api_is_forked_child) return 0;
        std::vector<codegreen::nemb::ProviderOutcome> out;
        std::string err;
        try {
            auto cfg = codegreen::nemb::ConfigLoader::load_config();
            codegreen::QuietStreams quiet(!codegreen::debug_logging(false));
            codegreen::nemb::detect_available_providers(&out, cfg.disabled_providers);
        } catch (const std::exception& e) {
            err = e.what();
        }
        std::ostringstream ss;
        ss << "{\"providers\": [";
        for (size_t i = 0; i < out.size(); ++i)
            ss << (i ? ", " : "") << "{\"name\": " << json_str(out[i].name) << ", \"status\": " << json_str(out[i].status)
               << ", \"counter_group\": " << json_str(out[i].counter_group) << ", \"detail\": " << json_str(out[i].detail) << "}";
        ss << "], \"error\": " << (err.empty() ? "null" : json_str(err)) << "}";
        const std::string s = ss.str();
        if (s.size() >= static_cast<size_t>(m)) return -static_cast<int>(s.size() + 1);
        std::copy(s.begin(), s.end(), b);
        b[s.size()] = '\0';
        return static_cast<int>(s.size());
    }

    static std::string json_map(const std::map<std::string, std::string>& m) {
        std::string o;
        for (const auto& [k, v] : m) o += (o.empty() ? "" : ", ") + json_str(k) + ": " + json_str(v);
        return o;
    }
    static std::string json_numbers(const std::vector<uint64_t>& v) {
        std::string o = "[";
        for (size_t i = 0; i < v.size(); ++i) o += (i ? ", " : "") + std::to_string(v[i]);
        return o + "]";
    }

    // Which processes the GPUs are in use by, for default-sensor decisions: every registered process source, read now
    // (no sampler or meter needed): {"devices": {<device>: [pid, ...]}, "errors": {<source>: <message>}}. A device with no
    // process is listed with []; a source that could not be read is in errors, never skipped. -required size when m is too small.
    int nemb_gpu_processes_json(char* b, int m) {
        std::map<std::string, std::string> errors;
        auto devices = codegreen::nemb::EnergyProvider::running_processes(errors);
        std::ostringstream ss;
        ss << "{\"devices\": {";
        bool first = true;
        for (const auto& [dev, pids] : devices) {
            ss << (first ? "" : ", ") << json_str(dev) << ": [";
            first = false;
            bool pf = true;
            for (auto pid : pids) { ss << (pf ? "" : ", ") << pid; pf = false; }
            ss << "]";
        }
        ss << "}, \"errors\": {";
        first = true;
        for (const auto& [src, msg] : errors) { ss << (first ? "" : ", ") << json_str(src) << ": " << json_str(msg); first = false; }
        ss << "}}";
        const std::string s = ss.str();
        if (!b || s.size() >= static_cast<size_t>(m)) return -static_cast<int>(s.size() + 1);
        std::copy(s.begin(), s.end(), b);
        b[s.size()] = '\0';
        return static_cast<int>(s.size());
    }

    // ABI 5 checkpoint payload shared by nemb_report_at_exit and nemb_get_checkpoints_json.
    static std::string checkpoints_json(const std::vector<codegreen::EnergyMeter::CorrelatedCheckpoint>& cps,
                                        const codegreen::EnergyMeter::SamplerStats& st, const std::string& probe) {
        std::ostringstream ss;
        ss << std::setprecision(17) << "{\"measurements\": [";
        for (size_t i = 0; i < cps.size(); ++i) {
            ss << (i ? ", " : "");
            write_checkpoint(ss, cps[i], cps[i].name);
        }
        ss << "], \"sampler\": {\"interval_ms\": " << st.interval_ms << ", \"interval_ms_min\": " << st.interval_ms_min
           << ", \"interval_ms_max\": " << st.interval_ms_max << ", \"buffer_capacity\": " << st.buffer_capacity
           << ", \"readings\": " << st.readings << ", \"wrapped\": " << (st.wrapped ? "true" : "false")
           << ", \"rejected_readings\": " << st.rejected_readings << ", \"failed_reads\": " << st.failed_reads
           << ", \"provider_restarts\": " << st.provider_restarts << ", \"dropped_checkpoints\": " << st.dropped_checkpoints
           << ", \"first_ns\": " << st.first_ns
           << ", \"last_ns\": " << st.last_ns << ", \"median_gap_ns\": " << st.median_gap_ns
           << ", \"max_gap_ns\": " << st.max_gap_ns << ", \"affinity_cpus\": " << st.affinity_cpus
           << ", \"sampler_affinity_cpus\": " << st.sampler_affinity_cpus << ", \"sampler_cpu\": " << (st.sampler_cpu < 0 ? std::string("null") : std::to_string(st.sampler_cpu))
           << ", \"sampler_thread_check\": " << json_str(st.sampler_thread_check) << ", \"warnings\": {" << json_map(st.warnings) << "}"
           << ", \"codegreen_cpu_ns\": " << st.own_cpu_ns << ", \"marker_reads\": " << json_str(st.marker_reads) << ", \"partial_readings\": " << st.partial_readings
           << ", \"gap_threshold_ns\": " << st.gap_threshold_ns << ", \"gaps_over_threshold\": " << st.gaps_over_threshold
           << ", \"gap_hist\": {\"edges_ns\": " << json_numbers(st.gap_edges_ns) << ", \"counts\": " << json_numbers(st.gap_counts)
           << "}, \"gap_indices\": " << json_numbers(st.gap_indices)
           << ", \"registry\": {\"mechanism\": " << json_str(st.registry_mechanism) << ", \"shared\": " << (st.registry_shared ? "true" : "false")
           << ", \"dir\": " << (st.registry_dir.empty() ? "null" : json_str(st.registry_dir)) << "}, \"concurrent_sessions\": [";
        for (size_t i = 0; i < st.concurrent_sessions.size(); ++i)
            ss << (i ? ", " : "") << "{\"pid\": " << st.concurrent_sessions[i].pid << ", \"name\": " << json_str(st.concurrent_sessions[i].name) << "}";
        ss << "], \"providers\": [";
        for (size_t i = 0; i < st.providers.size(); ++i) {
            const auto& p = st.providers[i];
            ss << (i ? ", " : "") << "{\"name\": " << json_str(p.name) << ", \"hardware_type\": " << json_str(p.hardware_type)
               << ", \"energy_source\": " << json_str(p.energy_source) << ", \"boundary_source\": " << json_str(p.boundary_source)
               << ", \"update_interval_ms\": " << p.update_interval_ms
               << ", \"counter_group\": " << json_str(p.counter_group) << ", \"rejected\": " << p.rejected
               << ", \"held\": " << p.held << ", \"boundary_held\": " << p.boundary_held
               << ", \"boundary_held_max_ns\": " << p.boundary_held_max_ns << ", \"readings\": " << p.readings
               << ", \"last_ns\": " << p.last_ns << ", \"max_stall_ns\": " << p.max_stall_ns << ", \"lost\": " << (p.lost ? "true" : "false")
               << ", \"lost_ns\": " << p.lost_ns << ", \"window_updates\": " << p.window_updates << ", \"domains\": " << json_array(p.domains) << ", \"counter_check\": {";
            bool first = true;
            for (const auto& [dom, k] : p.counter_check) {
                ss << (first ? "" : ", ") << json_str(dom) << ": {\"counter_j\": " << k.counter_j << ", \"integral_j\": "
                   << k.integral_j << ", \"span_ns\": " << k.span_ns << ", \"reads\": " << k.reads << "}";
                first = false;
            }
            ss << "}}";
        }
        ss << "], \"config_path\": " << json_str(st.config_path) << "}, \"excluded_domains\": " << json_array(st.excluded_domains) << ", \"probe\": " << probe << "}";
        return ss.str();
    }

    // Drain buffered samples since `since_ts_ns` into a JSON array of self-
    // describing samples:
    //   {
    //     "t_ns":     CLOCK_MONOTONIC nanoseconds at sample time,
    //     "energy_j": cumulative system-wide joules from session start (sum across providers),
    //     "power_w":  system-wide instantaneous watts at this sample (sum across domains, raw),
    //     "power_w_filtered": EMA of power_w, present only when nemb coordinator real_time_filtering is on,
    //     "domain_j": {<domain>: cumulative joules from session start; signed, a failed domain reads negative},
    //     "domain_w": {<domain>: average watts since previous sample},
    //     "lost_providers": [providers whose read failed at this sample; their domains and energy are absent], only when any
    //   }
    // Domains whose provider does not expose per-domain power (e.g. Darwin
    // IOReport, Windows EMI, AMD RAPL) are simply absent from `domain_w` rather
    // than reported as zero, so callers can distinguish "0 W" from "unmeasured".
    int nemb_get_time_series_json(char* buf, int size, uint64_t since_ts_ns) {
        if (c_api_is_forked_child) return 0;
        std::lock_guard<std::mutex> l(c_api_mutex);
        if(!c_api_meter || !buf || size <= 0) return 0;
        auto readings = c_api_meter->get_time_series_since(since_ts_ns);
        std::ostringstream ss;
        ss << std::setprecision(15) << "[";
        bool first = true;
        for (auto& r : readings) {
            if (!first) ss << ",";
            ss << "{\"t_ns\":"     << r.common_timestamp_ns
               << ",\"energy_j\":" << r.total_system_energy_joules
               << ",\"power_w\":"  << r.total_system_power_watts;
            if (r.power_filtered) ss << ",\"power_w_filtered\":" << r.filtered_system_power_watts;
            ss << ",\"domain_j\":{";
            bool dfirst = true;
            for (auto& pr : r.provider_readings) {
                if (!pr.valid) continue;
                for (auto& [domain, joules] : pr.domain_energy_joules) {
                    if (!dfirst) ss << ",";
                    ss << "\"" << domain << "\":" << joules;
                    dfirst = false;
                }
            }
            ss << "},\"domain_w\":{";
            bool wfirst = true;
            for (auto& pr : r.provider_readings) {
                if (!pr.valid) continue;
                for (auto& [domain, watts] : pr.domain_power_watts) {
                    if (!wfirst) ss << ",";
                    ss << "\"" << domain << "\":" << watts;
                    wfirst = false;
                }
            }
            ss << "}";
            std::vector<std::string> lost;
            for (auto& pr : r.provider_readings) if (!pr.valid) lost.push_back(pr.provider_id);
            if (!lost.empty()) ss << ",\"lost_providers\":" << json_array(lost);
            ss << "}";
            first = false;
        }
        ss << "]";
        std::string s = ss.str();
        if((int)s.length() >= size) return -(int)s.length();
        std::copy(s.begin(), s.end(), buf); buf[s.length()] = '\0';
        return (int)s.length();
    }

    int nemb_set_buffer_size(int n) {
        if (c_api_is_forked_child || n <= 0) return 0;
        std::lock_guard<std::mutex> l(c_api_mutex);
        return c_api_meter && c_api_meter->set_buffer_size((size_t)n) ? 1 : 0;
    }

    int nemb_set_measurement_interval_ms(int ms) {
        if (c_api_is_forked_child || ms <= 0) return 0;
        std::lock_guard<std::mutex> l(c_api_mutex);
        if(!c_api_meter) return 0;
        c_api_meter->set_measurement_interval_ms(ms);
        return 1;
    }

    // Atomic stop: returns total energy, power, duration, and per-domain JSON
    // breakdown of THIS session in a single locked operation. Race-free under
    // concurrent task tracking. Pass nullptr/0 for json_buf to skip serialization.
    // Domain deltas are signed and never dropped: a negative value (failed domain read
    // or a counter going backwards) is the caller's signal to flag the measurement.
    // Returns: positive bytes written to json_buf on success (0 if buf null/empty),
    //          0 if session invalid, -required_size if buf too small.
    // Domain energy deltas of a session as JSON: a number per domain of a provider that read at both ends (signed), null
    // for a domain of a lost provider (no value, never a zero).
    static std::string domains_json(const codegreen::EnergyDifference& d) {
        std::ostringstream ss;
        ss << std::setprecision(15) << "{";
        bool first = true;
        for (auto& [domain, joules] : d.component_energy) { ss << (first ? "" : ",") << json_str(domain) << ":" << joules; first = false; }
        for (auto& domain : d.lost_domains) { ss << (first ? "" : ",") << json_str(domain) << ":null"; first = false; }
        return ss.str() + "}";
    }

    // Per provider of the last stopped session: {"<provider>": {"energy_j": <delta or null when it was lost at a boundary>,
    // "domains": [...]}}. `codegreen run` uses it to leave a provider lost in any repetition out of every repetition.
    static std::string providers_json(const codegreen::EnergyDifference& d) {
        std::ostringstream ss;
        ss << std::setprecision(15) << "{";
        bool first = true;
        for (auto& [provider, domains] : d.provider_domains) {
            auto it = d.provider_energy.find(provider);
            ss << (first ? "" : ",") << json_str(provider) << ":{\"energy_j\":";
            if (it == d.provider_energy.end()) ss << "null"; else ss << it->second;
            ss << ",\"domains\":" << json_array(domains) << "}";
            first = false;
        }
        return ss.str() + "}";
    }

    int nemb_stop_session_v2(uint64_t i, double* e, double* p, double* dur,
                              char* json_buf, int json_size) {
        if (c_api_is_forked_child) return 0;
        std::lock_guard<std::mutex> l(c_api_mutex);
        if(!c_api_meter) return 0;
        auto diff = c_api_meter->end_session(i);
        last_session_diff = diff;
        if(!diff.is_valid) return 0;
        if(e)   *e   = diff.energy_joules;
        if(p)   *p   = diff.average_power_watts;
        if(dur) *dur = diff.duration_seconds;
        if(!json_buf || json_size <= 0) return 1;
        std::string s = domains_json(diff);
        if((int)s.length() >= json_size) return -(int)s.length();
        std::copy(s.begin(), s.end(), json_buf); json_buf[s.length()] = '\0';
        return (int)s.length();
    }

    int nemb_stop_session(uint64_t i, double* e, double* p) {
        return nemb_stop_session_v2(i, e, p, nullptr, nullptr, 0);
    }
    int nemb_read_current(double* e, double* p) {
        if (c_api_is_forked_child) return 0;
        std::lock_guard<std::mutex> l(c_api_mutex);
        if(!c_api_meter) return 0;
        auto res = c_api_meter->read();
        if(res.is_valid) { if(e)*e=res.energy_joules; if(p)*p=res.power_watts; return 1; }
        return 0;
    }

    void nemb_report_at_exit() {
        if (c_api_is_forked_child) return;
        if (c_api_init_pid != 0 && _nemb_getpid() != c_api_init_pid) return;
        int retries = 10;
        while (retries-- > 0) {
            if (c_api_mutex.try_lock()) {
                if (!c_api_meter) { c_api_mutex.unlock(); return; }
                c_api_lockfree.store(nullptr);
                while (c_api_inflight.load()) std::this_thread::yield();
                codegreen::EnergyMeter::SamplerStats st;
                auto cps = c_api_meter->get_checkpoint_measurements(&st);
                const std::string probe = c_api_meter->probe_json();
                c_api_meter.reset();
                c_api_reported = true;
                c_api_mutex.unlock();

                std::cout.flush();
                std::fflush(stdout);
                if (!nemb_write_result("\n--- CODEGREEN_RESULT_START ---\n" + checkpoints_json(cps, st, probe) + "\n--- CODEGREEN_RESULT_END ---\n"))
                    std::cerr << "NEMB result fd unavailable" << std::endl;
                return;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
        std::cerr << "NEMB result not written: another thread held the NEMB lock for 1 s at exit" << std::endl;
    }

    // Lazy-init state of nemb_mark_checkpoint; guarded by c_api_mutex.
    static bool c_api_init_failed = false;
    static bool c_api_atexit_registered = false;

    void nemb_mark_checkpoint(const char* n) {
        if (c_api_is_forked_child) return;
        c_api_inflight.fetch_add(1);
        if (auto* m = c_api_lockfree.load()) {
            m->mark_checkpoint(n ? n : "");
            c_api_inflight.fetch_sub(1);
            return;
        }
        c_api_inflight.fetch_sub(1);
        std::lock_guard<std::mutex> l(c_api_mutex);
        if(!c_api_meter) {
            if (c_api_init_failed || c_api_reported) return;
            nemb_save_result_fd();  // before providers open files that could take a closed fd 1
            try {
                c_api_meter = std::make_unique<codegreen::EnergyMeter>();
                c_api_init_pid = _nemb_getpid();
            } catch (const std::exception& e) {
                std::cerr << "NEMB init failed: " << e.what() << std::endl;
                c_api_init_failed = true;
                return;
            }
            if (!c_api_atexit_registered) {
                std::atexit(nemb_report_at_exit);
                c_api_atexit_registered = true;
            }
            if (c_api_meter->probe_aggregating()) c_api_lockfree.store(c_api_meter.get());
        }
        if(c_api_meter) c_api_meter->mark_checkpoint(n?n:"");
    }

#ifdef HAVE_JNI
    JNIEXPORT void JNICALL Java_codegreen_runtime_CodeGreenRuntime_nemb_1mark_1checkpoint(
        JNIEnv* env, jclass clazz, jstring name) {
        const char* n = env->GetStringUTFChars(name, nullptr);
        if (n) {
            nemb_mark_checkpoint(n);
            env->ReleaseStringUTFChars(name, n);
        }
    }

    JNIEXPORT jint JNICALL Java_codegreen_runtime_CodeGreenRuntime_nemb_1abi_1version(JNIEnv*, jclass) { return nemb_abi_version(); }

    JNIEXPORT jstring JNICALL Java_codegreen_runtime_CodeGreenRuntime_nemb_1version(JNIEnv* env, jclass) {
        return env->NewStringUTF(nemb_version());
    }

    JNIEXPORT void JNICALL Java_codegreen_runtime_CodeGreenRuntime_nemb_1report_1at_1exit(
        JNIEnv* env, jclass clazz) {
        nemb_report_at_exit();
    }
#endif

    int nemb_get_checkpoints_json(char* b, int m) {
        if (c_api_is_forked_child) return 0;
        std::lock_guard<std::mutex> l(c_api_mutex);
        if(!c_api_meter || !b || m <= 0) return 0;
        auto* lockfree = c_api_lockfree.exchange(nullptr);  // marks wait on the mutex while the aggregate is collected
        while (c_api_inflight.load()) std::this_thread::yield();
        codegreen::EnergyMeter::SamplerStats st;
        auto cps = c_api_meter->get_checkpoint_measurements(&st);
        std::string s = checkpoints_json(cps, st, c_api_meter->probe_json());
        c_api_lockfree.store(lockfree);
        if(s.length() >= (size_t)m) return -(int)s.length();
        std::copy(s.begin(), s.end(), b); b[s.length()] = '\0';
        return (int)s.length();
    }

    // Returns per-domain energy DELTA from the last nemb_stop_session call.
    // This is the energy consumed by the workload per domain, not cumulative; signed (see above).
    int nemb_get_domain_energy_json(char* b, int m) {
        std::lock_guard<std::mutex> l(c_api_mutex);
        std::string s = domains_json(last_session_diff);
        if(s.length() >= (size_t)m) return -(int)s.length();
        std::copy(s.begin(), s.end(), b); b[s.length()] = '\0';
        return (int)s.length();
    }

    // Per-provider energy delta of the last nemb_stop_session (see providers_json).
    int nemb_get_provider_energy_json(char* b, int m) {
        std::lock_guard<std::mutex> l(c_api_mutex);
        std::string s = providers_json(last_session_diff);
        if(s.length() >= (size_t)m) return -(int)s.length();
        std::copy(s.begin(), s.end(), b); b[s.length()] = '\0';
        return (int)s.length();
    }
}