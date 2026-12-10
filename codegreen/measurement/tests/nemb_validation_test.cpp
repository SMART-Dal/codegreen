#include <algorithm>
#include <cstdint>
#include <atomic>
#include <csignal>
#include <sched.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <stdexcept>
#include <sstream>
#include <thread>
#include <unistd.h>
#include <vector>

#include "nemb/codegreen_energy.hpp"
#include "nemb/config_loader.hpp"
#include "nemb/core/energy_provider.hpp"
#include "nemb/core/measurement_coordinator.hpp"
#include "nemb/drivers/intel_rapl_provider.hpp"
#include "nemb/drivers/nvidia_gpu_provider.hpp"
#include "nemb/utils/precision_timer.hpp"
#include "nemb/utils/session_registry.hpp"

using namespace codegreen;
using namespace codegreen::nemb;
using CP = EnergyMeter::CorrelatedCheckpoint;
extern "C" {
int nemb_abi_version();
const char* nemb_version();
int nemb_gpu_processes_json(char*, int);
int nemb_initialize();
}
namespace fs = std::filesystem;

static int failures = 0;
#define CHECK(c) do { if (!(c)) { std::cerr << "FAIL " << __LINE__ << ": " #c "\n"; ++failures; } } while (0)

static SynchronizedReading sr(uint64_t t, double cpu, double gpu, double watts) {
    SynchronizedReading r;
    r.common_timestamp_ns = t;
    for (auto [id, j] : {std::pair<const char*, double>{"intel_rapl", cpu}, {"nvidia_gpu", gpu}}) {
        EnergyReading e; e.provider_id = id; e.energy_joules = j; e.timestamp_ns = t;
        r.provider_readings.push_back(e);
    }
    r.total_system_energy_joules = cpu + gpu;
    r.total_system_power_watts = watts;
    r.providers_active = 2;
    return r;
}

static std::vector<CP> correlate(const std::vector<SynchronizedReading>& R, std::vector<uint64_t> ts, const std::set<std::string>& excluded = {}) {
    std::vector<CP> cps;
    for (auto t : ts) { CP c; c.name = "m"; c.timestamp_ns = t; cps.push_back(c); }
    EnergyMeter::correlate(R, cps, excluded);
    for (auto& c : cps) {
        double s = 0; for (auto& [id, j] : c.provider_j) if (!excluded.count(id)) s += j;
        CHECK(s == c.cumulative_energy_joules);
    }
    return cps;
}

static void test_correlate() {
    std::vector<SynchronizedReading> R{sr(100, 10, 1, 5), sr(200, 20, 2, 6), sr(400, 40, 4, 8)};
    auto c = correlate(R, {50, 150, 200, 250, 350, 500});
    CHECK(c[0].clamp == "before_first" && c[0].ri == 0 && c[0].cumulative_energy_joules == 11);
    CHECK(c[1].clamp == "none" && c[1].ri == 1 && c[1].provider_j["intel_rapl"] == 15 && c[1].provider_j["nvidia_gpu"] == 1.5);
    CHECK(std::fabs(c[1].instantaneous_power_watts - 5.5) < 1e-12);
    CHECK(c[2].clamp == "none" && c[2].ri == 1 && c[2].cumulative_energy_joules == 22);
    CHECK(c[3].ri == 2 && c[4].ri == 2 && c[4].ri - c[3].ri == 0);  // window inside one sampler gap: zero samples
    CHECK(std::fabs(c[4].cumulative_energy_joules - c[3].cumulative_energy_joules - 11) < 1e-12);
    CHECK(c[5].clamp == "after_last" && c[5].ri == 3 && c[5].cumulative_energy_joules == 44);
    std::vector<SynchronizedReading> flat{sr(100, 1.681159797089, 0.3, 1), sr(200, 1.681159797089, 0.3, 1), sr(300, 1.7, 0.3, 1)};
    double prev = 0;
    for (auto& f : correlate(flat, {110, 137, 151, 199, 200, 201, 260, 299})) { CHECK(f.provider_j["intel_rapl"] >= prev); prev = f.provider_j["intel_rapl"]; }
    std::vector<SynchronizedReading> wrapped{sr(1000, 100, 0, 1), sr(1010, 101, 0, 1)};
    auto w = correlate(wrapped, {500, 1005});
    CHECK(w[0].clamp == "before_first" && w[1].clamp == "none" && w[1].ri == 1);
    bool threw = false;
    try { correlate({}, {1}); } catch (const std::invalid_argument&) { threw = true; }
    CHECK(threw);
}

static std::atomic<int> flaky_calls{0}, flaky_from{0}, flaky_to{0};  // fake_flaky: reads number [from, to) fail (not lost: fewer than max_consecutive_failures)
static std::atomic<int> pause_next_read_ms{0};  // the next read of any fake provider sleeps this long (a sampler stall)

// ok: readings carry energy; init: initialize()/self_test() succeed; group: counter_group; hold: every read is a held value;
// boundary: session boundaries read a separate counter series (energy_source integrated_power, boundary_source counter);
// stall: reads succeed but the cumulative energy never changes.
class FakeProvider : public EnergyProvider {
public:
    explicit FakeProvider(bool ok, std::string group = "", bool init = true, bool hold = false, bool boundary = false,
                          bool stall = false, bool flaky = false)
        : ok_(ok), init_(init), hold_(hold), boundary_(boundary), stall_(stall), flaky_(flaky), group_(std::move(group)) {}
    bool initialize() override {
        if (!init_) std::cerr << "fake: no device\n";
        return init_;
    }
    EnergyReading get_reading() override {
        if (int ms = pause_next_read_ms.exchange(0)) std::this_thread::sleep_for(std::chrono::milliseconds(ms));
        EnergyReading r; r.provider_id = "fake"; r.timestamp_ns = utils::PrecisionTimer::monotonic_timestamp_ns();
        r.energy_joules = ok_ ? (j_ += stall_ ? 0.0 : 0.5) : -1.0;
        if (flaky_) { int n = ++flaky_calls; if (n >= flaky_from && n < flaky_to) r.energy_joules = -1.0; }
        r.average_power_watts = ok_ ? j_ : 0.0;  // rising power: an EMA lags behind it
        if (hold_) held_readings_++;
        return r;
    }
    EnergyReading get_boundary_reading(bool shared) override {  // a separate counter series, far above the sampled one
        EnergyReading r = get_reading();
        if (boundary_ && shared) r.energy_joules = b_ + 1;  // last counter value plus the integral since: no counter read
        else if (boundary_) { r.energy_joules = b_ += 10; record_boundary_hold(static_cast<uint64_t>(b_ - 1e6)); }
        return r;
    }
    std::map<std::string, CounterCheck> counter_checks() const override {
        return boundary_ ? std::map<std::string, CounterCheck>{{"dev0", {b_ - 1e6, 9.5, 1000, 3}}} : std::map<std::string, CounterCheck>{};
    }
    EnergyProviderSpec get_specification() const override {
        EnergyProviderSpec s;
        s.hardware_type = "cpu";
        s.counter_group = group_;
        s.update_interval = std::chrono::microseconds(2500);
        if (boundary_) { s.energy_source = "integrated_power"; s.boundary_source = "counter"; }
        return s;
    }
    bool self_test() override { return init_; }
    bool is_available() const override { return true; }
    void shutdown() override {}
    std::string get_name() const override { return ok_ ? "fake_ok" : "fake_bad"; }
private:
    bool ok_, init_, hold_, boundary_, stall_, flaky_;
    std::string group_;
    double j_{0}, b_{1e6};
};

static void register_fakes() {
    EnergyProvider::register_provider("fake_ok", [] { return std::make_unique<FakeProvider>(true); });
    EnergyProvider::register_provider("fake_bad", [] { return std::make_unique<FakeProvider>(false); });
    EnergyProvider::register_provider("fake_hold", [] { return std::make_unique<FakeProvider>(true, "", true, true); });
    EnergyProvider::register_provider("fake_boundary", [] { return std::make_unique<FakeProvider>(true, "", true, false, true); });
    EnergyProvider::register_provider("fake_stall", [] { return std::make_unique<FakeProvider>(true, "", true, false, false, true); });
    EnergyProvider::register_provider("fake_flaky", [] { return std::make_unique<FakeProvider>(true, "", true, false, false, false, true); });
    EnergyProvider::register_provider("fake_grp_a", [] { return std::make_unique<FakeProvider>(true, "g"); });
    EnergyProvider::register_provider("fake_grp_b", [] { return std::make_unique<FakeProvider>(true, "g"); });
    EnergyProvider::register_provider("fake_noinit", [] { return std::make_unique<FakeProvider>(true, "g", false); });
}

static void test_coordinator() {
    CoordinatorConfig cfg;
    cfg.measurement_interval = std::chrono::milliseconds(1000);
    cfg.measurement_buffer_size = 3;
    MeasurementCoordinator good(cfg);
    CHECK(good.add_provider(std::make_unique<FakeProvider>(true)));
    CHECK(good.start_measurements());
    CHECK(!good.get_buffered_readings().empty());  // seed reading precedes the sampler thread
    CHECK(good.interval_ms_min() == 1000 && good.interval_ms_max() == 1000);
    CHECK(good.affinity_cpus() > 0 && good.sampler_affinity_cpus() > 0);
    good.set_measurement_interval_ms(1);
    std::this_thread::sleep_for(std::chrono::milliseconds(50));
    CHECK(good.buffer_wrapped() && good.get_buffered_readings().size() == 3 && good.rejected_readings() == 0);
    CHECK(good.measurement_interval().count() == 1 && good.interval_ms_min() == 1 && good.interval_ms_max() == 1000);
    good.set_measurement_interval_ms(100000);
    CHECK(good.measurement_interval().count() == 60000 && good.interval_ms_max() == 60000);
    good.stop_measurements();

    auto before = good.get_buffered_readings();
    CHECK(good.set_buffer_size(5) && good.get_buffered_readings().size() == 3 && good.buffer_wrapped());
    CHECK(good.set_buffer_size(2));
    auto after = good.get_buffered_readings();
    CHECK(after.size() == 2 && after[0].common_timestamp_ns == before[1].common_timestamp_ns &&
          after[1].common_timestamp_ns == before[2].common_timestamp_ns);
    CHECK(!good.set_buffer_size(0));

    cfg.measurement_interval = std::chrono::milliseconds(1);
    cfg.measurement_buffer_size = 100000;
    MeasurementCoordinator grow(cfg);
    CHECK(grow.add_provider(std::make_unique<FakeProvider>(true)));
    CHECK(grow.start_measurements());
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    grow.stop_measurements();
    auto all = grow.get_buffered_readings();
    CHECK(!grow.buffer_wrapped() && all.size() >= 2);
    CHECK(grow.set_buffer_size(1) && grow.buffer_wrapped());  // a resize that drops readings reports them
    auto kept = grow.get_buffered_readings();
    CHECK(kept.size() == 1 && kept[0].common_timestamp_ns == all.back().common_timestamp_ns);
    for (const auto& x : all) CHECK(!x.power_filtered);  // filtering is off by default

    CoordinatorConfig fcfg = cfg;
    fcfg.enable_real_time_filtering = true;
    MeasurementCoordinator filt(fcfg);
    CHECK(filt.add_provider(std::make_unique<FakeProvider>(true)));
    CHECK(filt.start_measurements());
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    filt.stop_measurements();
    size_t n_filtered = 0;
    bool lagged = false;
    for (const auto& x : filt.get_buffered_readings()) {
        CHECK(x.total_system_power_watts == x.provider_readings[0].average_power_watts);  // primary power stays raw
        if (x.power_filtered) { ++n_filtered; lagged |= x.filtered_system_power_watts < x.total_system_power_watts; }
    }
    CHECK(n_filtered >= 2 && lagged);

    MeasurementCoordinator bad(cfg);
    CHECK(bad.add_provider(std::make_unique<FakeProvider>(true)));
    CHECK(bad.add_provider(std::make_unique<FakeProvider>(false)));
    CHECK(bad.start_measurements());
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    auto r = bad.get_synchronized_reading();
    CHECK(r.providers_failed == 1 && r.total_system_energy_joules >= 0);
    bad.stop_measurements();
    auto counts = bad.provider_counts();
    // A failed provider no longer rejects the reading: the others stay valid in it, the failed one is named and invalid.
    auto partial = bad.get_buffered_readings();
    CHECK(!partial.empty() && bad.rejected_readings() == 0);
    for (const auto& x : partial) {
        CHECK(x.providers_active == 1 && x.providers_failed == 1 && x.provider_readings.size() == 2);
        const auto& f = x.provider_readings[0];  // map order: fake_bad, fake_ok
        const auto& g = x.provider_readings[1];
        CHECK(f.provider_id == "fake_bad" && !f.valid && g.provider_id == "fake_ok" && g.valid);
        CHECK(x.total_system_energy_joules == g.energy_joules);  // totals exclude the failed provider
    }
    CHECK(counts["fake_bad"].rejected > 0 && counts["fake_ok"].rejected == 0);
    CHECK(counts["fake_bad"].lost && counts["fake_bad"].lost_ns > 0 && !counts["fake_ok"].lost && counts["fake_ok"].lost_ns == 0);
}

static void test_power_integrator() {
    PowerIntegrator p(2);
    CHECK(!p.add(0, 10.0, 1000000000ULL, 2) && p.joules(0) == 0);
    CHECK(!p.add(0, 20.0, 2000000000ULL, 2) && p.joules(0) == 15);
    CHECK(p.add(0, std::nullopt, 3000000000ULL, 2) && p.joules(0) == 15);              // held across a failed read
    CHECK(!p.add(0, 0.0, 4000000000ULL, 2) && p.joules(0) == 35 && p.lost_devices() == 0);  // 0 W is valid; gap integrated
    for (uint64_t i = 0; i < 3; ++i) CHECK(p.add(1, std::nullopt, 5000000000ULL + i, 2));
    CHECK(p.lost_devices() == 1);
    CHECK(!p.add(1, 5.0, 6000000000ULL, 2) && p.lost_devices() == 1);                 // lost for good
    p.reset();
    CHECK(p.lost_devices() == 0 && p.joules(0) == 0);
}

static void test_gpu_energy_counter() {
    drivers::GPUEnergyCounter c(100, 1000);  // update period 100 ns, primed at 1000 mJ
    CHECK(c.due(1) && c.joules() == 0);      // the first read is due
    c.add(3500, 1000, 7.0);
    CHECK(c.joules() == 2.5 && !c.due(1099) && c.due(1100));  // within one period the last read answers (held)
    CHECK(c.check().counter_j == 0 && c.check().integral_j == 0 && c.check().span_ns == 0 && c.check().reads == 1);  // spans start at the first read
    c.add(200, 1100, 7.5);                                    // driver counter reset counts from zero
    CHECK(std::fabs(c.joules() - 2.7) < 1e-12);
    CHECK(std::fabs(c.check().counter_j - 0.2) < 1e-12 && c.check().integral_j == 0.5 && c.check().span_ns == 100 && c.check().reads == 2);
    CHECK(std::fabs(c.joules_at(8.0) - 3.2) < 1e-12);  // shared read: last counter value plus the integral since
    CHECK(drivers::GPUEnergyCounter().period_ns() == 0);
}

static void test_signed_domains() {
    EnergyResult s, e;
    s.is_valid = e.is_valid = true;
    e.timestamp_ns = 1000000000ULL;
    s.components = {{"package", 10}, {"dram", 5}, {"core", 3}};
    e.components = {{"package", 12}, {"dram", 4}, {"core", -1}};  // dram went backwards, core read failed
    auto d = energy_utils::calculate_difference(e, s);
    CHECK(d.is_valid && d.component_energy.size() == 3 && d.component_energy["package"] == 2);
    CHECK(d.component_energy["dram"] == -1 && d.component_energy["core"] == -4 && d.negative_components == 2);
}

static bool throws_with(const char* env) {
    setenv("CODEGREEN_PROVIDERS", env, 1);
    try { detect_available_providers(); } catch (const std::runtime_error&) { unsetenv("CODEGREEN_PROVIDERS"); return true; }
    unsetenv("CODEGREEN_PROVIDERS");
    return false;
}

static std::map<std::string, std::unique_ptr<EnergyProvider>> detect_with(const char* env) {
    setenv("CODEGREEN_PROVIDERS", env, 1);
    auto p = detect_available_providers();
    unsetenv("CODEGREEN_PROVIDERS");
    return p;
}

static void test_provider_selection() {
    auto p = detect_with("fake_ok");
    CHECK(p.size() == 1 && p.count("fake_ok"));
    p = detect_with("fake_noinit|fake_grp_b");
    CHECK(p.size() == 1 && p.count("fake_grp_b"));
    p = detect_with("fake_grp_a|fake_grp_b,fake_ok");
    CHECK(p.size() == 2 && p.count("fake_grp_a") && p.count("fake_ok"));
    p = detect_with("fake_grp_a,fake_grp_b");  // same counter_group: the second is a duplicate counter
    CHECK(p.size() == 1 && p.count("fake_grp_a"));
    CHECK(throws_with("no_such_provider"));
    CHECK(throws_with("fake_noinit"));
    CHECK(throws_with(","));
    CHECK(throws_with("fake_ok|"));
    CHECK(throws_with("fake_ok,,fake_grp_a"));
    auto all = detect_available_providers();
    CHECK(all.count("fake_grp_a") && !all.count("fake_grp_b") && !all.count("fake_noinit"));
    // Every provider asked for is accounted for: its outcome, the reason it logged, the provider reading its counter.
    std::vector<ProviderOutcome> out;
    setenv("CODEGREEN_PROVIDERS", "fake_noinit|fake_grp_a|fake_ok,fake_grp_b,fake_hold", 1);
    detect_available_providers(&out);
    auto is = [&](size_t i, const char* name, const char* status, const char* detail) {
        return i < out.size() && out[i].name == name && out[i].status == status && out[i].detail == detail;
    };
    CHECK(out.size() == 5 && is(0, "fake_noinit", "unavailable", "fake: no device") && is(1, "fake_grp_a", "initialized", "") &&
          is(2, "fake_ok", "not_tried", "") && is(3, "fake_grp_b", "counter_already_read", "fake_grp_a") &&
          is(4, "fake_hold", "initialized", "") && out[3].counter_group == "g");
    out.clear();
    setenv("CODEGREEN_PROVIDERS", "fake_noinit,fake_ok", 1);  // a failed item is reported after every item was tried
    bool threw = false;
    try { detect_available_providers(&out); } catch (const std::runtime_error&) { threw = true; }
    CHECK(threw && out.size() == 2 && is(1, "fake_ok", "initialized", ""));
    unsetenv("CODEGREEN_PROVIDERS");
    CHECK(!(all.count("intel_rapl") && all.count("amd_rapl")));
}

static fs::path write_config(const std::string& tag, const std::string& body) {
    auto p = fs::temp_directory_path() / ("nemb_" + tag + "_" + std::to_string(getpid()) + ".json");
    std::ofstream(p) << body;
    return p;
}

// A config file holding `coord` as measurement.nemb.coordinator and `extra` as further members of the measurement.nemb object; it is merged
// over the bundled config, so the tests that read stored markers pick the events probe mode here (the bundled one aggregates).
static fs::path nested_config(const std::string& tag, const std::string& coord, const std::string& extra = "", const std::string& report = "") {
    return write_config(tag, "{\"measurement\": {\"nemb\": {\"probe_mode\": \"events\", \"coordinator\": {" + coord + "}" + (extra.empty() ? "" : ", " + extra) +
                             "}" + (report.empty() ? "" : ", \"report\": {" + report + "}") + "}}\n");
}

static bool load_throws_naming(const fs::path& p) {
    setenv("CODEGREEN_CONFIG", p.c_str(), 1);
    bool named = false;
    try { ConfigLoader::load_config(); } catch (const std::runtime_error& e) { named = std::string(e.what()).find(p.string()) != std::string::npos; }
    unsetenv("CODEGREEN_CONFIG");
    return named;
}

static void test_config_resolution() {
    auto good = write_config("good", "{\"measurement\": {\"nemb\": {\"coordinator\": {\"measurement_interval_ms\": 7, \"max_consecutive_failures\": 9}}}}\n");
    setenv("CODEGREEN_CONFIG", good.c_str(), 1);
    auto cfg = ConfigLoader::load_config();
    CHECK(cfg.path == good.string() && cfg.coordinator.measurement_interval_ms == 7 && cfg.coordinator.max_consecutive_failures == 9);
    unsetenv("CODEGREEN_CONFIG");
    auto bad_value = nested_config("badval", "\"measurement_interval_ms\": \"ten\"");
    auto truncated = write_config("trunc", "{\"measurement\": {\"nemb\": {\"coordinator\": {\"measurement_interval_ms\": 7,\n");
    auto negative = nested_config("neg", "\"max_consecutive_failures\": -1");
    auto flat = write_config("flat", "{\"measurement_interval_ms\": 7}");  // keys outside their nested path are not read
    auto bad_cpu = nested_config("cpu", "\"sampler_cpu\": \"first\"");
    auto bad_edges = nested_config("edges", "", "", "\"validity\": {\"gap_threshold_factor\": 2, \"gap_histogram_edges_factor\": [4, 3]}");
    auto low_edge = nested_config("lowedge", "", "", "\"validity\": {\"gap_threshold_factor\": 2, \"gap_histogram_edges_factor\": [2]}");
    CHECK(load_throws_naming(bad_value) && load_throws_naming(truncated) && load_throws_naming(negative));
    CHECK(load_throws_naming(bad_cpu) && load_throws_naming(bad_edges) && load_throws_naming(low_edge));
    CHECK(ConfigLoader::load_config(flat.string()).coordinator.measurement_interval_ms == 10);
    CHECK(load_throws_naming(fs::temp_directory_path() / "nemb_no_such_config.json"));
    auto found = ConfigLoader::find_config_file();  // the build tree places the bundled config at <libdir>/../config.json
    CHECK(!found.empty() && fs::is_regular_file(found));
    auto bundled = ConfigLoader::load_config(found);
    auto partial = ConfigLoader::load_config(good.string());  // keys missing here come from the bundled config it is merged over
    CHECK(partial.coordinator.measurement_buffer_size == bundled.coordinator.measurement_buffer_size &&
          partial.coordinator.provider_restart_interval == bundled.coordinator.provider_restart_interval &&
          partial.coordinator.real_time_filtering == bundled.coordinator.real_time_filtering && !bundled.coordinator.real_time_filtering);
    CHECK(bundled.probe_mode == "aggregate" && partial.probe_mode == bundled.probe_mode && partial.probe_slope_updates == bundled.probe_slope_updates &&
          partial.calibration_namespace == bundled.calibration_namespace && partial.rapl_superset_zone == bundled.rapl_superset_zone);  // a partial file never swaps in compiled defaults
    CHECK(partial.gap_threshold_factor == bundled.gap_threshold_factor && partial.gap_edges_factor == bundled.gap_edges_factor &&
          partial.coordinator.sampler_cpu == bundled.coordinator.sampler_cpu && partial.session_registry_dir == bundled.session_registry_dir &&
          partial.session_registry_fallback_dir == bundled.session_registry_fallback_dir && bundled.disabled_providers.empty());
    auto nested = nested_config("nested", "\"sampler_cpu\": 3, \"provider_restart_interval\": 7000",
                                "\"providers\": {\"nvidia_gpu\": {\"enabled\": false}, \"amd_rapl\": {\"enabled\": true}, "
                                "\"intel_rapl\": {\"enabled\": true, \"superset_zone\": \"psys\"}}, \"session_registry_dir\": \"/x\"",
                                "\"max_checkpoints\": 11, \"validity\": {\"gap_threshold_factor\": 1.5, \"gap_histogram_edges_factor\": [2.5, 5]}");
    auto n = ConfigLoader::load_config(nested.string());
    CHECK(n.coordinator.sampler_cpu == "3" && n.coordinator.provider_restart_interval == std::chrono::seconds(7) && n.max_checkpoints == 11);
    auto sub_second = nested_config("subsec", "\"provider_restart_interval\": 1500");
    CHECK(ConfigLoader::load_config(sub_second.string()).coordinator.provider_restart_interval == std::chrono::milliseconds(1500));  // milliseconds, never truncated to seconds
    fs::remove(sub_second);
    CHECK(n.disabled_providers == std::set<std::string>{"nvidia_gpu"} && n.rapl_superset_zone == "psys" && n.session_registry_dir == "/x");
    CHECK(n.gap_threshold_factor == 1.5 && n.gap_edges_factor == std::vector<double>({2.5, 5}));
    auto nul = nested_config("null", "\"sampler_cpu\": null");
    CHECK(ConfigLoader::load_config(nul.string()).coordinator.sampler_cpu == "off");
    CHECK(bundled.coordinator.sampler_cpu == "auto");
    auto message = [](const fs::path& p) {  // the error text of loading p, "" when it loads
        try { ConfigLoader::load_config(p.string()); } catch (const std::exception& e) { return std::string(e.what()); }
        return std::string();
    };
    auto removed_cv = nested_config("rmcv", "\"cross_validation\": true");
    auto removed_timing = nested_config("rmtm", "", "\"timing\": {\"precision\": \"high\"}");
    auto removed_acc = nested_config("rmac", "", "\"accuracy\": {}");
    auto renamed = nested_config("rnmw", "", "", "\"validity\": {\"min_window_samples\": 2}");
    auto scalar_provider = nested_config("sprov", "", "\"providers\": {\"intel_rapl\": true}");
    auto float_int = nested_config("fint", "\"measurement_interval_ms\": 10.0");
    auto exp_int = nested_config("eint", "\"max_consecutive_failures\": 1e1");
    auto bad_mech = nested_config("mech", "", "\"session_registry_mechanism\": \"udp\"");
    CHECK(message(removed_cv).find("measurement.nemb.coordinator.cross_validation'") != std::string::npos);
    CHECK(message(removed_timing).find("measurement.nemb.timing'") != std::string::npos);
    CHECK(message(removed_acc).find("measurement.nemb.accuracy'") != std::string::npos);
    CHECK(message(renamed).find("renamed to min_window_updates") != std::string::npos);
    CHECK(message(scalar_provider).find("providers.intel_rapl' must be an object") != std::string::npos);
    CHECK(message(float_int).find("measurement_interval_ms") != std::string::npos && message(exp_int).find("max_consecutive_failures") != std::string::npos);
    auto stale_all = write_config("stale", "{\"developer\": {}, \"paths\": {}, \"performance\": {}, \"security\": {}, "
                                          "\"instrumentation\": {\"checkpoint_strategy\": 1, \"language_specific\": {}, \"track_invocations\": true, \"track_threads\": true}, "
                                          "\"measurement\": {\"nemb\": {\"enabled\": true, \"coordinator\": {\"cross_validation\": true}, \"timing\": {}, \"accuracy\": {}}, "
                                          "\"report\": {\"run_id_bytes\": 8, \"schema_version\": \"1\", \"validity\": {\"min_window_samples\": 2}}}}\n");
    const std::string all_msg = message(stale_all);  // every stale key at once, each with what to do
    CHECK(all_msg.find("coordinator.cross_validation'") != std::string::npos && all_msg.find("nemb.timing'") != std::string::npos &&
          all_msg.find("nemb.accuracy'") != std::string::npos && all_msg.find("min_window_samples': renamed to min_window_updates") != std::string::npos);
    for (const char* key : {"'developer'", "'paths'", "'performance'", "'security'", "instrumentation.checkpoint_strategy'", "instrumentation.language_specific'",
                            "instrumentation.track_invocations'", "instrumentation.track_threads'", "nemb.enabled'", "report.run_id_bytes'", "report.schema_version'"})
        CHECK(all_msg.find(key) != std::string::npos);
    fs::remove(stale_all);
    CHECK(message(bad_mech).find("session_registry_mechanism") != std::string::npos && bundled.session_registry_mechanism == "auto");
    for (const auto& p : {good, bad_value, truncated, negative, flat, bad_cpu, bad_edges, low_edge, nested, nul, removed_cv, removed_timing,
                          removed_acc, renamed, scalar_provider, float_int, exp_int, bad_mech}) fs::remove(p);
}

static void test_meter_sampler() {
    auto cfg = nested_config("meter", "\"measurement_interval_ms\": 1, \"provider_restart_interval\": 1000, \"max_consecutive_failures\": 2",
                             "", "\"max_checkpoints\": 3");
    setenv("CODEGREEN_CONFIG", cfg.c_str(), 1);
    setenv("CODEGREEN_PROVIDERS", "fake_ok", 1);
    {
        EnergyMeter m;
        for (int i = 0; i < 5; ++i) m.mark_checkpoint("cp");
        EnergyMeter::SamplerStats st;
        auto cps = m.get_checkpoint_measurements(&st);
        CHECK(cps.size() == 3 && st.dropped_checkpoints == 2);
        CHECK(st.config_path == cfg.string() && st.marker_reads == "interpolated");
        CHECK(st.interval_ms_min <= st.interval_ms && st.interval_ms <= st.interval_ms_max && st.interval_ms == 1);
        CHECK(st.affinity_cpus > 0 && st.sampler_affinity_cpus > 0);
        CHECK(st.providers.size() == 1 && st.providers[0].name == "fake_ok" && st.providers[0].hardware_type == "cpu" &&
              st.providers[0].energy_source == "counter" && st.providers[0].boundary_source == "counter" &&
              st.providers[0].update_interval_ms == 2.5 &&
              st.providers[0].rejected == 0 && st.providers[0].held == 0 && st.providers[0].boundary_held == 0 &&
              st.failed_reads == 0);
        CHECK(st.providers[0].readings >= 2 && st.providers[0].last_ns >= st.last_ns && st.providers[0].max_stall_ns == 0);
    }
    {   // gap statistics cover the readings bracketing the markers: a stall before the first marker is outside them
        EnergyMeter m;
        EnergyMeter::SamplerStats st;
        const uint64_t stall = 60000000;
        pause_next_read_ms = 60;
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
        m.get_checkpoint_measurements(&st);
        CHECK(st.max_gap_ns >= stall);  // no markers: the whole sampler life
        m.mark_checkpoint("a");
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
        m.mark_checkpoint("b");
        m.get_checkpoint_measurements(&st);
        CHECK(st.last_ns - st.first_ns >= stall && st.max_gap_ns < stall && st.median_gap_ns > 0);
        pause_next_read_ms = 60;
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
        m.mark_checkpoint("c");
        m.get_checkpoint_measurements(&st);
        CHECK(st.max_gap_ns >= stall);  // a stall inside the window counts
    }
    setenv("CODEGREEN_PROVIDERS", "fake_ok,fake_stall", 1);
    {
        EnergyMeter m;
        std::this_thread::sleep_for(std::chrono::milliseconds(30));
        EnergyMeter::SamplerStats st;
        m.get_checkpoint_measurements(&st);
        const auto& s = st.providers[1];  // successful reads of an unchanging energy: counted as a stall, still read
        CHECK(st.providers[0].max_stall_ns == 0 && s.name == "fake_stall" && s.readings >= 10 && s.readings == st.providers[0].readings);
        CHECK(s.max_stall_ns >= 20000000 && s.last_ns >= st.last_ns);
    }
    setenv("CODEGREEN_PROVIDERS", "fake_boundary", 1);
    {
        EnergyMeter m;
        auto d = m.end_session(m.start_session("s"));
        CHECK(d.is_valid && d.energy_joules == 10);  // sessions read get_boundary_reading
        uint64_t outer = m.start_session("outer"), inner = m.start_session("inner");
        CHECK(m.end_session(inner).energy_joules == 0 && m.end_session(outer).energy_joules == 10);  // nested reads are shared
        CHECK(m.read().energy_joules < 1e6);          // one-shot reads and the sampler read get_reading
        EnergyMeter::SamplerStats st;
        for (const auto& c : m.get_checkpoint_measurements(&st)) CHECK(c.cumulative_energy_joules < 1e6);
        CHECK(st.providers[0].energy_source == "integrated_power" && st.providers[0].boundary_source == "counter");
        CHECK(st.providers[0].held == 0 && st.providers[0].boundary_held == 4 && st.providers[0].boundary_held_max_ns == 40);
        const auto& k = st.providers[0].counter_check.at("dev0");
        CHECK(st.providers[0].counter_check.size() == 1 && k.counter_j == 40 && k.integral_j == 9.5 && k.span_ns == 1000 && k.reads == 3);
    }
    setenv("CODEGREEN_PROVIDERS", "fake_ok,fake_bad,fake_hold", 1);
    {
        EnergyMeter m;
        std::this_thread::sleep_for(std::chrono::milliseconds(1500));  // fake_bad fails, is marked failed, restarted
        EnergyMeter::SamplerStats st;
        m.get_checkpoint_measurements(&st);
        CHECK(st.providers.size() == 3 && st.providers[0].name == "fake_bad" && st.providers[1].name == "fake_hold");
        CHECK(st.providers[0].rejected > 0 && st.providers[1].rejected == 0 && st.providers[2].rejected == 0);
        CHECK(st.providers[1].held > 0 && st.failed_reads == st.providers[0].rejected && st.rejected_readings == 0);
        CHECK(st.partial_readings > 0 && st.partial_readings <= st.readings);  // readings are kept with fake_bad invalid in them
        CHECK(st.provider_restarts >= 1 && st.providers[0].readings == 0 && st.providers[1].readings > 0);
        CHECK(st.providers[0].lost_ns > 0 && !st.providers[1].lost && st.providers[1].lost_ns == 0);
    }
    setenv("CODEGREEN_CONFIG", (fs::temp_directory_path() / "nemb_no_such_config.json").c_str(), 1);
    bool threw = false;
    try { EnergyMeter m; } catch (const std::runtime_error&) { threw = true; }
    CHECK(threw);
    unsetenv("CODEGREEN_PROVIDERS");
    unsetenv("CODEGREEN_CONFIG");
    fs::remove(cfg);
}

static void write_file(const fs::path& p, const std::string& s) { std::ofstream(p) << s; }

static void test_rapl_partial_domain() {
    auto root = fs::temp_directory_path() / ("nemb_rapl_" + std::to_string(getpid()));
    for (auto [dir, name] : {std::pair<const char*, const char*>{"intel-rapl:0", "package-0"}, {"intel-rapl:0:0", "core"}, {"intel-rapl:0:1", "dram"}}) {
        fs::create_directories(root / dir);
        write_file(root / dir / "name", std::string(name) + "\n");
        write_file(root / dir / "energy_uj", "1000\n");
        write_file(root / dir / "max_energy_range_uj", "262143328850\n");
    }
    drivers::IntelRAPLProvider rapl(root.string());
    CHECK(rapl.initialize());
    CHECK(rapl.get_reading().energy_joules >= 0);
    write_file(root / "intel-rapl:0:0" / "energy_uj", "garbage\n");  // sub-domain of package: total unaffected
    CHECK(rapl.get_reading().energy_joules >= 0);
    write_file(root / "intel-rapl:0:1" / "energy_uj", "garbage\n");  // dram is summed: the reading is invalid
    CHECK(rapl.get_reading().energy_joules < 0);
    write_file(root / "intel-rapl:0:1" / "energy_uj", "2000\n");
    CHECK(rapl.get_reading().energy_joules >= 0);
    rapl.shutdown();
    fs::remove_all(root);
}

// Energy (J) the provider sums for the writes (zone dir -> energy_uj) on a fake powercap tree of (zone dir, name).
static double rapl_sum(const std::string& tag, const std::vector<std::pair<std::string, std::string>>& zones,
                       const std::map<std::string, uint64_t>& writes) {
    auto root = fs::temp_directory_path() / ("nemb_rule_" + tag + "_" + std::to_string(getpid()));
    for (const auto& [dir, name] : zones) {
        fs::create_directories(root / dir);
        write_file(root / dir / "name", name + "\n");
        write_file(root / dir / "energy_uj", "1000\n");
        write_file(root / dir / "max_energy_range_uj", "262143328850\n");
    }
    drivers::IntelRAPLProvider rapl(root.string());
    CHECK(rapl.initialize());
    double e0 = rapl.get_reading().energy_joules;
    for (const auto& [dir, uj] : writes) write_file(root / dir / "energy_uj", std::to_string(1000 + uj) + "\n");
    double e = rapl.get_reading().energy_joules - e0;
    rapl.shutdown();
    fs::remove_all(root);
    return e;
}

// The zone rule of measurement.nemb.providers.intel_rapl, shared with the Java poller (test_java_runtime_sums_the_
// domains_nemb_sums uses the same trees): every superset (psys) zone when any exists, else every zone plus the
// disjoint (dram) sub-zones; core never. Zones sharing a name (psys, dram of each socket) are each summed.
static void test_rapl_zone_rule() {
    const std::vector<std::pair<std::string, std::string>> pkg = {{"intel-rapl:0", "package-0"}, {"intel-rapl:0:0", "core"},
                                                                  {"intel-rapl:0:1", "dram"}};
    const std::map<std::string, uint64_t> w = {{"intel-rapl:0", 10000000}, {"intel-rapl:0:0", 1000000000}, {"intel-rapl:0:1", 3000000}};
    CHECK(std::fabs(rapl_sum("pkg", pkg, w) - 13) < 1e-9);
    CHECK(std::fabs(rapl_sum("psys", {{"intel-rapl:0", "package-0"}, {"intel-rapl:0:0", "dram"}, {"intel-rapl:1", "psys"},
                                      {"intel-rapl:2", "psys"}},
                             {{"intel-rapl:0", 10000000}, {"intel-rapl:0:0", 3000000}, {"intel-rapl:1", 50000000},
                              {"intel-rapl:2", 7000000}}) - 57) < 1e-9);
    CHECK(std::fabs(rapl_sum("sockets", {{"intel-rapl:0", "package-0"}, {"intel-rapl:0:0", "dram"}, {"intel-rapl:1", "package-1"},
                                         {"intel-rapl:1:0", "dram"}},
                             {{"intel-rapl:0", 10000000}, {"intel-rapl:0:0", 3000000}, {"intel-rapl:1", 20000000},
                              {"intel-rapl:1:0", 4000000}}) - 37) < 1e-9);
    auto cfg = nested_config("rule", "", "\"providers\": {\"intel_rapl\": {\"superset_zone\": \"PSYS\", \"disjoint_subzone\": \"none\"}}");
    setenv("CODEGREEN_CONFIG", cfg.c_str(), 1);
    CHECK(std::fabs(rapl_sum("cfg", pkg, w) - 10) < 1e-9);  // the rule is read from the config file
    unsetenv("CODEGREEN_CONFIG");
    fs::remove(cfg);
}

extern "C" void nemb_mark_checkpoint(const char* n);
extern "C" int nemb_probe();
extern "C" int nemb_get_checkpoints_json(char* b, int m);

static void test_probe() {
    setenv("CODEGREEN_PROVIDERS", "fake_ok,fake_hold", 1);
    CHECK(nemb_probe() == 2);
    char buf[64];
    CHECK(nemb_get_checkpoints_json(buf, sizeof(buf)) == 0);  // no meter was created
    setenv("CODEGREEN_PROVIDERS", "no_such_provider", 1);
    CHECK(nemb_probe() == 0);
    unsetenv("CODEGREEN_PROVIDERS");
}

// Child mode: stdout is closed after (or before) the first marker; the atexit report must
// still arrive through the fd saved at init, or fail loud on stderr.
static int child(const std::string& mode) {
    register_fakes();
    setenv("CODEGREEN_PROVIDERS", "fake_ok", 1);
    if (mode == "forklock") {  // a session that forks without exec; prints the child's pid
        if (!nemb_initialize()) return 2;
        pid_t c = fork();
        if (c == 0) { pause(); _exit(0); }
        std::cout << c << std::endl;
        pause();
        return 0;
    }
    if (mode == "close_before") close(1);
    nemb_mark_checkpoint("enter:main:1");
    std::cout << "workload output" << std::endl;
    if (mode == "close_after") close(1);
    nemb_mark_checkpoint("exit:main:1");
    return 0;
}

static std::string run_child(const std::string& mode) {
    char exe[4096];
    ssize_t n = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    CHECK(n > 0);
    exe[n > 0 ? n : 0] = '\0';
    FILE* p = popen((std::string(exe) + " " + mode + " 2>&1").c_str(), "r");
    std::string out;
    for (char b[4096]; size_t k = fread(b, 1, sizeof(b), p);) out.append(b, k);
    CHECK(pclose(p) == 0);
    return out;
}

static void test_result_fd() {
    auto events = write_config("events", "{\"measurement\": {\"nemb\": {\"probe_mode\": \"events\"}}}");
    setenv("CODEGREEN_CONFIG", events.c_str(), 1);  // per-event markers: the legacy and test mode
    for (const char* mode : {"keep", "close_after"}) {
        auto out = run_child(mode);
        auto s = out.find("--- CODEGREEN_RESULT_START ---"), e = out.find("--- CODEGREEN_RESULT_END ---");
        CHECK(s != std::string::npos && e > s && out.find("\"exit:main:1#inv_1", s) < e);
        CHECK(out.find("\"marker_reads\": \"interpolated\"", s) < e);
        CHECK(out.find("\"providers\": [{\"name\": \"fake_ok\", \"hardware_type\": \"cpu\", \"energy_source\": \"counter\", "
                       "\"boundary_source\": \"counter\"", s) < e);
        CHECK(out.find("\"held\": 0, \"boundary_held\": 0, \"boundary_held_max_ns\": 0, \"readings\": ", s) < e);
        CHECK(out.find("\"max_stall_ns\": 0, \"lost\": false, \"lost_ns\": 0, \"window_updates\": ", s) < e && out.find(", \"domains\": [], \"counter_check\": {}}", s) < e);
        CHECK(out.find("\"gaps_over_threshold\": ", s) < e && out.find("\"gap_hist\": {\"edges_ns\": [", s) < e &&
              out.find("\"registry\": {\"mechanism\": ", s) < e && out.find("\"excluded_domains\": [", s) < e && out.find("\"concurrent_sessions\": [", s) < e && out.find("\"sampler_cpu\": null, \"sampler_thread_check\": \"not_pinned\", \"warnings\": {}", s) < e);
        if (std::string(mode) == "keep") CHECK(out.find("workload output") < s);
    }
    unsetenv("CODEGREEN_CONFIG");
    auto agg = run_child("keep");  // the shipped config aggregates: no marker list, one probe record per frame
    auto as = agg.find("--- CODEGREEN_RESULT_START ---");
    CHECK(as != std::string::npos && agg.find("\"measurements\": []", as) != std::string::npos);
    CHECK(agg.find("\"probe\": {\"mode\": \"aggregate\"", as) != std::string::npos && agg.find("\"name\": \"main:1\"", as) != std::string::npos);
    CHECK(agg.find("\"calls\": 1, \"child_calls\": 0", as) != std::string::npos && agg.find("\"providers\": [\"fake_ok\"]", as) != std::string::npos);
    CHECK(agg.find("\"window\": [{\"checkpoint_id\": \"enter:__probe_window__:w#inv_1_t0\"", as) != std::string::npos && agg.find("\"provider_uj\": {\"fake_ok\": {\"incl\": ", as) != std::string::npos);
    auto out = run_child("close_before");
    CHECK(out.find("NEMB result fd unavailable") != std::string::npos && out.find("CODEGREEN_RESULT_START") == std::string::npos);
}

static EnergyReading er(const char* id, double j, uint64_t t, bool valid = true) {
    EnergyReading r; r.provider_id = id; r.energy_joules = j; r.timestamp_ns = t; r.valid = valid;
    return r;
}

static SynchronizedReading pr2(uint64_t t, EnergyReading a, EnergyReading b) {
    SynchronizedReading r;
    r.common_timestamp_ns = t;
    r.provider_readings = {a, b};
    for (const auto& p : r.provider_readings) if (p.valid) { r.total_system_energy_joules += p.energy_joules; r.providers_active++; }
    r.total_system_power_watts = 1;
    return r;
}

static void test_partial_correlate() {
    // b fails at t=200 and 400: each provider interpolates over its own valid readings, a is untouched by b's failures
    std::vector<SynchronizedReading> R{pr2(100, er("a", 10, 100), er("b", 1, 100)), pr2(200, er("a", 20, 200), er("b", -1, 200, false)),
                                       pr2(300, er("a", 30, 300), er("b", 3, 300)), pr2(400, er("a", 40, 400), er("b", -1, 400, false))};
    auto c = correlate(R, {250, 400, 50});
    CHECK(c[0].clamp == "none" && c[0].provider_j["a"] == 25 && c[0].provider_j["b"] == 2.5 && c[0].provider_clamped.empty());
    CHECK(c[0].cumulative_energy_joules == 27.5);
    CHECK(c[1].provider_j["a"] == 40 && c[1].provider_j["b"] == 3 && c[1].provider_clamped == std::vector<std::string>{"b"});  // after b's last valid reading
    CHECK(c[2].clamp == "before_first" && c[2].provider_clamped.size() == 2);
}

static void test_lost_provider_markers() {
    // b reads until t=300 and is lost after: its frozen value must not be in the total of the markers after the loss only
    std::vector<SynchronizedReading> R{pr2(100, er("a", 10, 100), er("b", 1, 100)), pr2(200, er("a", 20, 200), er("b", 2, 200)),
                                       pr2(300, er("a", 30, 300), er("b", 3, 300)), pr2(400, er("a", 40, 400), er("b", -1, 400, false)),
                                       pr2(500, er("a", 50, 500), er("b", -1, 500, false))};
    auto all = correlate(R, {150, 250, 350, 450}, {"b"});
    for (const auto& c : all) CHECK(c.provider_j.count("b") && c.provider_clamped.empty());  // kept for diagnosis, not in any total, not clamped
    CHECK(all[0].cumulative_energy_joules == 15 && all[1].cumulative_energy_joules == 25 && all[2].cumulative_energy_joules == 35);
    CHECK(all[3].cumulative_energy_joules == 45);                  // every window sums the same domain set
    auto with = correlate(R, {250, 450});
    CHECK(with[0].cumulative_energy_joules == 27.5 && with[1].cumulative_energy_joules == 48);
    CHECK(with[1].provider_clamped == std::vector<std::string>{"b"});  // not lost: b frozen at its last value, flagged
}

static void test_lost_provider_diff() {
    EnergyResult s, e;
    s.is_valid = e.is_valid = true;
    e.timestamp_ns = 1000000000ULL;
    s.provider_energy_joules = {{"cpu", 10}, {"gpu", 100}};
    s.components = {{"package", 10}, {"gpu0", 100}};
    s.domain_provider = {{"package", "cpu"}, {"gpu0", "gpu"}};
    e.provider_energy_joules = {{"cpu", 15}};
    e.components = {{"package", 15}};
    e.domain_provider = {{"package", "cpu"}};
    e.lost_providers = {{"gpu", {"gpu0"}}};
    auto d = energy_utils::calculate_difference(e, s);
    CHECK(d.is_valid && d.energy_joules == 5 && d.component_energy.size() == 1 && d.component_energy["package"] == 5);
    CHECK(d.lost_providers == std::vector<std::string>{"gpu"} && d.lost_domains == std::vector<std::string>{"gpu0"} && d.negative_components == 0);
    CHECK(d.provider_energy.size() == 1 && d.provider_energy["cpu"] == 5);                  // per provider, so a caller can leave one out everywhere
    CHECK(d.provider_domains["cpu"] == std::vector<std::string>{"package"} && d.provider_domains["gpu"] == std::vector<std::string>{"gpu0"});
    auto rev = energy_utils::calculate_difference(s, e);  // lost at the start instead of the end: same verdict, still no zero baseline
    CHECK(rev.lost_providers == std::vector<std::string>{"gpu"} && rev.component_energy.count("gpu0") == 0);
    EnergyResult s2 = s, e2 = s;  // a domain the start read lacks is lost, never measured against a zero start
    e2.timestamp_ns = 1000000000ULL;
    s2.components = {{"package", 10}};
    e2.components = {{"package", 15}, {"gpu0", 100}};
    auto absent = energy_utils::calculate_difference(e2, s2);
    CHECK(absent.component_energy.count("gpu0") == 0 && absent.component_energy["package"] == 5 &&
          absent.lost_domains == std::vector<std::string>{"gpu0"} && absent.negative_components == 0);
}

static void test_version() {
    CHECK(nemb_abi_version() == 5);
    std::string v = nemb_version();
    CHECK(v == std::string(CODEGREEN_VERSION) + "+" + NEMB_BUILD_ID && std::count(v.begin(), v.end(), '.') >= 2);
    CHECK(std::string(NEMB_BUILD_ID).size() == 12 && std::string(NEMB_BUILD_ID).find_first_not_of("0123456789abcdef") == std::string::npos);
}

static std::string registry_tmp(const char* tag) { return (fs::temp_directory_path() / (std::string("nemb_reg_") + tag + "_" + std::to_string(getpid()))).string(); }

// Other measurement sessions may be live on the host (the registry is host-wide), so a check looks only at the processes
// this test started (and itself).
static std::set<int> test_pids;
template <class V> static V ours(V v) {
    v.erase(std::remove_if(v.begin(), v.end(), [](const auto& p) { return !test_pids.count(p.pid); }), v.end());
    return v;
}

static std::string comm_of(pid_t pid) {
    std::ifstream in("/proc/" + std::to_string(pid) + "/comm");
    std::string n;
    std::getline(in, n);
    return n;
}

static uint64_t start_time_of(pid_t pid) {
    std::ifstream in("/proc/" + std::to_string(pid) + "/stat");
    std::string st, tok;
    std::getline(in, st);
    std::istringstream rest(st.substr(st.rfind(')') + 2));
    for (int f = 3; rest >> tok; ++f) if (f == 22) return std::stoull(tok);
    return 0;
}

// A session in a child of its own run (CODEGREEN_RUN_ID `run`) that stays alive until killed.
static pid_t fork_holding(const std::string& dir, const char* name, const char* mechanism = "auto", const char* run = "holder-run") {
    int ready[2];
    CHECK(pipe(ready) == 0);
    test_pids.insert(getpid());
    pid_t pid = fork();
    if (pid > 0) test_pids.insert(pid);
    if (pid == 0) {
        setenv("CODEGREEN_RUN_ID", run, 1);
        utils::SessionRegistry r(dir, "", name, mechanism);
        char c = r.mechanism() == "none" ? 'n' : 'y';
        CHECK(write(ready[1], &c, 1) == 1);
        pause();
        _exit(0);
    }
    char c = 0;
    CHECK(read(ready[0], &c, 1) == 1 && c == 'y');
    close(ready[0]);
    close(ready[1]);
    return pid;
}

static int bind_abstract(const std::string& name) {
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    std::copy(name.begin(), name.end(), addr.sun_path + 1);
    CHECK(bind(fd, reinterpret_cast<sockaddr*>(&addr), static_cast<socklen_t>(offsetof(sockaddr_un, sun_path) + 1 + name.size())) == 0);
    return fd;
}

static void test_registry_mechanism(const char* mech) {
    using utils::SessionRegistry;
    const bool sock = std::string(mech) == "auto" && access("/proc/net/unix", R_OK) == 0;
    std::string dir = registry_tmp(mech), fallback = registry_tmp("private");
    unsetenv("CODEGREEN_RUN_ID");
    test_pids.insert(getpid());
    auto name_of = [&](pid_t pid, const char* given) { return sock ? comm_of(pid) : std::string(given); };
    {
        SessionRegistry a(dir, fallback, "main", mech);
        CHECK(a.mechanism() == (sock ? "abstract_socket" : "flock") && a.shared() && a.dir().empty() == sock && !a.run_id().empty());
        CHECK(getenv("CODEGREEN_RUN_ID") == nullptr);              // in memory only: setenv would race getenv in a multithreaded host
        if (!sock) { struct stat st; CHECK(stat(dir.c_str(), &st) == 0 && (st.st_mode & 07777) == 01777); }  // like /tmp: all users, sticky
        CHECK(ours(a.peers()).empty());                            // this process is not its own peer
        pid_t other = fork_holding(dir, "holder", mech);
        CHECK(ours(SessionRegistry::live(a.mechanism(), {dir, dir}, {}, "")).size() == 2);  // this process and the holder, each once
        auto peers = ours(a.peers());
        CHECK(peers.size() == 1 && peers[0].pid == other && peers[0].name == name_of(other, "holder"));
        SessionRegistry b(dir, fallback, "second", mech);          // registered after the holder: records it; a's run id: not a's peer
        CHECK(b.run_id() == a.run_id() && ours(b.peers()).size() == 1 && ours(b.peers())[0].pid == other);
        kill(other, SIGKILL);
        waitpid(other, nullptr, 0);
        CHECK(ours(SessionRegistry::live(a.mechanism(), {dir}, {}, "")).size() == 2);  // a and b: the killed holder died with its session
        CHECK(ours(a.peers()).size() == 1 && ours(b.peers()).size() == 1);  // both saw the holder: a seen session is kept after it ends
        pid_t sibling = fork_holding(dir, "sibling", mech, a.run_id().c_str());  // same run (a launcher's sessions): not concurrent
        CHECK(ours(a.peers()).size() == 1 && ours(a.peers())[0].pid == other && ours(SessionRegistry::live(a.mechanism(), {dir}, {}, a.run_id())).empty());  // the sibling is never added
        CHECK(ours(SessionRegistry::live(a.mechanism(), {dir}, {}, "other-run")).size() == 3);  // a, b and the sibling
        kill(sibling, SIGKILL);
        waitpid(sibling, nullptr, 0);
        SessionRegistry::live(a.mechanism(), {dir}, {}, "");     // reaps the killed sibling's file (flock)
    }
    if (!sock) CHECK(fs::is_empty(dir));                           // sessions remove their file
    {   // a launcher (ancestor) is not a competing measurement even when its run id differs
        SessionRegistry parent(dir, "", "launcher", mech);
        int p[2];
        CHECK(pipe(p) == 0);
        if (fork() == 0) {
            setenv("CODEGREEN_RUN_ID", "child-run", 1);  // a launcher gives each child its own id
            SessionRegistry child(dir, "", "child", mech);
            char c = child.run_id() != parent.run_id() && ours(child.peers()).empty() ? 'y' : 'n';
            CHECK(write(p[1], &c, 1) == 1);
            _exit(0);
        }
        char c = 0;
        CHECK(read(p[0], &c, 1) == 1 && c == 'y');
        wait(nullptr);
        close(p[0]);
        close(p[1]);
    }
    if (sock) {   // pid + start time: a record whose pid now belongs to a different process (reuse) is dropped
        SessionRegistry a(dir, fallback, "main", mech);
        pid_t good = fork();
        if (good == 0) { pause(); _exit(0); }
        pid_t stale = fork();
        if (stale == 0) { pause(); _exit(0); }
        test_pids.insert(good);
        test_pids.insert(stale);
        int g = bind_abstract("codegreen-session/forged-a/" + std::to_string(good) + "/" + std::to_string(start_time_of(good)) + "/0");
        int d = bind_abstract("codegreen-session/forged-b/" + std::to_string(stale) + "/" + std::to_string(start_time_of(stale) + 1) + "/0");
        auto peers = ours(a.peers());
        CHECK(peers.size() == 1 && peers[0].pid == good);
        close(g);
        close(d);
        kill(good, SIGKILL);
        kill(stale, SIGKILL);
        waitpid(good, nullptr, 0);
        waitpid(stale, nullptr, 0);
    }
    {   // none: the config opts out; flock falls back to a private directory, and to none when no directory is usable
        SessionRegistry off(dir, fallback, "x", "none");
        CHECK(off.mechanism() == "none" && !off.shared() && off.peers().empty());
        SessionRegistry f("/proc/nemb_no_such_dir", fallback, "x", "flock");
        struct stat st;
        CHECK(f.mechanism() == "flock" && f.dir() == fallback && !f.shared() && stat(fallback.c_str(), &st) == 0 && (st.st_mode & 07777) == 0700);
        unsetenv("NEMB_UNSET_VAR");
        SessionRegistry none("${NEMB_UNSET_VAR}/a", "${NEMB_UNSET_VAR}/b", "x", "flock");
        CHECK(none.mechanism() == "none" && none.dir().empty() && none.peers().empty());
        fs::create_directories(dir);
        setenv("NEMB_REG_VAR", dir.c_str(), 1);
        SessionRegistry expanded("${NEMB_REG_VAR}/sub", "", "x", "flock");
        CHECK(expanded.dir() == dir + "/sub" && expanded.shared());
        unsetenv("NEMB_REG_VAR");
        fs::create_directories(dir);
        mkdir((dir + "/loose").c_str(), 0777);                     // a shared directory without the sticky bit is not trusted
        chmod((dir + "/loose").c_str(), 0777);
        SessionRegistry loose(dir + "/loose", "", "x", "flock");
        CHECK(loose.mechanism() == "none");
        mkdir((dir + "/open").c_str(), 0755);                      // the fallback must be private: 0755 is refused
        chmod((dir + "/open").c_str(), 0755);
        SessionRegistry open_fb("", dir + "/open", "x", "flock");
        CHECK(open_fb.mechanism() == "none");
    }
    fs::remove_all(dir);
    fs::remove_all(fallback);
    unsetenv("CODEGREEN_RUN_ID");
}

static void test_registry() {
    test_registry_mechanism("auto");
    test_registry_mechanism("flock");
    bool threw = false;
    setenv("CODEGREEN_RUN_ID", "bad/run", 1);
    try { utils::SessionRegistry r("", "", "x"); } catch (const std::invalid_argument&) { threw = true; }
    CHECK(threw);
    unsetenv("CODEGREEN_RUN_ID");
}

// A session whose process forks without exec: the child must not keep the parent's registration alive after the parent dies.
static void test_registry_fork_inheritance() {
    char exe[4096];
    ssize_t n = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    CHECK(n > 0);
    exe[n > 0 ? n : 0] = '\0';
    utils::SessionRegistry watcher("", "", "watcher");
    int out[2];
    CHECK(pipe(out) == 0);
    test_pids.insert(getpid());
    pid_t session = fork();
    if (session > 0) test_pids.insert(session);
    if (session == 0) {
        unsetenv("CODEGREEN_RUN_ID");
        dup2(out[1], 1);
        execl(exe, exe, "forklock", static_cast<char*>(nullptr));
        _exit(127);
    }
    close(out[1]);
    char line[64] = {0};
    CHECK(read(out[0], line, sizeof(line) - 1) > 0);
    close(out[0]);
    pid_t grandchild = std::atoi(line);
    CHECK(grandchild > 0 && kill(grandchild, 0) == 0);
    auto peers = ours(watcher.peers());
    CHECK(peers.size() == 1 && peers[0].pid == session);
    kill(session, SIGKILL);
    waitpid(session, nullptr, 0);
    CHECK(kill(grandchild, 0) == 0);                               // the forked child outlives its parent
    CHECK(ours(utils::SessionRegistry::live(watcher.mechanism(), {}, {}, "")).size() == 1);  // only the watcher: the dead session is not kept alive
    kill(grandchild, SIGKILL);
}

static void test_sampler_cpu() {
    cpu_set_t allowed;
    CPU_ZERO(&allowed);
    CHECK(sched_getaffinity(getpid(), sizeof(allowed), &allowed) == 0);
    std::vector<int> cpus;
    for (int c = 0; c < CPU_SETSIZE; ++c) if (CPU_ISSET(c, &allowed)) cpus.push_back(c);
    if (cpus.size() < 2) { std::cerr << "SKIP sampler_cpu: one CPU\n"; return; }
    unsetenv("CODEGREEN_WORKLOAD_CPUS");
    unsetenv("CODEGREEN_SAMPLER_CPU");
    CHECK(resolve_sampler_cpu("off") == -1 && resolve_sampler_cpu("auto") == -1);  // no launcher mask: nothing to stay out of
    setenv("CODEGREEN_SAMPLER_CPU", std::to_string(cpus[1]).c_str(), 1);      // a launcher's choice wins over the config
    CHECK(resolve_sampler_cpu("auto") == cpus[1] && resolve_sampler_cpu("off") == cpus[1] && resolve_sampler_cpu(std::to_string(cpus[0])) == cpus[1]);
    std::string shares;
    setenv("CODEGREEN_SAMPLER_CPU", "off", 1);                                // env "off": no pin, not a degradation
    CHECK(resolve_sampler_cpu("auto", &shares) == -1 && shares.empty());
    setenv("CODEGREEN_SAMPLER_CPU", "100000", 1);                             // a CPU an inner taskset removed: unpinned and reported, never fatal
    CHECK(resolve_sampler_cpu("auto", &shares) == -1 && shares.find("CODEGREEN_SAMPLER_CPU") == std::string::npos && !shares.empty());
    setenv("CODEGREEN_SAMPLER_CPU", "x", 1);
    bool env_threw = false;
    try { resolve_sampler_cpu("auto"); } catch (const std::runtime_error& e) { env_threw = std::string(e.what()).find("CODEGREEN_SAMPLER_CPU") != std::string::npos; }
    CHECK(env_threw);
    unsetenv("CODEGREEN_SAMPLER_CPU");
    CHECK(resolve_sampler_cpu(std::to_string(cpus[1])) == cpus[1]);
    shares.clear();
    CHECK(resolve_sampler_cpu("100000", &shares) == -1 && !shares.empty());   // config number outside the allowed set: same degrade
    bool threw = false;
    try { resolve_sampler_cpu("first"); } catch (const std::runtime_error&) { threw = true; }
    CHECK(threw);                                                             // a malformed value is a bug, not a degradation
    setenv("CODEGREEN_WORKLOAD_CPUS", std::to_string(cpus[0]).c_str(), 1);
    CHECK(resolve_sampler_cpu("auto") == cpus[1]);                 // first allowed CPU outside the workload's
    setenv("CODEGREEN_WORKLOAD_CPUS", (std::to_string(cpus[0]) + "-" + std::to_string(cpus[0] + 1)).c_str(), 1);
    CHECK(resolve_sampler_cpu("auto") != cpus[0] && resolve_sampler_cpu("auto") != cpus[0] + 1);
    std::string all;
    for (int c : cpus) all += (all.empty() ? "" : ",") + std::to_string(c);
    setenv("CODEGREEN_WORKLOAD_CPUS", all.c_str(), 1);
    shares.clear();
    CHECK(resolve_sampler_cpu("auto", &shares) == -1 && shares.find("every allowed CPU") != std::string::npos);  // every CPU is the workload's
    setenv("CODEGREEN_WORKLOAD_CPUS", "0-x", 1);
    threw = false;
    try { resolve_sampler_cpu("auto"); } catch (const std::runtime_error&) { threw = true; }
    CHECK(threw);
    setenv("CODEGREEN_WORKLOAD_CPUS", std::to_string(cpus[0]).c_str(), 1);
    CoordinatorConfig cfg;
    cfg.sampler_cpu = "auto";
    cfg.measurement_interval = std::chrono::milliseconds(5);
    MeasurementCoordinator pinned(cfg);
    CHECK(pinned.add_provider(std::make_unique<FakeProvider>(true)) && pinned.start_measurements());
    // the calling thread is narrowed to the workload CPUs: workload threads never share the sampler CPU
    CHECK(pinned.sampler_cpu() == cpus[1] && pinned.sampler_affinity_cpus() == 1 && pinned.affinity_cpus() == 1);
    cpu_set_t now;
    CHECK(sched_getaffinity(0, sizeof(now), &now) == 0 && CPU_COUNT(&now) == 1 && CPU_ISSET(cpus[0], &now));
    std::thread worker([&] { cpu_set_t w; sched_getaffinity(0, sizeof(w), &w); CHECK(!CPU_ISSET(cpus[1], &w)); });  // inherits the narrowed mask
    worker.join();
    cpu_set_t sampler_mask;  // the sampler's tid is exported so a caller moving the other threads can leave it out
    CHECK(pinned.sampler_tid() > 0 && pinned.sampler_tid() != syscall(SYS_gettid) && sched_getaffinity(pinned.sampler_tid(), sizeof(sampler_mask), &sampler_mask) == 0 &&
          CPU_COUNT(&sampler_mask) == 1 && CPU_ISSET(cpus[1], &sampler_mask));
    CHECK(pinned.sampler_cpu_report().thread_check == "ok" && pinned.sampler_cpu_report().warnings.empty());
    {   // a thread re-pinning itself onto the sampler CPU is reported at report time
        std::atomic<int> state{0};
        std::thread repinner([&] {
            cpu_set_t one;
            CPU_ZERO(&one);
            CPU_SET(cpus[1], &one);
            CHECK(sched_setaffinity(0, sizeof(one), &one) == 0);
            state = 1;
            while (state != 2) std::this_thread::yield();
        });
        while (state != 1) std::this_thread::yield();
        auto report = pinned.sampler_cpu_report();
        CHECK(report.thread_check == "shared" && report.warnings.count("SAMPLER_SHARES_WORKLOAD_CPUS"));
        state = 2;
        repinner.join();
    }
    pinned.stop_measurements();
    CHECK(sched_setaffinity(0, sizeof(allowed), &allowed) == 0);   // restore for the rest of the tests
    {   // a thread that exists before the sampler starts is narrowed too (a JVM's GC/JIT threads, a pool)
        std::atomic<int> state{0};
        std::atomic<int> tid{0};
        std::thread early([&] {
            tid = static_cast<int>(syscall(SYS_gettid));
            state = 1;
            while (state != 2) std::this_thread::yield();
        });
        while (state != 1) std::this_thread::yield();
        MeasurementCoordinator narrowed(cfg);
        CHECK(narrowed.add_provider(std::make_unique<FakeProvider>(true)) && narrowed.start_measurements());
        cpu_set_t early_mask;
        CHECK(sched_getaffinity(tid, sizeof(early_mask), &early_mask) == 0 && CPU_COUNT(&early_mask) == 1 && CPU_ISSET(cpus[0], &early_mask));
        CHECK(narrowed.sampler_cpu_report().thread_check == "ok");
        narrowed.stop_measurements();
        state = 2;
        early.join();
        CHECK(sched_setaffinity(0, sizeof(allowed), &allowed) == 0);
    }
    setenv("CODEGREEN_WORKLOAD_CPUS", std::to_string(cpus[1]).c_str(), 1);
    setenv("CODEGREEN_SAMPLER_CPU", std::to_string(cpus[1]).c_str(), 1);
    {   // workload CPUs minus the sampler's is empty: the sampler runs unpinned on the workload's CPU, reported
        MeasurementCoordinator clash(cfg);
        CHECK(clash.add_provider(std::make_unique<FakeProvider>(true)) && clash.start_measurements());
        CHECK(clash.sampler_cpu() == -1 && clash.sampler_warnings().count("SAMPLER_SHARES_WORKLOAD_CPUS"));
        CHECK(sched_getaffinity(0, sizeof(now), &now) == 0 && CPU_COUNT(&now) == 1 && CPU_ISSET(cpus[1], &now));
        clash.stop_measurements();
    }
    CHECK(sched_setaffinity(0, sizeof(allowed), &allowed) == 0);
    setenv("CODEGREEN_WORKLOAD_CPUS", "1000", 1);  // none of the workload's CPUs is allowed (an inner taskset): nothing to narrow to, still starts
    unsetenv("CODEGREEN_SAMPLER_CPU");
    {
        MeasurementCoordinator outside(cfg);
        CHECK(outside.add_provider(std::make_unique<FakeProvider>(true)) && outside.start_measurements());
        CHECK(outside.sampler_warnings().count("WORKLOAD_CPUS_OUTSIDE_MASK") && !outside.sampler_warnings().count("SAMPLER_SHARES_WORKLOAD_CPUS") && sched_getaffinity(0, sizeof(now), &now) == 0 && CPU_COUNT(&now) == (int)cpus.size());
        outside.stop_measurements();
    }
    CHECK(sched_setaffinity(0, sizeof(allowed), &allowed) == 0);
    setenv("CODEGREEN_SAMPLER_CPU", "off", 1);
    setenv("CODEGREEN_WORKLOAD_CPUS", std::to_string(cpus[0]).c_str(), 1);
    {   // env off: no pin and no warning, the calling thread is still narrowed to the workload CPUs
        MeasurementCoordinator off(cfg);
        CHECK(off.add_provider(std::make_unique<FakeProvider>(true)) && off.start_measurements());
        CHECK(off.sampler_cpu() == -1 && off.sampler_warnings().empty() && off.sampler_cpu_report().thread_check == "not_pinned");
        CHECK(sched_getaffinity(0, sizeof(now), &now) == 0 && CPU_COUNT(&now) == 1 && CPU_ISSET(cpus[0], &now));
        off.stop_measurements();
    }
    CHECK(sched_setaffinity(0, sizeof(allowed), &allowed) == 0);
    unsetenv("CODEGREEN_SAMPLER_CPU");
    unsetenv("CODEGREEN_WORKLOAD_CPUS");
}

static void test_disabled_and_processes() {
    std::vector<ProviderOutcome> out;
    auto all = detect_available_providers(&out, {"fake_ok", "fake_grp_a"});
    CHECK(!all.count("fake_ok") && !all.count("fake_grp_a") && all.count("fake_hold"));
    bool disabled = false;
    for (const auto& o : out) disabled |= o.name == "fake_ok" && o.status == "disabled";
    CHECK(disabled);
    setenv("CODEGREEN_PROVIDERS", "fake_ok,fake_hold", 1);
    bool threw = false;
    try { detect_available_providers(nullptr, {"fake_ok"}); } catch (const std::runtime_error& e) { threw = std::string(e.what()).find("disabled") != std::string::npos; }
    CHECK(threw);
    unsetenv("CODEGREEN_PROVIDERS");

    EnergyProvider::register_process_source("fake_gpu", [] { return EnergyProvider::DeviceProcesses{{"fakegpu0", {30, 10, 20}}, {"fakegpu1", {}}}; });
    EnergyProvider::register_process_source("fake_gpu_down", []() -> EnergyProvider::DeviceProcesses { throw std::runtime_error("no driver"); });
    char buf[8192];
    int n = nemb_gpu_processes_json(buf, sizeof(buf));
    std::string j(buf, n > 0 ? n : 0);
    CHECK(n > 0 && j.find("\"fakegpu0\": [10, 20, 30]") != std::string::npos && j.find("\"fakegpu1\": []") != std::string::npos);
    CHECK(j.find("\"fake_gpu_down\": \"no driver\"") != std::string::npos);  // an unreadable source is reported, not skipped
    char tiny[8];
    CHECK(nemb_gpu_processes_json(tiny, sizeof(tiny)) < 0);
}

static void test_gaps_and_concurrency() {
    std::string dir = registry_tmp("meter");
    auto cfg = nested_config("gaps", "\"measurement_interval_ms\": 1, \"max_consecutive_failures\": 100",
                             "\"session_registry_mechanism\": \"flock\", \"session_registry_dir\": \"" + dir + "\"");
    setenv("CODEGREEN_CONFIG", cfg.c_str(), 1);
    setenv("CODEGREEN_PROVIDERS", "fake_ok", 1);
    unsetenv("CODEGREEN_RUN_ID");
    {
        EnergyMeter m;
        EnergyMeter::SamplerStats st;
        m.mark_checkpoint("a");
        pause_next_read_ms = 60;
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
        m.mark_checkpoint("b");
        m.get_checkpoint_measurements(&st);
        CHECK(st.gap_threshold_ns == 2000000 && st.gap_edges_ns == std::vector<uint64_t>({4000000, 8000000, 16000000}));
        CHECK(st.gaps_over_threshold >= 1 && st.gap_counts.size() == 4 && st.gap_counts.back() >= 1 && st.max_gap_ns >= 60000000);
        uint64_t sum = 0;
        for (auto c : st.gap_counts) sum += c;
        CHECK(sum == st.gaps_over_threshold && st.gap_indices.size() == st.gaps_over_threshold);
        CHECK(std::is_sorted(st.gap_indices.begin(), st.gap_indices.end()) && st.gap_indices.back() < st.readings);
        CHECK(st.registry_mechanism == "flock" && st.registry_dir == dir && st.registry_shared && st.concurrent_sessions.empty() && st.sampler_cpu == -1 && st.warnings.empty() && st.sampler_thread_check == "not_pinned");  // flock in the test's own directory: nothing else is in it
        CHECK(st.excluded_domains.empty() && st.own_cpu_ns > 0 && st.own_cpu_ns < 100000000);  // the sampler threads' own CPU, less than the 100 ms the run lasted
        pid_t other = fork_holding(dir, "holder", "flock");
        m.get_checkpoint_measurements(&st);
        CHECK(st.concurrent_sessions.size() == 1 && st.concurrent_sessions[0].pid == other && st.concurrent_sessions[0].name == "holder");
        kill(other, SIGKILL);
        waitpid(other, nullptr, 0);
    }
    for (const char* mechanism : {"flock", "auto"}) {  // a session that starts and ends inside this one's window is seen by the periodic rescan
        auto poll = nested_config(std::string("poll_") + mechanism, "\"measurement_interval_ms\": 5",
                                  std::string("\"session_registry_mechanism\": \"") + mechanism + "\", \"session_registry_dir\": \"" + dir + "\", \"session_registry_poll_ms\": 20");
        setenv("CODEGREEN_CONFIG", poll.c_str(), 1);
        {
            EnergyMeter m;
            pid_t other = fork_holding(dir, "short", mechanism);
            std::this_thread::sleep_for(std::chrono::milliseconds(150));
            kill(other, SIGKILL);
            waitpid(other, nullptr, 0);
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
            EnergyMeter::SamplerStats st;
            m.get_checkpoint_measurements(&st);
            bool seen = false;
            for (const auto& c : st.concurrent_sessions) seen |= c.pid == other;
            CHECK(seen);
        }
        fs::remove(poll);
        setenv("CODEGREEN_CONFIG", cfg.c_str(), 1);
    }
    {   // the run id lives in memory: the library never writes the environment, and CODEGREEN_RUN_ID is honoured when set
        unsetenv("CODEGREEN_RUN_ID");
        EnergyMeter m;
        CHECK(getenv("CODEGREEN_RUN_ID") == nullptr && m.run_id().size() == 16);
        setenv("CODEGREEN_RUN_ID", "fixed-id", 1);
        EnergyMeter named;
        CHECK(named.run_id() == "fixed-id");
        unsetenv("CODEGREEN_RUN_ID");
    }
    {   // each provider reports the window in its own resolutions: an update interval of 50 ms against a 1 ms sampler
        EnergyMeter m;
        m.mark_checkpoint("a");
        std::this_thread::sleep_for(std::chrono::milliseconds(200));
        m.mark_checkpoint("b");
        EnergyMeter::SamplerStats st;
        m.get_checkpoint_measurements(&st);
        CHECK(st.providers.size() == 1);
        const double expect = 200.0 / std::max<double>(1.0, st.providers[0].update_interval_ms);
        CHECK(st.providers[0].window_updates > 0.8 * expect && st.providers[0].window_updates < 1.5 * expect);
    }
    {   // a meter that starts while another process's session is live records it
        unsetenv("CODEGREEN_RUN_ID");
        pid_t other = fork_holding(dir, "holder", "flock");
        EnergyMeter m;
        EnergyMeter::SamplerStats st;
        m.get_checkpoint_measurements(&st);
        CHECK(st.concurrent_sessions.size() == 1 && st.concurrent_sessions[0].pid == other);
        kill(other, SIGKILL);
        waitpid(other, nullptr, 0);
    }
    {   // a session of the same run (CODEGREEN_RUN_ID) is not concurrent
        unsetenv("CODEGREEN_RUN_ID");
        setenv("CODEGREEN_RUN_ID", "one-run", 1);
        pid_t other = fork_holding(dir, "sibling", "flock", "one-run");
        EnergyMeter m;
        EnergyMeter::SamplerStats st;
        m.get_checkpoint_measurements(&st);
        CHECK(st.concurrent_sessions.empty());
        kill(other, SIGKILL);
        waitpid(other, nullptr, 0);
        unsetenv("CODEGREEN_RUN_ID");
    }
    {   // gaps are judged per provider: a provider that missed readings has a gap although the sampler never stalled
        setenv("CODEGREEN_PROVIDERS", "fake_ok,fake_flaky", 1);
        flaky_calls = 0;
        flaky_from = 12;
        flaky_to = 12 + 20;
        EnergyMeter m;
        m.mark_checkpoint("a");
        std::this_thread::sleep_for(std::chrono::milliseconds(120));
        m.mark_checkpoint("b");
        EnergyMeter::SamplerStats st;
        auto cps = m.get_checkpoint_measurements(&st);
        CHECK(st.max_gap_ns < 20000000);                           // the sampler itself kept its cadence
        CHECK(st.gaps_over_threshold >= 1 && !st.gap_indices.empty() && st.partial_readings >= 20);
        uint64_t sum = 0;
        for (auto c : st.gap_counts) sum += c;
        CHECK(sum == st.gaps_over_threshold && st.gap_indices.size() > st.gaps_over_threshold);  // an index per reading across the hole
        CHECK(cps.size() == 2 && cps[0].provider_clamped.empty() && cps[1].provider_clamped.empty());
        unsetenv("CODEGREEN_RUN_ID");
    }
    unsetenv("CODEGREEN_PROVIDERS");
    unsetenv("CODEGREEN_CONFIG");
    fs::remove(cfg);
    fs::remove_all(dir);
}

int main(int argc, char** argv) {
    if (argc > 1) return child(argv[1]);
    register_fakes();
    test_correlate();
    test_coordinator();
    test_power_integrator();
    test_gpu_energy_counter();
    test_signed_domains();
    test_lost_provider_diff();
    test_partial_correlate();
    test_lost_provider_markers();
    test_version();
    test_registry();
    test_registry_fork_inheritance();
    test_sampler_cpu();
    test_disabled_and_processes();
    test_provider_selection();
    test_config_resolution();
    test_meter_sampler();
    test_gaps_and_concurrency();
    test_rapl_partial_domain();
    test_rapl_zone_rule();
    test_probe();
    test_result_fd();
    std::cout << (failures ? "FAILED " : "PASSED ") << failures << " failure(s)\n";
    return failures ? 1 : 0;
}
