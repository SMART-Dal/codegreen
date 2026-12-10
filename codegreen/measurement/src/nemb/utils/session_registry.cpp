#include "nemb/utils/session_registry.hpp"

#include <cstdint>
#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <random>
#include <set>
#include <sstream>
#include <stdexcept>

#ifndef _WIN32
#include <fcntl.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#endif

namespace fs = std::filesystem;

namespace codegreen::nemb::utils {

std::string SessionRegistry::expand(const std::string& dir) {
    std::string out = dir;
    for (size_t i; (i = out.find("${")) != std::string::npos;) {
        size_t end = out.find('}', i);
        if (end == std::string::npos) return "";
        const char* v = std::getenv(out.substr(i + 2, end - i - 2).c_str());
        if (!v || !*v) return "";
        out.replace(i, end - i + 1, v);
    }
    return out;
}

#ifdef _WIN32
SessionRegistry::SessionRegistry(const std::string&, const std::string&, const std::string&, const std::string&) {}
SessionRegistry::~SessionRegistry() = default;
void SessionRegistry::after_fork_child() {}
std::vector<PeerSession> SessionRegistry::peers() const { return {}; }
std::vector<PeerSession> SessionRegistry::live(const std::string&, const std::vector<std::string>&, const std::vector<int>&, const std::string&) { return {}; }
#else

namespace {
const std::string SOCKET_PREFIX = "codegreen-session/";

std::string process_name(int pid) {
    std::ifstream in("/proc/" + (pid ? std::to_string(pid) : std::string("self")) + "/comm");
    std::string n;
    return std::getline(in, n) ? n : "";
}

// Field 22 of /proc/<pid>/stat (start time in clock ticks since boot), 0 when unreadable; ppid is field 4.
uint64_t proc_stat(int pid, int* ppid = nullptr) {
    std::ifstream in("/proc/" + (pid ? std::to_string(pid) : std::string("self")) + "/stat");
    std::string stat;
    std::getline(in, stat);
    size_t close = stat.rfind(')');
    if (close == std::string::npos) return 0;
    std::istringstream rest(stat.substr(close + 2));
    std::string tok;
    for (int field = 3; rest >> tok; ++field) {
        if (field == 4 && ppid) *ppid = std::atoi(tok.c_str());
        if (field == 22) return std::strtoull(tok.c_str(), nullptr, 10);
    }
    return 0;
}

// This process and its ancestors (Linux /proc; elsewhere the parent only).
std::vector<int> self_and_ancestors() {
    std::vector<int> pids{static_cast<int>(getpid())};
    for (int pid = getppid(); pid > 1 && pids.size() < 64;) {
        pids.push_back(pid);
        int ppid = 0;
        if (!proc_stat(pid, &ppid) || ppid <= 0) break;
        pid = ppid;
    }
    return pids;
}

std::string resolve_run_id() {
    const char* env = std::getenv("CODEGREEN_RUN_ID");
    if (env && *env) {
        std::string id = env;
        if (id.size() > 32 || id.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-") != std::string::npos)
            throw std::invalid_argument("CODEGREEN_RUN_ID must be 1-32 characters of [A-Za-z0-9_.-]: " + id);
        return id;
    }
    static const std::string generated = [] {  // in memory only: setenv would race getenv in a multithreaded host (JVM, JNI)
        std::random_device rd;
        char buf[17];
        std::snprintf(buf, sizeof(buf), "%08x%08x", rd(), rd());
        return std::string(buf);
    }();
    return generated;
}

// A directory sessions may share: mode 01777 and owned by root or this user (created that way when absent); or, for the
// per-user fallback, mode 0700 owned by this user. Never one that another user could replace or read.
bool usable_dir(const std::string& dir, bool shared) {
    if (dir.empty()) return false;
    std::error_code ec;
    if (!fs::is_directory(dir, ec)) {
        if (mkdir(dir.c_str(), shared ? 0777 : 0700) != 0 && !fs::is_directory(dir, ec)) return false;
        if (shared) chmod(dir.c_str(), 01777);  // mkdir's mode is masked by the umask
    }
    struct stat st;
    if (stat(dir.c_str(), &st) != 0) return false;
    mode_t mode = st.st_mode & 07777;
    bool owner_ok = shared ? (st.st_uid == 0 || st.st_uid == geteuid()) : st.st_uid == geteuid();
    return owner_ok && mode == (shared ? 01777 : 0700) && access(dir.c_str(), W_OK | X_OK) == 0;
}

struct Record { int pid{0}; uint64_t start{0}; std::string run_id, name; };

// A record is live when its pid is in another pid namespace (not visible here) or its start time still matches.
bool matches_process(const Record& r) {
    uint64_t now = proc_stat(r.pid);
    return r.start == 0 || now == 0 || now == r.start;
}

void add_peer(std::vector<PeerSession>& out, const Record& r, const std::vector<int>& skip, const std::string& run_id) {
    if (std::find(skip.begin(), skip.end(), r.pid) != skip.end() || (!run_id.empty() && r.run_id == run_id) || !matches_process(r)) return;
    out.push_back({r.pid, r.name.empty() ? process_name(r.pid) : r.name});
}

#ifdef __linux__  // abstract-namespace unix sockets are Linux only; elsewhere the registry uses flock
std::vector<PeerSession> live_sockets(const std::vector<int>& skip, const std::string& run_id) {
    std::vector<PeerSession> out;
    std::ifstream in("/proc/net/unix");
    std::string line;
    const std::string want = "@" + SOCKET_PREFIX;
    while (std::getline(in, line)) {
        size_t at = line.find(want);
        if (at == std::string::npos) continue;
        std::string rest = line.substr(at + want.size());  // <run_id>/<pid>/<start>/<n>
        std::vector<std::string> parts;
        std::stringstream ss(rest);
        for (std::string p; std::getline(ss, p, '/');) parts.push_back(p);
        if (parts.size() != 4) continue;
        Record r{std::atoi(parts[1].c_str()), std::strtoull(parts[2].c_str(), nullptr, 10), parts[0], ""};
        if (r.pid > 0) add_peer(out, r, skip, run_id);
    }
    return out;
}

#endif

std::vector<PeerSession> live_flocks(const std::vector<std::string>& dirs, const std::vector<int>& skip, const std::string& run_id) {
    std::vector<PeerSession> out;
    std::set<std::string> seen;
    for (const auto& raw : dirs) {
        std::string dir = SessionRegistry::expand(raw);
        std::error_code ec;
        if (dir.empty() || !fs::is_directory(dir, ec) || !seen.insert(dir).second) continue;
        for (const auto& e : fs::directory_iterator(dir, ec)) {
            if (e.path().extension() != ".lock") continue;
            int fd = open(e.path().c_str(), O_RDONLY | O_CLOEXEC);
            if (fd < 0) continue;
            if (flock(fd, LOCK_EX | LOCK_NB) == 0) {  // nobody holds it: a killed session's file
                unlink(e.path().c_str());
                close(fd);
                continue;
            }
            close(fd);
            std::ifstream in(e.path());
            std::string pid, name, run, start;
            if (!std::getline(in, pid) || pid.empty()) continue;  // being written: its holder has not finished registering
            std::getline(in, name);
            std::getline(in, run);
            std::getline(in, start);
            add_peer(out, {std::atoi(pid.c_str()), std::strtoull(start.c_str(), nullptr, 10), run, name}, skip, run_id);
        }
    }
    return out;
}

#ifdef __linux__
bool bind_socket(int& fd, const std::string& name) {
    fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return false;
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    if (name.size() + 1 > sizeof(addr.sun_path)) { close(fd); fd = -1; return false; }
    std::copy(name.begin(), name.end(), addr.sun_path + 1);  // sun_path[0] == 0: abstract namespace
    if (bind(fd, reinterpret_cast<sockaddr*>(&addr), static_cast<socklen_t>(offsetof(sockaddr_un, sun_path) + 1 + name.size())) != 0) {
        close(fd);
        fd = -1;
        return false;
    }
    return true;
}
#endif
}  // namespace

std::vector<PeerSession> SessionRegistry::live(const std::string& mechanism, const std::vector<std::string>& dirs,
                                               const std::vector<int>& skip_pids, const std::string& run_id) {
#ifdef __linux__
    if (mechanism == "abstract_socket") return live_sockets(skip_pids, run_id);
#endif
    if (mechanism == "flock") return live_flocks(dirs, skip_pids, run_id);
    return {};
}

SessionRegistry::SessionRegistry(const std::string& dir, const std::string& fallback_dir, const std::string& name, const std::string& mechanism) {
    run_id_ = resolve_run_id();
    if (mechanism == "none") return;
    static std::atomic<unsigned> counter{0};
    const unsigned n = counter++;
    const uint64_t start = proc_stat(0);
    const std::string pid = std::to_string(getpid());
#ifdef __linux__
    if (mechanism == "auto" && start && access("/proc/net/unix", R_OK) == 0 &&
        bind_socket(fd_, SOCKET_PREFIX + run_id_ + "/" + pid + "/" + std::to_string(start) + "/" + std::to_string(n))) {
        mechanism_ = "abstract_socket";
        shared_ = true;
    }
#endif
    if (mechanism_ == "none") {
        std::string primary = expand(dir), fallback = expand(fallback_dir);
        if (usable_dir(primary, true)) { dir_ = primary; shared_ = true; }
        else if (usable_dir(fallback, false)) dir_ = fallback;
        else return;
        path_ = dir_ + "/" + pid + "-" + std::to_string(n) + ".lock";
        for (;;) {  // a scanner may unlink the file between open and flock (it looks unheld): retry until the held file is linked
            fd_ = open(path_.c_str(), O_CREAT | O_RDWR | O_CLOEXEC, 0644);
            if (fd_ < 0 || flock(fd_, LOCK_EX) != 0) { if (fd_ >= 0) close(fd_); fd_ = -1; dir_.clear(); shared_ = false; return; }
            struct stat st;
            if (fstat(fd_, &st) == 0 && st.st_nlink > 0) break;
            close(fd_);
        }
        std::string body = pid + "\n" + (name.empty() ? process_name(0) : name) + "\n" + run_id_ + "\n" + std::to_string(start) + "\n";
        if (write(fd_, body.data(), body.size()) != static_cast<ssize_t>(body.size())) {
            close(fd_); fd_ = -1; dir_.clear(); shared_ = false; return;
        }
        mechanism_ = "flock";
        dirs_ = {primary, fallback};
    }
    skip_ = self_and_ancestors();
    seen_ = live(mechanism_, dirs_, skip_, run_id_);
}

std::vector<PeerSession> SessionRegistry::peers() const {
    auto now = live(mechanism_, dirs_, skip_, run_id_);
    std::lock_guard<std::mutex> lock(seen_mutex_);
    for (auto& p : now)
        if (std::none_of(seen_.begin(), seen_.end(), [&](const PeerSession& q) { return q.pid == p.pid; })) seen_.push_back(p);
    return seen_;
}

void SessionRegistry::after_fork_child() {
    if (fd_ >= 0) close(fd_);  // close only: the parent's copy keeps its registration, and nothing of the child's lives on
    fd_ = -1;
}

SessionRegistry::~SessionRegistry() {
    if (fd_ < 0) return;
    if (!path_.empty()) unlink(path_.c_str());  // before closing: the lock is held until the file is gone
    close(fd_);
}
#endif

}  // namespace codegreen::nemb::utils
