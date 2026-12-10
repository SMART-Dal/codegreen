#include "../../../include/nemb/utils/precision_timer.hpp"

#include <algorithm>
#include <cstdint>
#include <iostream>
#include <thread>
#include <fstream>
#include <cstring>
#include <vector>
#include <chrono>

#ifdef __x86_64__
#include <cpuid.h>
#include <x86intrin.h>
#endif

#ifdef __APPLE__
#include <mach/mach_time.h>
#endif

#ifdef _WIN32
#include <windows.h>
#endif

namespace codegreen::nemb::utils {

PrecisionTimer::PrecisionTimer() = default;

bool PrecisionTimer::initialize() {
 std::cerr << " Initializing precision timing subsystem..." << std::endl;
 
 // Try TSC first (x86/x64 only)
 if (is_tsc_available() && initialize_tsc()) {
 clock_source_ = ClockSource::TSC_INVARIANT;
 std::cerr << " Using TSC (Time Stamp Counter) - highest precision" << std::endl;
 std::cerr << " TSC frequency: " << (tsc_frequency_hz_ / 1000000) << " MHz" << std::endl;
 std::cerr << " Resolution: ~" << (1000.0 / (tsc_frequency_hz_ / 1e9)) << " ns" << std::endl;
 return true;
 }
 
#ifdef __APPLE__
 if (initialize_mach_continuous()) {
 clock_source_ = ClockSource::MACH_CONTINUOUS;
 std::cerr << " Using mach_continuous_time (ARM generic timer)" << std::endl;
 std::cerr << " Resolution: " << resolution_ns_ << " ns" << std::endl;
 return true;
 }
#endif

#ifdef _WIN32
 // Windows: QueryPerformanceCounter is always available
 clock_source_ = ClockSource::MONOTONIC;
 LARGE_INTEGER freq;
 QueryPerformanceFrequency(&freq);
 resolution_ns_ = 1e9 / freq.QuadPart;
 std::cerr << " Using QueryPerformanceCounter" << std::endl;
 return true;
#else
 // Fallback to POSIX clocks
 if (initialize_posix_clock()) {
 std::cerr << " Using " << get_clock_source_name() << std::endl;
 std::cerr << " Resolution: " << resolution_ns_ << " ns" << std::endl;
 return true;
 }
#endif

 std::cerr << " Failed to initialize any timing source" << std::endl;
 return false;
}

uint64_t PrecisionTimer::get_timestamp_ns() const {
 switch (clock_source_) {
 case ClockSource::TSC_INVARIANT:
 return tsc_to_nanoseconds(read_tsc());

#ifdef __APPLE__
 case ClockSource::MACH_CONTINUOUS:
 return read_mach_continuous_ns();
#endif

#ifdef CLOCK_MONOTONIC_RAW
 case ClockSource::MONOTONIC_RAW:
 return read_posix_clock_ns(CLOCK_MONOTONIC_RAW);
#endif

#ifdef _WIN32
 case ClockSource::MONOTONIC:
 case ClockSource::REALTIME:
 return monotonic_timestamp_ns();
#else
 case ClockSource::MONOTONIC:
 return read_posix_clock_ns(CLOCK_MONOTONIC);

 case ClockSource::REALTIME:
 return read_posix_clock_ns(CLOCK_REALTIME);
#endif

 default:
 return 0;
 }
}

std::string PrecisionTimer::get_clock_source_name() const {
 switch (clock_source_) {
 case ClockSource::TSC_INVARIANT:
 return "TSC (Invariant Time Stamp Counter)";
#ifdef __APPLE__
 case ClockSource::MACH_CONTINUOUS:
 return "mach_continuous_time (ARM Generic Timer)";
#endif
 case ClockSource::MONOTONIC_RAW:
 return "CLOCK_MONOTONIC_RAW";
 case ClockSource::MONOTONIC:
 return "CLOCK_MONOTONIC";
 case ClockSource::REALTIME:
 return "CLOCK_REALTIME";
 default:
 return "Unknown";
 }
}

bool PrecisionTimer::initialize(ClockSource source) {
 if (source == ClockSource::TSC_INVARIANT) {
 return initialize();
 }
#ifdef __APPLE__
 if (source == ClockSource::MACH_CONTINUOUS) {
 if (!initialize_mach_continuous()) return false;
 clock_source_ = ClockSource::MACH_CONTINUOUS;
 return true;
 }
#endif
#ifdef _WIN32
 // Windows: any source maps to QueryPerformanceCounter
 clock_source_ = source;
 LARGE_INTEGER freq;
 QueryPerformanceFrequency(&freq);
 resolution_ns_ = 1e9 / freq.QuadPart;
 return true;
#else
 clockid_t clock_id;
 switch (source) {
#ifdef CLOCK_MONOTONIC_RAW
 case ClockSource::MONOTONIC_RAW: clock_id = CLOCK_MONOTONIC_RAW; break;
#endif
 case ClockSource::MONOTONIC: clock_id = CLOCK_MONOTONIC; break;
 case ClockSource::REALTIME: clock_id = CLOCK_REALTIME; break;
 default: return false;
 }
 double resolution = measure_clock_resolution(clock_id);
 if (resolution <= 0 || resolution >= 1000000) return false;
 clock_source_ = source;
 resolution_ns_ = resolution;
 return true;
#endif
}

uint64_t PrecisionTimer::monotonic_timestamp_ns() {
#ifdef __APPLE__
 static uint32_t numer = 0, denom = 0;
 if (!numer) {
 mach_timebase_info_data_t info;
 mach_timebase_info(&info);
 numer = info.numer;
 denom = info.denom;
 }
 return mach_continuous_time() * numer / denom;
#elif defined(_WIN32)
 static LARGE_INTEGER freq = {0};
 if (!freq.QuadPart) QueryPerformanceFrequency(&freq);
 LARGE_INTEGER count;
 QueryPerformanceCounter(&count);
 return (uint64_t)(count.QuadPart * 1000000000ULL / freq.QuadPart);
#else
 struct timespec ts;
 clock_gettime(CLOCK_MONOTONIC, &ts);
 return static_cast<uint64_t>(ts.tv_sec) * 1000000000ULL + ts.tv_nsec;
#endif
}

bool PrecisionTimer::is_tsc_available() {
#ifdef __x86_64__
 uint32_t eax, ebx, ecx, edx;
 
 // Check for invariant TSC (CPUID leaf 0x80000007, EDX bit 8)
 if (__get_cpuid(0x80000000, &eax, &ebx, &ecx, &edx)) {
 if (eax >= 0x80000007) {
 __get_cpuid(0x80000007, &eax, &ebx, &ecx, &edx);
 return (edx & (1 << 8)) != 0; // Invariant TSC bit
 }
 }
#endif
 return false;
}

bool PrecisionTimer::initialize_tsc() {
#ifdef __x86_64__
 if (!detect_tsc_invariant()) {
 return false;
 }
 
 // Measure TSC frequency
 tsc_frequency_hz_ = measure_tsc_frequency();
 if (tsc_frequency_hz_ == 0) {
 std::cerr << " Failed to measure TSC frequency" << std::endl;
 return false;
 }
 
 // Set baseline TSC offset
 tsc_offset_ = read_tsc();
 tsc_available_ = true;
 
 // Calculate effective resolution
 resolution_ns_ = 1000000000.0 / tsc_frequency_hz_;
 
 return true;
#else
 return false;
#endif
}

#ifndef _WIN32
bool PrecisionTimer::initialize_posix_clock() {
 std::vector<std::pair<clockid_t, ClockSource>> clocks = {
#ifdef CLOCK_MONOTONIC_RAW
 {CLOCK_MONOTONIC_RAW, ClockSource::MONOTONIC_RAW},
#endif
 {CLOCK_MONOTONIC, ClockSource::MONOTONIC},
 {CLOCK_REALTIME, ClockSource::REALTIME}
 };
 for (auto [clock_id, source] : clocks) {
 double resolution = measure_clock_resolution(clock_id);
 if (resolution > 0 && resolution < 1000000) {
 clock_source_ = source;
 resolution_ns_ = resolution;
 return true;
 }
 }
 return false;
}
#endif

bool PrecisionTimer::detect_tsc_invariant() {
#ifdef __x86_64__
 // Check if TSC is invariant (doesn't change with frequency scaling)
 uint32_t eax, ebx, ecx, edx;
 
 // CPUID leaf 0x80000007, EDX bit 8
 if (__get_cpuid(0x80000007, &eax, &ebx, &ecx, &edx)) {
 return (edx & (1 << 8)) != 0;
 }
#endif
 return false;
}

uint64_t PrecisionTimer::measure_tsc_frequency() {
#ifdef __x86_64__
 // Use high-resolution clock to calibrate TSC
 auto start_steady = std::chrono::high_resolution_clock::now();
 uint64_t start_tsc = read_tsc();
 
 // Wait for a measurable period
 std::this_thread::sleep_for(std::chrono::milliseconds(100));
 
 auto end_steady = std::chrono::high_resolution_clock::now();
 uint64_t end_tsc = read_tsc();
 
 // Calculate frequency
 auto duration_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
 end_steady - start_steady).count();
 
 if (duration_ns > 0) {
 return ((end_tsc - start_tsc) * 1000000000ULL) / duration_ns;
 }
#endif
 return 0;
}

#ifndef _WIN32
double PrecisionTimer::measure_clock_resolution(clockid_t clock_id) {
 struct timespec resolution;
 if (clock_getres(clock_id, &resolution) != 0) return -1.0;
 return resolution.tv_sec * 1e9 + resolution.tv_nsec;
}
#endif

uint64_t PrecisionTimer::read_tsc() const {
#ifdef __x86_64__
 return __rdtsc();
#else
 return 0;
#endif
}

uint64_t PrecisionTimer::tsc_to_nanoseconds(uint64_t tsc_value) const {
 if (tsc_frequency_hz_ == 0) return 0;
 
 uint64_t tsc_delta = tsc_value - tsc_offset_;
 return (tsc_delta * 1000000000ULL) / tsc_frequency_hz_;
}

#ifndef _WIN32
uint64_t PrecisionTimer::read_posix_clock_ns(clockid_t clock_id) const {
 struct timespec ts;
 if (clock_gettime(clock_id, &ts) != 0) return 0;
 return ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}
#endif

#ifdef __APPLE__
bool PrecisionTimer::initialize_mach_continuous() {
 mach_timebase_info_data_t info;
 if (mach_timebase_info(&info) != KERN_SUCCESS) return false;
 mach_timebase_numer_ = info.numer;
 mach_timebase_denom_ = info.denom;
 resolution_ns_ = static_cast<double>(info.numer) / info.denom;
 return true;
}

uint64_t PrecisionTimer::read_mach_continuous_ns() const {
 return mach_continuous_time() * mach_timebase_numer_ / mach_timebase_denom_;
}
#endif

// ScopedTimer implementation
ScopedTimer::ScopedTimer(const std::string& name) 
 : name_(name), timer_(std::make_unique<PrecisionTimer>()) {
 timer_->initialize();
 start_time_ns_ = timer_->get_timestamp_ns();
}

ScopedTimer::~ScopedTimer() {
 uint64_t end_time_ns = timer_->get_timestamp_ns();
 uint64_t elapsed = end_time_ns - start_time_ns_;
 
 std::cerr << " " << name_ << " elapsed: " 
 << PrecisionTimer::ns_to_seconds(elapsed) << " seconds ("
 << elapsed << " ns)" << std::endl;
}

uint64_t ScopedTimer::elapsed_ns() const {
 return timer_->get_timestamp_ns() - start_time_ns_;
}

void ScopedTimer::reset() {
 start_time_ns_ = timer_->get_timestamp_ns();
}

// IntervalTimer implementation
IntervalTimer::IntervalTimer(std::chrono::nanoseconds interval)
 : interval_(interval), timer_(std::make_unique<PrecisionTimer>()) {
 timer_->initialize();
}

bool IntervalTimer::start() {
 if (running_.load()) {
 return false; // Already running
 }
 
 next_target_time_ns_ = timer_->get_timestamp_ns() + interval_.count();
 running_.store(true);
 
 // Reset statistics
 reset_stats();
 
 return true;
}

void IntervalTimer::stop() {
 running_.store(false);
}

bool IntervalTimer::wait_for_next() {
 if (!running_.load()) {
 return false;
 }
 
 uint64_t current_time = timer_->get_timestamp_ns();
 
 if (current_time < next_target_time_ns_) {
 // Sleep until target time
 uint64_t sleep_ns = next_target_time_ns_ - current_time;
 
 if (sleep_ns > 1000000) { // > 1ms, use system sleep
 auto sleep_duration = std::chrono::nanoseconds(sleep_ns - 100000); // Subtract 100μs for precision
 std::this_thread::sleep_for(sleep_duration);
 
 // Busy wait for the remaining time
 while (timer_->get_timestamp_ns() < next_target_time_ns_ && running_.load()) {
 std::this_thread::yield();
 }
 } else {
 // Busy wait for short intervals
 while (timer_->get_timestamp_ns() < next_target_time_ns_ && running_.load()) {
 std::this_thread::yield();
 }
 }
 }
 
 // Update timing statistics
 uint64_t actual_time = timer_->get_timestamp_ns();
 uint64_t drift = (actual_time > next_target_time_ns_) ? 
 (actual_time - next_target_time_ns_) : 0;
 
 total_drift_ns_ += drift;
 max_drift_ns_ = std::max(max_drift_ns_, drift);
 intervals_completed_++;
 
 // Set next target time
 next_target_time_ns_ += interval_.count();
 
 return running_.load();
}

IntervalTimer::TimingStats IntervalTimer::get_stats() const {
 TimingStats stats;
 stats.intervals_completed = intervals_completed_;
 stats.total_drift_ns = total_drift_ns_;
 stats.max_drift_ns = max_drift_ns_;
 
 if (intervals_completed_ > 0) {
 stats.average_drift_ns = static_cast<double>(total_drift_ns_) / intervals_completed_;
 }
 
 return stats;
}

void IntervalTimer::reset_stats() {
 intervals_completed_ = 0;
 total_drift_ns_ = 0;
 max_drift_ns_ = 0;
}

} // namespace codegreen::nemb::utils