#include "nemb/utils/probe_aggregator.hpp"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <ctime>
#include <thread>

#if defined(__linux__) || defined(__APPLE__)
#include <pthread.h>
#include <sys/syscall.h>
#include <unistd.h>
#define NEMB_PROBE_POSIX 1
#endif

namespace codegreen::nemb::probe {

namespace {

int64_t clock_ns(int id) {
#ifdef NEMB_PROBE_POSIX
    timespec ts;
    return clock_gettime(static_cast<clockid_t>(id), &ts) == 0 ? static_cast<int64_t>(ts.tv_sec) * 1000000000 + ts.tv_nsec : -1;
#else
    (void)id;
    return -1;
#endif
}

#ifdef NEMB_PROBE_POSIX
const int THREAD_CLOCK = CLOCK_THREAD_CPUTIME_ID, PROCESS_CLOCK = CLOCK_PROCESS_CPUTIME_ID;
#else
const int THREAD_CLOCK = 0, PROCESS_CLOCK = 0;
#endif

int64_t os_tid() {
#if defined(__linux__)
    return syscall(SYS_gettid);
#elif defined(__APPLE__)
    uint64_t t = 0;
    pthread_threadid_np(nullptr, &t);
    return static_cast<int64_t>(t);
#else
    return static_cast<int64_t>(std::hash<std::thread::id>()(std::this_thread::get_id()));
#endif
}

int64_t os_pid() {
#ifdef NEMB_PROBE_POSIX
    return getpid();
#else
    return 0;
#endif
}

std::string thread_name() {
#ifdef NEMB_PROBE_POSIX
    char buf[64] = {0};
    return pthread_getname_np(pthread_self(), buf, sizeof(buf)) == 0 ? buf : "";
#else
    return "";
#endif
}

uint64_t fnv1a(std::string_view s) {
    uint64_t h = 1469598103934665603ULL;
    for (unsigned char c : s) h = (h ^ c) * 1099511628211ULL;
    return h;
}

uint64_t bits(double v) { uint64_t b; std::memcpy(&b, &v, sizeof b); return b; }
double unbits(uint64_t b) { double v; std::memcpy(&v, &b, sizeof v); return v; }

std::atomic<uint64_t> generations{0};

struct Slot { uint64_t gen{0}; void* state{nullptr}; };
thread_local Slot tls;

}  // namespace

EnergyKnots::EnergyKnots(std::vector<std::string> providers, unsigned slope_updates)
    : names_(std::move(providers)), ring_t_(slope_updates + 1), ring_e_((slope_updates + 1) * names_.size()), cur_(names_.size()),
      e_bits_(new std::atomic<uint64_t>[names_.size()]()), rho_bits_(new std::atomic<uint64_t>[names_.size()]()) {}

void EnergyKnots::publish(uint64_t t_ns, const std::vector<std::pair<std::string, double>>& readings) {
    const size_t n = names_.size(), slot = count_ % ring_t_.size();
    for (const auto& [id, j] : readings) {
        const auto it = std::find(names_.begin(), names_.end(), id);
        if (it != names_.end()) cur_[it - names_.begin()] = j;
    }
    ring_t_[slot] = t_ns;
    std::copy(cur_.begin(), cur_.end(), ring_e_.begin() + slot * n);
    ++count_;
    const size_t kept = std::min<uint64_t>(count_, ring_t_.size()), old = count_ > ring_t_.size() ? count_ % ring_t_.size() : 0;
    const uint64_t t_old = ring_t_[old];
    uint64_t horizon = 0;
    std::vector<double> rho(n, 0.0);
    if (kept > 1 && t_ns > t_old) {
        for (size_t p = 0; p < n; ++p) rho[p] = (cur_[p] - ring_e_[old * n + p]) / static_cast<double>(t_ns - t_old);
        horizon = (t_ns - t_old) / (kept - 1);
    }
    const uint64_t s = seq_.load(std::memory_order_relaxed);
    seq_.store(s + 1, std::memory_order_relaxed);
    std::atomic_thread_fence(std::memory_order_release);
    t_.store(t_ns, std::memory_order_relaxed);
    horizon_.store(horizon, std::memory_order_relaxed);
    for (size_t p = 0; p < n; ++p) {
        e_bits_[p].store(bits(cur_[p]), std::memory_order_relaxed);
        rho_bits_[p].store(bits(rho[p]), std::memory_order_relaxed);
    }
    seq_.store(s + 2, std::memory_order_release);
}

void EnergyKnots::at(uint64_t t_ns, std::vector<double>& out) const {
    const size_t n = names_.size();
    out.resize(2 * n);
    uint64_t tk, h;
    for (;;) {
        const uint64_t s1 = seq_.load(std::memory_order_acquire);
        if (s1 & 1) continue;
        tk = t_.load(std::memory_order_relaxed);
        h = horizon_.load(std::memory_order_relaxed);
        for (size_t p = 0; p < n; ++p) out[p] = unbits(e_bits_[p].load(std::memory_order_relaxed)), out[n + p] = unbits(rho_bits_[p].load(std::memory_order_relaxed));
        std::atomic_thread_fence(std::memory_order_acquire);
        if (seq_.load(std::memory_order_relaxed) == s1) break;
    }
    const double d = std::clamp(static_cast<double>(static_cast<int64_t>(t_ns - tk)), -static_cast<double>(h), static_cast<double>(h));
    for (size_t p = 0; p < n; ++p) out[p] += out[n + p] * d;
}

struct Aggregator::ThreadState {
    struct Agg {
        std::string name;
        bool calibration{false};
        int active{0};
        uint64_t calls{0}, child_calls{0}, cpu_unresolved{0};
        int64_t incl_wall{0}, excl_wall{0}, incl_cpu{0}, excl_cpu{0};
        double incl_wt{0}, excl_wt{0};
        std::vector<double> incl_uj, excl_uj, incl_we, excl_we;  // per provider
    };
    struct Frame {
        Agg* agg;
        uint64_t t0;
        int64_t c0, p0;
        double ex_t{0};
        bool outer;
    };
    int64_t tid{os_tid()};
    std::string name{thread_name()};
    bool root{false}, any{false};
    uint64_t first{0}, last{0}, lt{0};
    int64_t lc{0};
    int64_t cal_c0{-1}, cal_c1{-1};  // thread CPU at the first and last calibration marker of this thread
    std::vector<double> e, le, e0, ex_e;  // energies now and at the last marker; per stack slot the entry energies and the exclusive energy so far
    std::unordered_multimap<uint64_t, Agg> aggs;
    std::vector<Frame> stack;

    Agg* find(std::string_view key, const std::string& ns, size_t n) {
        const uint64_t h = fnv1a(key);
        auto range = aggs.equal_range(h);
        for (auto it = range.first; it != range.second; ++it)
            if (it->second.name == key) return &it->second;
        Agg a;
        a.name = std::string(key);
        a.calibration = !ns.empty() && key.substr(0, ns.size()) == ns;
        a.incl_uj.assign(n, 0.0); a.excl_uj.assign(n, 0.0); a.incl_we.assign(n, 0.0); a.excl_we.assign(n, 0.0);
        return &aggs.emplace(h, std::move(a))->second;
    }
};

Aggregator::Aggregator(std::function<uint64_t()> wall_ns, const EnergyKnots& knots, std::string calibration_namespace)
    : wall_(std::move(wall_ns)), knots_(knots), ns_(std::move(calibration_namespace)), gen_(++generations) {}

Aggregator::~Aggregator() = default;

bool Aggregator::thread_cpu_available() { static const bool ok = clock_ns(THREAD_CLOCK) >= 0; return ok; }
bool Aggregator::process_cpu_available() { static const bool ok = clock_ns(PROCESS_CLOCK) >= 0; return ok; }

Aggregator::ThreadState& Aggregator::state() {
    if (tls.gen != gen_) {
        auto st = std::make_unique<ThreadState>();
        std::lock_guard<std::mutex> lock(registry_mutex_);
        st->root = threads_.empty();
        tls = {gen_, st.get()};
        threads_.push_back(std::move(st));
    }
    return *static_cast<ThreadState*>(tls.state);
}

bool Aggregator::mark(std::string_view marker) {
    const bool enter = marker.substr(0, 6) == "enter:", exit = !enter && marker.substr(0, 5) == "exit:";
    if (!enter && !exit) return true;
    ThreadState& s = state();
    const size_t n = knots_.size();
    const uint64_t t = wall_();
    const int64_t c = clock_ns(THREAD_CLOCK), p = clock_ns(PROCESS_CLOCK);
    knots_.at(t, s.e);
    if (s.le.size() != n) s.le.assign(s.e.begin(), s.e.begin() + n);
    if (!s.stack.empty()) {
        auto& f = s.stack.back();
        double* ex = &s.ex_e[(s.stack.size() - 1) * n];
        f.agg->excl_wall += static_cast<int64_t>(t - s.lt);
        if (c >= 0) f.agg->excl_cpu += c - s.lc;
        for (size_t k = 0; k < n; ++k) {
            f.agg->excl_uj[k] += (s.e[k] - s.le[k]) * 1e6;
            ex[k] += s.e[k] - s.le[k];
        }
        f.ex_t += static_cast<double>(t - s.lt);
    }
    s.lt = t; s.lc = c;
    std::copy(s.e.begin(), s.e.begin() + n, s.le.begin());
    if (enter) {
        auto* a = s.find(marker.substr(6), ns_, n);
        if (a->calibration && c >= 0) { if (s.cal_c0 < 0) s.cal_c0 = c; s.cal_c1 = c; }
        if (!s.stack.empty()) s.stack.back().agg->child_calls++;
        a->calls++;
        const size_t slot = s.stack.size();
        if (s.e0.size() < (slot + 1) * n) { s.e0.resize((slot + 1) * n); s.ex_e.resize((slot + 1) * n); }
        std::copy(s.e.begin(), s.e.begin() + n, s.e0.begin() + slot * n);
        std::fill_n(s.ex_e.begin() + slot * n, n, 0.0);
        s.stack.push_back({a, t, c, p, 0.0, ++a->active == 1});
        if (!a->calibration) {
            if (!s.any) { s.any = true; s.first = t; }
            s.last = t;
            if (s.stack.size() == 1) {
                const int k = active_.fetch_add(1) + 1;
                int peak = peak_.load();
                while (k > peak && !peak_.compare_exchange_weak(peak, k)) {}
            }
        }
        return !a->calibration;
    }
    if (s.stack.empty()) return true;
    const size_t slot = s.stack.size() - 1;
    const auto f = s.stack.back();
    s.stack.pop_back();
    auto* a = f.agg;
    if (a->calibration && c >= 0) s.cal_c1 = c;
    a->active--;
    const int64_t dc = c >= 0 && f.c0 >= 0 ? c - f.c0 : -1, dp = p >= 0 && f.p0 >= 0 ? p - f.p0 : -1;
    double r = 0.0;
    if (dp > 0 && dc >= 0) r = static_cast<double>(std::min(dc, dp)) / static_cast<double>(dp);
    else a->cpu_unresolved++;
    for (size_t k = 0; k < n; ++k) {
        a->excl_we[k] += r * s.ex_e[slot * n + k];
        if (f.outer) {
            const double d = s.e[k] - s.e0[slot * n + k];
            a->incl_uj[k] += d * 1e6;
            a->incl_we[k] += r * d;
        }
    }
    a->excl_wt += r * f.ex_t;
    if (f.outer) {
        a->incl_wall += static_cast<int64_t>(t - f.t0);
        if (dc >= 0) a->incl_cpu += dc;
        a->incl_wt += r * static_cast<double>(t - f.t0);
    }
    if (!a->calibration) {
        s.last = t;
        if (s.stack.empty()) active_.fetch_sub(1);
    }
    return !a->calibration;
}

std::vector<Record> Aggregator::collect() const {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    std::vector<Record> out;
    for (const auto& st : threads_) {
        for (const auto& [h, a] : st->aggs) {
            Record r;
            r.pid = os_pid(); r.os_tid = st->tid; r.thread_name = st->name; r.name = a.name;
            r.calls = a.calls; r.child_calls = a.child_calls; r.cpu_unresolved_calls = a.cpu_unresolved;
            r.incl_wall_ns = a.incl_wall; r.excl_wall_ns = a.excl_wall;
            r.incl_cpu_ns = thread_cpu_available() ? a.incl_cpu : -1;
            r.excl_cpu_ns = thread_cpu_available() ? a.excl_cpu : -1;
            r.incl_wt_ns = a.incl_wt; r.excl_wt_ns = a.excl_wt;
            r.incl_uj = a.incl_uj; r.excl_uj = a.excl_uj; r.incl_we_j = a.incl_we; r.excl_we_j = a.excl_we;
            r.root_thread = st->root;
            out.push_back(std::move(r));
        }
    }
    return out;
}

int64_t Aggregator::calibration_cpu_ns() const {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    int64_t total = 0;
    for (const auto& st : threads_) total += st->cal_c0 >= 0 ? st->cal_c1 - st->cal_c0 : 0;
    return total;
}

Window Aggregator::window() const {
    std::lock_guard<std::mutex> lock(registry_mutex_);
    Window w;
    for (const auto& st : threads_) {
        if (!st->any) continue;
        w.first_ns = w.any ? std::min(w.first_ns, st->first) : st->first;
        w.last_ns = w.any ? std::max(w.last_ns, st->last) : st->last;
        w.any = true;
    }
    return w;
}

}  // namespace codegreen::nemb::probe
