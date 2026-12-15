#include "../../../include/nemb/core/measurement_coordinator.hpp"
#include "../../../include/nemb/utils/precision_timer.hpp"

#include <cstddef>
#include <algorithm>
#include <numeric>
#include <cmath>
#include <iostream>
#include <iomanip>
#include <future>
#include <set>
#include <sstream>
#include <stdexcept>
#include <cstdlib>
#include <ctime>
#ifdef __linux__
#include <pthread.h>
#include <sched.h>
#include <unistd.h>
#include <sys/syscall.h>
#include <dirent.h>
#include <fstream>
#endif

namespace codegreen::nemb {

// A provider reading counts only when it carries an id and a non-negative cumulative energy.
static bool reading_ok(const EnergyReading& r) { return !r.provider_id.empty() && r.energy_joules >= 0; }
// A reading is kept while any provider read succeeded; the others stay in it as invalid.
static bool sync_ok(const SynchronizedReading& r) { return r.providers_active > 0; }

static void atomic_min(std::atomic<int64_t>& a, int64_t v) { for (int64_t c = a.load(); v < c && !a.compare_exchange_weak(c, v);) {} }
static void atomic_max(std::atomic<int64_t>& a, int64_t v) { for (int64_t c = a.load(); v > c && !a.compare_exchange_weak(c, v);) {} }

// CPUs in the calling thread's affinity mask (the main thread's, where NEMB starts), or in thread t's mask; -1 when unreadable.
static int affinity_cpu_count(std::thread* t) {
#ifdef __linux__
    cpu_set_t set;
    CPU_ZERO(&set);
    int rc = t ? pthread_getaffinity_np(t->native_handle(), sizeof(set), &set) : sched_getaffinity(0, sizeof(set), &set);
    return rc == 0 ? CPU_COUNT(&set) : -1;
#else
    (void)t;
    return static_cast<int>(std::thread::hardware_concurrency());
#endif
}

#ifdef __linux__
// CPUs of a taskset-style list "0-3,8"; throws on anything else.
static std::set<int> parse_cpu_list(const std::string& list, const char* what) {
    std::set<int> cpus;
    std::istringstream in(list);
    for (std::string item; std::getline(in, item, ',');) {
        size_t dash = item.find('-'), used = 0;
        try {
            int lo = std::stoi(item, &used), hi = dash == std::string::npos ? lo : std::stoi(item.substr(dash + 1));
            if (used != (dash == std::string::npos ? item.size() : dash) || lo < 0 || hi < lo) throw std::invalid_argument(item);
            for (int c = lo; c <= hi; ++c) cpus.insert(c);
        } catch (const std::logic_error&) {
            throw std::runtime_error(std::string(what) + ": cannot parse CPU list '" + list + "'");
        }
    }
    return cpus;
}
#endif

int resolve_sampler_cpu(const std::string& configured, std::string* shares) {
#ifdef __linux__
    const char* env = std::getenv("CODEGREEN_SAMPLER_CPU");  // a launcher's choice for this run wins over the config
    const std::string spec = env && *env ? env : configured;
    if (spec == "off") return -1;
    if (spec != "auto" && spec.find_first_not_of("0123456789") != std::string::npos)
        throw std::runtime_error("sampler_cpu '" + spec + "' (" + (env && *env ? "CODEGREEN_SAMPLER_CPU" : "config") + ") must be auto, off or a CPU number");
    cpu_set_t allowed;
    CPU_ZERO(&allowed);
    if (sched_getaffinity(0, sizeof(allowed), &allowed) != 0) throw std::runtime_error("sampler_cpu: sched_getaffinity failed");
    auto degrade = [&](const std::string& why) {  // the sampler then runs unpinned, sharing the workload's CPUs: reported, never fatal
        if (shares) *shares = why;
        return -1;
    };
    if (spec != "auto") {
        int cpu = std::stoi(spec);
        if (cpu >= CPU_SETSIZE || !CPU_ISSET(cpu, &allowed)) return degrade("sampler_cpu " + spec + " is not in the process's allowed CPUs");
        return cpu;
    }
    const char* workload = std::getenv("CODEGREEN_WORKLOAD_CPUS");
    if (!workload || !*workload) return -1;
    auto taken = parse_cpu_list(workload, "CODEGREEN_WORKLOAD_CPUS");
    for (int c = 0; c < CPU_SETSIZE; ++c)
        if (CPU_ISSET(c, &allowed) && !taken.count(c)) return c;
    return degrade("sampler_cpu auto: every allowed CPU is in CODEGREEN_WORKLOAD_CPUS=" + std::string(workload));
#else
    (void)configured;
    (void)shares;
    return -1;
#endif
}

#ifdef __linux__
// A launcher's CODEGREEN_WORKLOAD_CPUS bounds every thread of the process (but the sampler's) to those CPUs less the sampler's,
// so workload threads never share the sampler CPU. False when unset. `outside` lists workload CPUs the process may not use.
static bool workload_cpu_mask(int sampler_cpu, cpu_set_t& narrowed, std::string* outside = nullptr) {
    const char* workload = std::getenv("CODEGREEN_WORKLOAD_CPUS");
    if (!workload || !*workload) return false;
    cpu_set_t allowed;
    CPU_ZERO(&allowed);
    CPU_ZERO(&narrowed);
    if (sched_getaffinity(0, sizeof(allowed), &allowed) != 0) throw std::runtime_error("workload CPUs: sched_getaffinity failed");
    std::string out;
    for (int c : parse_cpu_list(workload, "CODEGREEN_WORKLOAD_CPUS")) {
        if (c >= CPU_SETSIZE || !CPU_ISSET(c, &allowed)) out += (out.empty() ? "" : ",") + std::to_string(c);
        else if (c != sampler_cpu) CPU_SET(c, &narrowed);
    }
    if (outside) *outside = out;
    return true;
}

static std::vector<int> process_tids() {
    std::vector<int> tids;
    if (DIR* d = opendir("/proc/self/task")) {
        while (dirent* e = readdir(d)) if (e->d_name[0] != '.') tids.push_back(std::atoi(e->d_name));
        closedir(d);
    }
    return tids;
}

// Narrow each thread but `except_tid` to its current mask intersected with `mask`; a thread with an empty intersection is left alone.
static void narrow_threads(const cpu_set_t& mask, int except_tid) {
    for (int tid : process_tids()) {
        cpu_set_t cur, now;
        if (tid == except_tid || sched_getaffinity(tid, sizeof(cur), &cur) != 0) continue;
        CPU_AND(&now, &cur, &mask);
        if (CPU_COUNT(&now) > 0) sched_setaffinity(tid, sizeof(now), &now);
    }
}
#endif

MeasurementCoordinator::MeasurementCoordinator(const CoordinatorConfig& config)
    : config_(config), interval_ms_(config.measurement_interval.count()),
      interval_ms_min_(config.measurement_interval.count()), interval_ms_max_(config.measurement_interval.count()) {
    std::cerr << "[NEMB] measurement_interval=" << config_.measurement_interval.count()
              << "ms buffer_size=" << config_.measurement_buffer_size
              << " cross_validation_threshold=" << config_.cross_validation_threshold
              << std::endl;
}

MeasurementCoordinator::~MeasurementCoordinator() {
    stop_measurements();
}

bool MeasurementCoordinator::add_provider(std::unique_ptr<EnergyProvider> provider, const std::string& name) {
    std::unique_lock<std::shared_mutex> lock(providers_mutex_);

    if (!provider) {
        std::cerr << "Cannot add null energy provider" << std::endl;
        return false;
    }

    if (running_.load()) {
        std::cerr << "Cannot add provider while measurements are active" << std::endl;
        return false;
    }

    std::string provider_name = name.empty() ? provider->get_name() : name;
    std::cerr << "Adding energy provider: " << provider_name << std::endl;

    if (!provider->is_available()) {
        std::cerr << "  Provider not available: " << provider_name << std::endl;
        return false;
    }
    provider->set_max_consecutive_failures(config_.max_consecutive_failures);

    ProviderState state;
    state.provider = std::move(provider);
    state.active = true;
    state.failed = false;
    state.consecutive_failures = 0;
    state.last_successful_reading = std::chrono::steady_clock::now();
    
    providers_[provider_name] = std::move(state);
    
    std::cerr << "  Provider added successfully: " << provider_name << std::endl;
    return true;
}

bool MeasurementCoordinator::remove_provider(const std::string& provider_name) {
    std::unique_lock<std::shared_mutex> lock(providers_mutex_);
    
    if (running_.load()) {
        std::cerr << "Cannot remove provider while measurements are active" << std::endl;
        return false;
    }
    
    auto it = providers_.find(provider_name);
    if (it == providers_.end()) {
        std::cerr << "Provider not found: " << provider_name << std::endl;
        return false;
    }
    
    std::cerr << "Removing energy provider: " << provider_name << std::endl;
    it->second.provider->shutdown();
    providers_.erase(it);
    
    return true;
}

bool MeasurementCoordinator::start_measurements() {
    if (running_.load()) {
        std::cerr << "Measurements already active" << std::endl;
        return false;
    }
    
    {
        std::shared_lock<std::shared_mutex> lock(providers_mutex_);
        if (providers_.empty()) {
            std::cerr << "No energy providers available" << std::endl;
            return false;
        }
    }
    
    std::cerr << "Starting coordinated measurements..." << std::endl;
    
    // Reset statistics and filtering state
    {
        std::lock_guard<std::mutex> lock(stats_mutex_);
        statistics_ = CoordinatorStatistics{};
    }
    filtered_power_ = 0.0;
    filter_first_reading_ = true;
    rejected_readings_.store(0);
    interval_ms_min_.store(interval_ms_.load());
    interval_ms_max_.store(interval_ms_.load());

    // Before any thread exists: a malformed setting fails the start, a CPU the process cannot use degrades to an unpinned sampler
    sampler_warnings_.clear();
    std::string shares;
    int cpu = resolve_sampler_cpu(config_.sampler_cpu, &shares);
#ifdef __linux__
    cpu_set_t workload;
    std::string outside;
    bool narrow = workload_cpu_mask(cpu, workload, &outside);
    if (narrow && CPU_COUNT(&workload) == 0 && cpu >= 0) {
        cpu_set_t without_sampler;
        workload_cpu_mask(-1, without_sampler);
        if (CPU_COUNT(&without_sampler) > 0) {  // the sampler's CPU is the workload's only allowed one: the sampler goes unpinned
            shares = "sampler_cpu " + std::to_string(cpu) + " is the only allowed CPU of CODEGREEN_WORKLOAD_CPUS";
            cpu = -1;
            workload = without_sampler;
        }
    }
    if (narrow && CPU_COUNT(&workload) == 0) {
        outside = std::getenv("CODEGREEN_WORKLOAD_CPUS");
        narrow = false;  // nothing to narrow to: threads keep their masks
    }
    if (!outside.empty())
        sampler_warnings_["WORKLOAD_CPUS_OUTSIDE_MASK"] = "CODEGREEN_WORKLOAD_CPUS CPU(s) " + outside + " are outside the process's allowed set" +
                                                          (narrow ? "; threads are narrowed to the rest" : "; threads keep their masks");
#endif
    if (!shares.empty()) sampler_warnings_["SAMPLER_SHARES_WORKLOAD_CPUS"] = shares;
    sampler_cpu_.store(cpu);
    running_.store(true);

    // Seed the buffer synchronously so the first marker is bracketed by a real reading.
    SynchronizedReading seed;
    if (sample_now(seed)) buffer_reading(seed);

    // Start worker threads
    sampler_tid_promise_ = std::promise<int>();
    auto sampler_tid = sampler_tid_promise_.get_future();
    measurement_thread_ = std::thread(&MeasurementCoordinator::measurement_loop, this);
    provider_health_thread_ = std::thread(&MeasurementCoordinator::provider_health_loop, this);
#ifdef __linux__
    if (cpu >= 0) {
        cpu_set_t one;
        CPU_ZERO(&one);
        CPU_SET(cpu, &one);
        if (int rc = pthread_setaffinity_np(measurement_thread_.native_handle(), sizeof(one), &one)) {
            stop_measurements();
            throw std::runtime_error("sampler_cpu " + std::to_string(cpu) + ": pthread_setaffinity_np failed (" + std::to_string(rc) + ")");
        }
    }
#endif
    sampler_tid_ = sampler_tid.get();
#ifdef __linux__
    if (narrow) narrow_threads(workload, sampler_tid_);  // JVM GC/JIT threads and pools that exist already leave the sampler CPU
#endif
    affinity_cpus_.store(affinity_cpu_count(nullptr));
    sampler_affinity_cpus_.store(affinity_cpu_count(&measurement_thread_));

    std::cerr << "  Measurements started" << std::endl;
    return true;
}

static uint64_t thread_cpu_ns(std::thread& t) {
#ifdef __linux__
    clockid_t clock;
    timespec ts;
    if (t.joinable() && pthread_getcpuclockid(t.native_handle(), &clock) == 0 && clock_gettime(clock, &ts) == 0)
        return static_cast<uint64_t>(ts.tv_sec) * 1000000000ull + static_cast<uint64_t>(ts.tv_nsec);
#else
    (void)t;
#endif
    return 0;
}

uint64_t MeasurementCoordinator::own_cpu_ns() {
    return running_.load() ? thread_cpu_ns(measurement_thread_) + thread_cpu_ns(provider_health_thread_) : own_cpu_ns_.load();
}

void MeasurementCoordinator::stop_measurements() {
    if (!running_.load()) {
        return;
    }
    own_cpu_ns_.store(own_cpu_ns());

    running_.store(false);

    // Wake up any waiting threads
    {
        std::lock_guard<std::mutex> lock(shutdown_mutex_);
        shutdown_cv_.notify_all();
    }
    readings_condition_.notify_all();

    if (measurement_thread_.joinable()) measurement_thread_.join();
    if (provider_health_thread_.joinable()) provider_health_thread_.join();
}

SynchronizedReading MeasurementCoordinator::get_synchronized_reading(bool boundary, bool shared) {
    if (!running_.load()) {
        SynchronizedReading reading;
        reading.providers_active = 0;
        reading.providers_failed = 0;
        return reading;
    }
    
    auto provider_readings = collect_provider_readings(boundary, shared);
    return align_measurements(provider_readings);
}

bool MeasurementCoordinator::sample_now(SynchronizedReading& out) {
    std::set<std::string> already_lost;  // a provider that is no longer read (lost) has no failed reads to count
    {
        std::shared_lock<std::shared_mutex> lock(providers_mutex_);
        for (const auto& [name, state] : providers_) if (!state.active || state.failed) already_lost.insert(name);
    }
    auto readings = collect_provider_readings();
    out = align_measurements(readings);
    {
        std::unique_lock<std::shared_mutex> lock(providers_mutex_);
        for (const auto& [name, r] : readings) {
            auto it = providers_.find(name);
            if (!r.valid && it != providers_.end() && !already_lost.count(name)) it->second.rejected++;
        }
    }
    if (sync_ok(out)) return true;
    rejected_readings_++;
    return false;
}

std::map<std::string, MeasurementCoordinator::ProviderCounts> MeasurementCoordinator::provider_counts() const {
    std::shared_lock<std::shared_mutex> lock(providers_mutex_);
    std::map<std::string, ProviderCounts> counts;
    for (const auto& [name, state] : providers_)
        counts[name] = {state.rejected, state.provider->get_held_readings(), state.provider->get_boundary_held(),
                        state.provider->get_boundary_held_max_ns(), state.restarts, state.provider->counter_checks(),
                        state.readings, state.last_ns, state.max_stall_ns, state.failed, state.lost_ns, state.domains};
    return counts;
}

std::vector<SynchronizedReading> MeasurementCoordinator::collect_measurements_for_duration(
    std::chrono::milliseconds duration) {
    
    std::vector<SynchronizedReading> readings;
    
    auto start_time = std::chrono::steady_clock::now();
    auto end_time = start_time + duration;
    
    while (std::chrono::steady_clock::now() < end_time && running_.load()) {
        readings.push_back(get_synchronized_reading());
        std::this_thread::sleep_for(measurement_interval());
    }
    
    return readings;
}

std::vector<std::string> MeasurementCoordinator::get_active_providers() const {
    std::shared_lock<std::shared_mutex> lock(providers_mutex_);
    
    std::vector<std::string> active_providers;
    for (const auto& [name, state] : providers_) {
        if (state.active && !state.failed) {
            active_providers.push_back(name);
        }
    }
    
    return active_providers;
}

std::vector<std::string> MeasurementCoordinator::get_failed_providers() const {
    std::shared_lock<std::shared_mutex> lock(providers_mutex_);
    
    std::vector<std::string> failed_providers;
    for (const auto& [name, state] : providers_) {
        if (state.failed) {
            failed_providers.push_back(name);
        }
    }
    
    return failed_providers;
}

std::map<std::string, EnergyProviderSpec> MeasurementCoordinator::get_provider_specifications() const {
    std::shared_lock<std::shared_mutex> lock(providers_mutex_);
    
    std::map<std::string, EnergyProviderSpec> specs;
    for (const auto& [name, state] : providers_) {
        specs[name] = state.provider->get_specification();
    }
    
    return specs;
}

bool MeasurementCoordinator::restart_provider(const std::string& provider_name) {
    std::unique_lock<std::shared_mutex> lock(providers_mutex_);
    
    auto it = providers_.find(provider_name);
    if (it == providers_.end()) {
        return false;
    }
    
    auto& state = it->second;
    
    // Try to reinitialize
    if (state.provider->initialize()) {
        state.failed = false;
        state.active = true;
        state.consecutive_failures = 0;
        state.restarts++;
        state.last_successful_reading = std::chrono::steady_clock::now();
        return true;
    }

    return false;
}

std::vector<SynchronizedReading> MeasurementCoordinator::ordered_readings_locked() const {
    std::vector<SynchronizedReading> result;
    result.reserve(readings_buffer_.size());
    size_t start = buffer_full_.load(std::memory_order_acquire) ? buffer_write_index_.load(std::memory_order_acquire) : 0;
    for (size_t i = 0; i < readings_buffer_.size(); ++i)
        result.push_back(readings_buffer_[(start + i) % readings_buffer_.size()]);
    std::lock_guard<std::mutex> p(pending_mutex_);  // newer than every buffered reading
    result.insert(result.end(), pending_.begin(), pending_.end());
    return result;
}

std::vector<SynchronizedReading> MeasurementCoordinator::get_readings_since(uint64_t since_ns) const {
    std::lock_guard<std::mutex> lock(readings_mutex_);
    const size_t n = readings_buffer_.size(), start = buffer_full_.load(std::memory_order_acquire) ? buffer_write_index_.load(std::memory_order_acquire) : 0;
    auto at = [&](size_t i) -> const SynchronizedReading& { return readings_buffer_[(start + i) % n]; };
    size_t lo = 0, hi = n;  // first logical index with a timestamp >= since_ns
    while (lo < hi) { size_t mid = (lo + hi) / 2; if (at(mid).common_timestamp_ns < since_ns) lo = mid + 1; else hi = mid; }
    std::vector<SynchronizedReading> result;
    result.reserve(n - lo);
    for (size_t i = lo; i < n; ++i) result.push_back(at(i));
    {
        std::lock_guard<std::mutex> p(pending_mutex_);
        for (const auto& r : pending_) if (r.common_timestamp_ns >= since_ns) result.push_back(r);
    }
    if (!result.empty()) atomic_max(read_upto_ns_, static_cast<int64_t>(result.back().common_timestamp_ns));
    return result;
}

std::vector<SynchronizedReading> MeasurementCoordinator::get_buffered_readings() const {
    std::lock_guard<std::mutex> lock(readings_mutex_);
    return ordered_readings_locked();
}

void MeasurementCoordinator::set_measurement_interval_ms(int interval_ms) {
    int64_t ms = std::clamp(interval_ms, 1, 60000);
    interval_ms_.store(ms);
    atomic_min(interval_ms_min_, ms);
    atomic_max(interval_ms_max_, ms);
    interval_gen_++;
    std::lock_guard<std::mutex> lock(shutdown_mutex_);
    shutdown_cv_.notify_all();
}

bool MeasurementCoordinator::set_buffer_size(size_t size) {
    if (size == 0) return false;
    std::lock_guard<std::mutex> lock(readings_mutex_);
    auto ordered = ordered_readings_locked();
    { std::lock_guard<std::mutex> p(pending_mutex_); pending_.clear(); }  // now in `ordered`
    bool dropped = ordered.size() > size;
    if (dropped) {  // the newest dropped reading decides, as an overwrite does in append_locked
        if (static_cast<int64_t>(ordered[ordered.size() - size - 1].common_timestamp_ns) > read_upto_ns_.load()) lost_unread_.store(true, std::memory_order_release);
        ordered.erase(ordered.begin(), ordered.end() - static_cast<std::ptrdiff_t>(size));
    }
    readings_buffer_ = std::move(ordered);
    readings_buffer_.reserve(size);
    buffer_write_index_.store(0, std::memory_order_release);
    if (dropped) buffer_full_.store(true, std::memory_order_release);
    config_.measurement_buffer_size = static_cast<uint32_t>(size);
    return true;
}

MeasurementCoordinator::CoordinatorStatistics MeasurementCoordinator::get_statistics() const {
    std::lock_guard<std::mutex> lock(stats_mutex_);
    return statistics_;
}

void MeasurementCoordinator::reset_statistics() {
    std::lock_guard<std::mutex> lock(stats_mutex_);
    statistics_ = CoordinatorStatistics{};
}

// Private methods

void MeasurementCoordinator::measurement_loop() {
#ifdef __linux__
    sampler_tid_promise_.set_value(static_cast<int>(syscall(SYS_gettid)));
#else
    sampler_tid_promise_.set_value(-1);
#endif
    while (running_.load()) {
        auto start_time = std::chrono::steady_clock::now();

        try {
            SynchronizedReading synchronized_reading;
            if (!sample_now(synchronized_reading)) {
                update_statistics(synchronized_reading, false);
            } else {
                if (config_.enable_real_time_filtering) apply_real_time_filtering(synchronized_reading);
                bool validation_passed = !config_.enable_outlier_detection || cross_validate_measurements(synchronized_reading);
                buffer_reading(synchronized_reading);
                update_statistics(synchronized_reading, validation_passed);
            }

        } catch (const std::exception& e) {
            std::cerr << "Error in measurement loop: " << e.what() << std::endl;
        }

        // Condition-variable wait: shutdown and interval changes wake the sampler immediately
        uint64_t gen = interval_gen_.load();
        auto elapsed = std::chrono::steady_clock::now() - start_time;
        auto sleep_time = measurement_interval() - elapsed;

        if (sleep_time > std::chrono::milliseconds::zero()) {
            std::unique_lock<std::mutex> lock(shutdown_mutex_);
            shutdown_cv_.wait_for(lock, sleep_time, [this, gen]{ return !running_.load() || interval_gen_.load() != gen; });
        }
    }
}

void MeasurementCoordinator::provider_health_loop() {
    using clock = std::chrono::steady_clock;
    auto next_health = clock::now() + config_.provider_restart_interval;
    while (running_.load()) {
        auto wake = next_health;
        if (periodic_) wake = std::min(wake, clock::now() + periodic_interval_);
        {
            std::unique_lock<std::mutex> lock(shutdown_mutex_);
            shutdown_cv_.wait_until(lock, wake, [this]{ return !running_.load(); });
        }
        if (!running_.load()) break;
        if (periodic_) periodic_();
        if (clock::now() >= next_health) {
            if (config_.auto_restart_failed_providers) check_provider_health();
            next_health = clock::now() + config_.provider_restart_interval;
        }
    }
}

MeasurementCoordinator::CpuReport MeasurementCoordinator::sampler_cpu_report() const {
    CpuReport r{"not_pinned", sampler_warnings_};
    const int cpu = sampler_cpu_.load();
#ifdef __linux__
    if (cpu < 0) return r;
    r.thread_check = "ok";
    std::string sharing;
    for (int tid : process_tids()) {
        if (tid == sampler_tid_) continue;
        std::ifstream status("/proc/self/task/" + std::to_string(tid) + "/status");
        for (std::string line; std::getline(status, line);) {
            if (line.rfind("Cpus_allowed_list:", 0) != 0) continue;
            std::string list = line.substr(line.find(':') + 1);
            list.erase(0, list.find_first_not_of(" \t"));
            if (parse_cpu_list(list, "Cpus_allowed_list").count(cpu)) sharing += (sharing.empty() ? "" : ",") + std::to_string(tid);
        }
    }
    if (!sharing.empty()) {
        r.thread_check = "shared";
        auto& w = r.warnings["SAMPLER_SHARES_WORKLOAD_CPUS"];
        w += (w.empty() ? "" : "; ") + std::string("thread(s) ") + sharing + " may still run on the sampler's CPU " + std::to_string(cpu);
    }
#else
    r.thread_check = "unavailable";
    (void)cpu;
#endif
    return r;
}

std::map<std::string, EnergyReading> MeasurementCoordinator::collect_provider_readings(bool boundary, bool shared) {
    std::unique_lock<std::shared_mutex> lock(providers_mutex_);
    
    std::map<std::string, EnergyReading> readings;
    
    for (auto& [name, state] : providers_) {
        EnergyReading lost;  // a failed provider stays in the set, named and invalid, so it never silently shrinks
        lost.provider_id = name;
        lost.valid = false;
        if (!state.active || state.failed) {
            readings[name] = lost;
            continue;
        }

        try {
            // Direct provider reading - no timeout needed with non-blocking I/O
            auto reading = boundary ? state.provider->get_boundary_reading(shared) : state.provider->get_reading();
            reading.valid = reading_ok(reading);
            reading.provider_id = name;  // the registry name keys the reading everywhere (markers, sampler providers)
            readings[name] = reading;

            if (reading.valid) {
                state.domains.clear();
                for (const auto& [dom, j] : reading.domain_energy_joules) state.domains.push_back(dom);
                state.last_successful_reading = std::chrono::steady_clock::now();
                state.consecutive_failures = 0;
                if (!boundary) {  // stall facts: a provider whose cumulative energy stops changing is counted, never filled
                    uint64_t t = utils::PrecisionTimer::monotonic_timestamp_ns();
                    if (!state.readings++ || reading.energy_joules != state.last_j) { state.last_j = reading.energy_joules; state.advance_ns = t; }
                    state.max_stall_ns = std::max(state.max_stall_ns, t - state.advance_ns);
                    state.last_ns = t;
                }
            } else {
                state.consecutive_failures++;
                if (state.consecutive_failures > config_.max_consecutive_failures) {
                    state.failed = true;
                    state.lost_ns = utils::PrecisionTimer::monotonic_timestamp_ns();
                    std::cerr << "Provider failed: " << name << std::endl;
                }
            }

        } catch (const std::exception& e) {
            state.consecutive_failures++;
            readings[name] = lost;
            std::cerr << "Exception reading from " << name << ": " << e.what() << std::endl;

            if (state.consecutive_failures > config_.max_consecutive_failures) {
                state.failed = true;
                state.lost_ns = utils::PrecisionTimer::monotonic_timestamp_ns();
                std::cerr << "Provider " << name << " marked as failed due to repeated exceptions" << std::endl;
            }
        }
    }
    
    return readings;
}

SynchronizedReading MeasurementCoordinator::align_measurements(
    const std::map<std::string, EnergyReading>& provider_readings) {
    
    SynchronizedReading result;
    
    if (provider_readings.empty()) {
        result.providers_active = 0;
        result.providers_failed = 0;
        return result;
    }
    
    // Use the most recent timestamp as the common timestamp
    uint64_t max_timestamp = 0;
    for (const auto& [name, reading] : provider_readings) {
        if (reading.valid) {
            max_timestamp = std::max(max_timestamp, reading.timestamp_ns);
        }
    }
    
    result.common_timestamp_ns = max_timestamp;
    
    // Aggregate measurements
    double total_power = 0.0;
    double total_energy = 0.0;
    uint32_t valid_count = 0;
    
    for (const auto& [name, reading] : provider_readings) {
        result.provider_readings.push_back(reading);
        
        if (reading.valid) {
            total_power += reading.average_power_watts;
            total_energy += reading.energy_joules;
            valid_count++;
        }
    }
    
    result.total_system_power_watts = total_power;
    result.total_system_energy_joules = total_energy;
    result.providers_active = valid_count;
    result.providers_failed = static_cast<uint32_t>(provider_readings.size()) - valid_count;
    
    // Simple confidence calculation
    if (valid_count > 0) {
        result.measurement_confidence = static_cast<double>(valid_count) / provider_readings.size();
    }
    
    return result;
}

bool MeasurementCoordinator::cross_validate_measurements(SynchronizedReading& reading) {
    if (reading.provider_readings.size() < 2) {
        return true; // Can't cross-validate with single provider
    }
    
    // Simple validation: check if power readings are within reasonable range of each other
    std::vector<double> power_values;
    for (const auto& provider_reading : reading.provider_readings) {
        if (provider_reading.valid && provider_reading.average_power_watts > 0) {
            power_values.push_back(provider_reading.average_power_watts);
        }
    }
    
    if (power_values.size() < 2) {
        return true;
    }
    
    double mean = std::accumulate(power_values.begin(), power_values.end(), 0.0) / power_values.size();
    
    for (double power : power_values) {
        double deviation = std::abs(power - mean) / mean;
        if (deviation > config_.cross_validation_threshold) {
            reading.cross_validation_passed = false;
            reading.max_provider_deviation = std::max(reading.max_provider_deviation, deviation);
            return false;
        }
    }
    
    return true;
}

void MeasurementCoordinator::apply_real_time_filtering(SynchronizedReading& reading) {
    const double alpha = 0.1;
    filtered_power_ = filter_first_reading_ ? reading.total_system_power_watts
                                            : alpha * reading.total_system_power_watts + (1.0 - alpha) * filtered_power_;
    filter_first_reading_ = false;
    reading.filtered_system_power_watts = filtered_power_;  // supplementary; the raw total is left untouched
    reading.power_filtered = true;
}

void MeasurementCoordinator::buffer_reading(const SynchronizedReading& reading) {
    // The sampler never waits on a reader: a reader copies the whole buffer under readings_mutex_, which delayed the next reading
    // by tens of ms on a full buffer (SAMPLER_STARVED). A reading taken meanwhile waits in pending_ (readers include it) and is
    // appended, in order, at the next uncontended reading.
    std::unique_lock<std::mutex> lock(readings_mutex_, std::try_to_lock);
    if (!lock.owns_lock()) {
        std::lock_guard<std::mutex> p(pending_mutex_);
        pending_.push_back(reading);
        return;
    }
    std::vector<SynchronizedReading> waiting;
    { std::lock_guard<std::mutex> p(pending_mutex_); waiting.swap(pending_); }
    for (const auto& r : waiting) append_locked(r);
    append_locked(reading);
    readings_condition_.notify_one();
}

void MeasurementCoordinator::append_locked(const SynchronizedReading& reading) {
    if (config_.on_reading) config_.on_reading(reading);

    if (readings_buffer_.size() < config_.measurement_buffer_size) {
        readings_buffer_.push_back(reading);
    } else {
        // Circular buffer - overwrite oldest
        size_t write_idx = buffer_write_index_.load(std::memory_order_relaxed);
        if (static_cast<int64_t>(readings_buffer_[write_idx].common_timestamp_ns) > read_upto_ns_.load()) lost_unread_.store(true, std::memory_order_release);
        readings_buffer_[write_idx] = reading;
        buffer_write_index_.store((write_idx + 1) % config_.measurement_buffer_size, std::memory_order_release);
        buffer_full_.store(true, std::memory_order_release);
    }
}

void MeasurementCoordinator::check_provider_health() {
    std::unique_lock<std::shared_mutex> lock(providers_mutex_);
    
    auto now = std::chrono::steady_clock::now();
    
    for (auto& [name, state] : providers_) {
        if (state.failed) {
            auto time_since_restart = now - state.last_restart_attempt;
            
            if (time_since_restart >= config_.provider_restart_interval) {
                std::cerr << "Attempting to restart failed provider: " << name << std::endl;
                state.last_restart_attempt = now;
                
                if (state.provider->initialize()) {
                    state.failed = false;
                    state.active = true;
                    state.consecutive_failures = 0;
                    state.restarts++;
                    state.last_successful_reading = now;
                    std::cerr << "Restarted provider " << name << "; its cumulative energy is discontinuous here" << std::endl;
                }
            }
        }
    }
}

void MeasurementCoordinator::update_statistics(const SynchronizedReading& reading, bool success) {
    std::lock_guard<std::mutex> lock(stats_mutex_);
    
    statistics_.total_synchronized_readings++;
    
    if (!success) {
        statistics_.failed_synchronizations++;
    }
    
    if (!reading.cross_validation_passed) {
        statistics_.cross_validation_failures++;
    }
    
    // Update per-provider statistics
    for (const auto& provider_reading : reading.provider_readings) {
        const std::string& name = provider_reading.provider_id;
        
        if (provider_reading.valid) {
            statistics_.provider_success_counts[name]++;
        } else {
            statistics_.provider_failure_counts[name]++;
        }
    }
}

} // namespace codegreen::nemb