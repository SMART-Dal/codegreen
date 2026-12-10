#pragma once

#include <mutex>
#include <string>
#include <vector>

namespace codegreen::nemb::utils {

struct PeerSession {
    int pid{0};
    std::string name;  // the peer's process name
};

/**
 * @brief Registry of live measurement sessions on this host, so a session can tell that another one shares the
 * (system-wide) counters. Liveness is kernel state, so a killed process leaves nothing live.
 *
 * Mechanism, in order: "abstract_socket" (Linux: each session binds an abstract-namespace unix socket named
 * `codegreen-session/<run_id>/<pid>/<start time>/<n>`; no filesystem permissions are needed, the kernel removes it when the
 * process dies, /proc/net/unix lists it to every user, so `shared` is true; visibility is per network namespace, so
 * containers with their own network namespace do not see each other); "flock" (macOS, BSD, and Linux without
 * /proc/net/unix: one lock file per session in `dir`, held with flock, four text lines pid, name, run id, start time;
 * `dir` (measurement.nemb.session_registry_dir) is used when it is a directory with mode 01777 owned by root or the
 * current user, created that way when absent, so `shared` is true, else `fallback_dir` (per user, mode 0700, other users'
 * sessions are invisible, `shared` false)); "none" (neither usable, and always on Windows). ${VAR} in a directory is
 * expanded from the environment, an unset variable making it unusable.
 *
 * A peer is another live session, not this process, not an ancestor (a launcher measuring around the process it started is
 * not a competing measurement), not one of the same run (CODEGREEN_RUN_ID: a launcher exports a fresh one to each child it starts, a process without one generates its own in memory,
 * sessions of one run are not concurrent with each other), and whose pid and start time (/proc/<pid>/stat field 22,
 * where the pid is visible) still match its record.
 */
class SessionRegistry {
public:
    /** @param mechanism "auto" (the order above), "flock" (skip the socket) or "none" (measurement.nemb.session_registry_mechanism) */
    SessionRegistry(const std::string& dir, const std::string& fallback_dir, const std::string& name, const std::string& mechanism = "auto");
    ~SessionRegistry();
    SessionRegistry(const SessionRegistry&) = delete;
    SessionRegistry& operator=(const SessionRegistry&) = delete;

    const std::string& mechanism() const { return mechanism_; }  ///< "abstract_socket" | "flock" | "none"
    bool shared() const { return shared_; }                      ///< sessions of all users are visible
    const std::string& dir() const { return dir_; }              ///< directory in use, "" unless flock
    const std::string& run_id() const { return run_id_; }
    /** @brief Scan now and return every other session seen so far: those found at registration and by each earlier scan
     * (peers() calls, e.g. the periodic rescan), so a session that started and ended inside this one's window is kept. */
    std::vector<PeerSession> peers() const;
    /** @brief In a fork child: drop the inherited registration (close only), so a child outliving its parent keeps nothing alive. */
    void after_fork_child();

    /** @brief Live sessions of one mechanism excluding `skip_pids` and sessions of `run_id`; `dirs` are the flock directories. */
    static std::vector<PeerSession> live(const std::string& mechanism, const std::vector<std::string>& dirs,
                                         const std::vector<int>& skip_pids, const std::string& run_id);
    static std::string expand(const std::string& dir);

private:
    std::string mechanism_{"none"}, dir_, path_, run_id_;
    bool shared_{false};
    int fd_{-1};
    std::vector<std::string> dirs_;
    std::vector<int> skip_;
    mutable std::mutex seen_mutex_;
    mutable std::vector<PeerSession> seen_;  // union of every scan, by pid
};

}  // namespace codegreen::nemb::utils
