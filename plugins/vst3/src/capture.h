#pragma once
#include "bridge.h"
#include "pluginterfaces/vst/ivstaudioprocessor.h"
#include <condition_variable>
#include <mutex>
#include <thread>

namespace oida {
// One producer (the host's process thread). The worker owns storage and only
// reads samples after unpublishing the window and waiting for the reader gate.
class Capture {
  public:
    Capture() = default;
    ~Capture();
    void action(const Json&);
    Json snapshot();
    void reset();
    void configure(int rate, int maxBlock, int a, int b, bool realtime);
    void invalidate() noexcept { ++generation; }
    void process(Steinberg::Vst::ProcessData&) noexcept;
    std::atomic<bool> bypass{false};

  private:
    struct Window;
    std::atomic<Window*> published{nullptr};
    std::atomic<bool> inCallback{false}, offline{true};
    std::atomic<uint64_t> generation{0};
    std::atomic<int> sampleRate{0}, blockLimit{0}, widths[2]{};
    std::atomic<bool> finishLast{false}, realtimeSetup{false};
    // Host-owned audio thread only. Project time is always valid when a
    // ProcessContext exists. Observe seeks even between two listens.
    int64_t nextProjectSample = 0;
    uint64_t epoch = 0;
    bool playing = false;
    // Only the worker and non-audio VST messages touch these fields.
    std::mutex mutex;
    std::condition_variable wake;
    std::thread worker;
    bool exiting = false, busy = false;
    uint64_t submitted = 0;
    Json pending, catalog, previous;
    std::string instance, session, status = "Connect to Oída or press Listen", phase = "idle";
    Clock::time_point expires{};
    void run();
    void execute(Json job, Stop);
    void update(std::string stage, std::string message);
    void detach() noexcept;
};
} // namespace oida
