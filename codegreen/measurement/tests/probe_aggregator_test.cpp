// Hardware-free test of nemb::probe: a controlled clock and a constant-power energy series.
#include <cstdint>
#include <atomic>
#include <chrono>
#include <cmath>
#include <iostream>
#include <thread>
#include <vector>

#include "nemb/utils/probe_aggregator.hpp"

using namespace codegreen::nemb::probe;

static int failures = 0;
#define CHECK(c) do { if (!(c)) { std::cerr << "FAIL " << __LINE__ << ": " #c "\n"; ++failures; } } while (0)

static std::atomic<uint64_t> now{0};
static const Record* find(const std::vector<Record>& rs, const std::string& n, int64_t tid = -1) {
    for (auto& r : rs) if (r.name == n && (tid < 0 || r.os_tid == tid)) return &r;
    return nullptr;
}

using Readings = std::vector<std::pair<std::string, double>>;

static double at1(const EnergyKnots& k, uint64_t t, size_t p = 0) { std::vector<double> e; k.at(t, e); return e[p]; }

static void test_knots() {
    EnergyKnots k({"a", "b"}, 2);
    CHECK(at1(k, 100) == 0.0);
    for (uint64_t i = 1; i <= 5; ++i) k.publish(i * 1000, {{"a", i * 2e-6 * 1000}, {"b", i * 1e-6 * 1000}});  // a: rho = 2e-6 J/ns, b: 1e-6
    CHECK(std::fabs(at1(k, 5000) - 10e-3) < 1e-12 && std::fabs(at1(k, 5000, 1) - 5e-3) < 1e-12);
    CHECK(std::fabs(at1(k, 5500) - 11e-3) < 1e-9 && std::fabs(at1(k, 5500, 1) - 5.5e-3) < 1e-9);
    CHECK(std::fabs(at1(k, 9000) - 12e-3) < 1e-9);  // clamped to one reading period
    CHECK(std::fabs(at1(k, 1) - 8e-3) < 1e-9);
    k.publish(6000, {{"a", 12e-3}, {"nope", 1.0}});  // b absent: keeps its last value, an unknown id is ignored
    CHECK(std::fabs(at1(k, 6000, 1) - 5e-3) < 1e-9);
}

// Two providers advancing at 3 W (a) and 1 W (b); the clock is the test's.
static void test_single_thread() {
    EnergyKnots k({"a", "b"}, 2);
    for (uint64_t i = 0; i <= 2; ++i) k.publish(i * 100000, {{"a", i * 100000 * 3e-9}, {"b", i * 100000 * 1e-9}});
    Aggregator a([] { return now.load() + 100000; }, k, "codegreen.calibration");
    now = 10000; CHECK(a.mark("enter:f:1"));
    now = 20000; CHECK(a.mark("enter:g:2"));
    now = 30000; a.mark("exit:g:2");
    now = 40000; a.mark("enter:f:1");  // recursion
    now = 50000; a.mark("exit:f:1");
    now = 60000; a.mark("exit:f:1");
    now = 70000; CHECK(!a.mark("enter:codegreen.calibration.x:3"));
    for (auto t0 = std::chrono::steady_clock::now(); std::chrono::steady_clock::now() - t0 < std::chrono::milliseconds(20);) {}  // CPU the calibrating thread spends between its markers
    now = 71000; CHECK(!a.mark("exit:codegreen.calibration.x:3"));
    CHECK(a.calibration_cpu_ns() >= 10000000 && a.calibration_cpu_ns() < 2000000000);
    a.mark("branch:x:9");
    auto rs = a.collect();
    auto* f = find(rs, "f:1");
    auto* g = find(rs, "g:2");
    CHECK(f && g && a.providers().size() == 2);
    CHECK(f->calls == 2 && f->child_calls == 2 && g->calls == 1);
    CHECK(f->incl_wall_ns == 50000);  // recursion adds the outer window only
    CHECK(f->excl_wall_ns == 40000 && g->excl_wall_ns == 10000 && g->incl_wall_ns == 10000);
    CHECK(std::fabs(f->incl_uj[0] - 150.0) < 1e-6 && std::fabs(f->incl_uj[1] - 50.0) < 1e-6);  // per provider
    CHECK(std::fabs(g->excl_uj[0] - 30.0) < 1e-6 && std::fabs(g->excl_uj[1] - 10.0) < 1e-6);
    CHECK(find(rs, "codegreen.calibration.x:3") != nullptr);
    auto w = a.window();
    CHECK(w.any && w.first_ns == 110000 && w.last_ns == 160000);
    CHECK(a.peak_threads() == 1);
    CHECK(f->root_thread && f->os_tid > 0 && f->cpu_unresolved_calls <= f->calls);
}

static void test_threads() {
    EnergyKnots k({"a"}, 2);
    k.publish(0, {{"a", 0.0}});
    Aggregator a([] { return now.fetch_add(10) + 10; }, k, "ns");
    std::vector<std::thread> ts;
    for (int i = 0; i < 4; ++i) ts.emplace_back([&] { for (int j = 0; j < 1000; ++j) { a.mark("enter:w:1"); a.mark("exit:w:1"); } });
    for (auto& t : ts) t.join();
    auto rs = a.collect();
    uint64_t calls = 0;
    for (auto& r : rs) { CHECK(r.name == "w:1"); calls += r.calls; }
    CHECK(rs.size() == 4 && calls == 4000);
}

int main() {
    test_knots();
    test_single_thread();
    test_threads();
    std::cout << (failures ? "FAILED " : "PASSED ") << failures << " failure(s)\n";
    return failures ? 1 : 0;
}
