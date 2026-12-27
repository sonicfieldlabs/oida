#include "capture.h"
#include "pluginterfaces/vst/ivstprocesscontext.h"
#include <algorithm>
#include <array>
#include <limits>

namespace oida {
using namespace Steinberg::Vst;
namespace {
constexpr const char* buses[] = {"A", "B"};
constexpr size_t maxBytes = 64u * 1024 * 1024;
std::atomic<size_t> reservedBytes{0};
static_assert(std::atomic<bool>::is_always_lock_free && std::atomic<uint64_t>::is_always_lock_free &&
              std::atomic<int>::is_always_lock_free && std::atomic<void*>::is_always_lock_free);

struct Reservation {
    size_t bytes;
    explicit Reservation(size_t n) : bytes(n) {
        if (reservedBytes.fetch_add(bytes) + bytes > maxBytes) {
            reservedBytes -= bytes;
            bytes = 0;
        }
    }
    ~Reservation() { reservedBytes -= bytes; }
};
enum class Progress { waiting, recording, armed, complete, gap, disconnected, overflow, missed };
} // namespace

struct Capture::Window {
    uint64_t generation, epoch = 0;
    int rate, limit, frames, channels[2];
    bool last, live, linked;
    int64_t target, start = 0, expected = 0;
    int written = 0, cursor = 0;
    int64_t nextContinuous = 0;
    bool contiguousClock = false, observed = false;
    Clock::time_point deadline;
    std::atomic<Progress> progress{Progress::waiting};
    std::array<std::vector<float>, 2> audio;

    ~Window() { wipe(); }
    void wipe() {
        for (auto& samples : audio) {
            volatile float* p = samples.data();
            for (size_t i = 0; i < samples.size(); ++i)
                p[i] = 0;
            std::vector<float>().swap(samples);
        }
    }

    template <class T> void copy(AudioBusBuffers& input, int bus, int offset, int count, T** data) noexcept {
        const int width = channels[bus];
        auto out = audio[bus].data() + cursor * width;
        if (width == 1) {
            if (input.silenceFlags & 1)
                std::fill_n(out, count, 0.f);
            else
                std::copy_n(data[0] + offset, count, out);
            return;
        }
        // Interleave stereo in one contiguous pass. Silent channels can have
        // null pointers, including the channel array when both are silent.
        if ((input.silenceFlags & 3) == 3) {
            std::fill_n(out, 2 * count, 0.f);
            return;
        }
        auto left = (input.silenceFlags & 1) ? nullptr : data[0] + offset;
        auto right = (input.silenceFlags & 2) ? nullptr : data[1] + offset;
        for (int n = 0; n < count; ++n) {
            out[2 * n] = left ? float(left[n]) : 0.f;
            out[2 * n + 1] = right ? float(right[n]) : 0.f;
        }
    }

    void accept(ProcessData& data, uint64_t transportEpoch) noexcept {
        const auto state = progress.load(std::memory_order_relaxed);
        if (state >= Progress::complete) return;
        auto ctx = data.processContext;
        if (data.numSamples > limit || Clock::now() >= deadline) {
            progress = Progress::overflow;
            return;
        }
        int offset = 0;
        if (!live) {
            if (!ctx || !(ctx->state & ProcessContext::kPlaying)) {
                if (observed) progress = Progress::gap;
                return;
            }
            const int64_t at = ctx->projectTimeSamples;
            const bool continuous = ctx->state & ProcessContext::kContTimeValid;
            if (at > INT64_MAX - data.numSamples || (ctx->sampleRate && ctx->sampleRate != rate) ||
                (observed && (at != expected || epoch != transportEpoch)) ||
                (continuous && (ctx->continousTimeSamples > INT64_MAX - data.numSamples ||
                                (contiguousClock && nextContinuous != ctx->continousTimeSamples)))) {
                progress = Progress::gap;
                return;
            }
            observed = true;
            epoch = transportEpoch;
            contiguousClock = continuous;
            if (continuous) nextContinuous = ctx->continousTimeSamples + data.numSamples;
            expected = at + data.numSamples;
            if (!written && linked) {
                if (at > target) {
                    progress = Progress::missed;
                    return;
                }
                if (at + data.numSamples <= target) return;
                offset = int(target - at);
            }
            if (!written) start = at + offset;
        }
        for (int b = 0; b < 2; ++b) {
            if (!channels[b]) continue;
            if (!data.inputs || b >= data.numInputs || data.inputs[b].numChannels != channels[b]) {
                progress = Progress::disconnected;
                return;
            }
            auto& in = data.inputs[b];
            for (int c = 0; c < channels[b]; ++c) {
                if (in.silenceFlags & (1u << c)) continue;
                if (data.symbolicSampleSize == kSample32
                        ? (!in.channelBuffers32 || !in.channelBuffers32[c])
                        : (!in.channelBuffers64 || !in.channelBuffers64[c])) {
                    progress = Progress::disconnected;
                    return;
                }
            }
        }
        while (offset < data.numSamples) {
            int count = std::min(frames - cursor, data.numSamples - offset);
            for (int b = 0; b < 2; ++b) {
                if (!channels[b]) continue;
                auto& in = data.inputs[b];
                if (data.symbolicSampleSize == kSample32)
                    copy(in, b, offset, count, in.channelBuffers32);
                else
                    copy(in, b, offset, count, in.channelBuffers64);
            }
            offset += count;
            cursor += count;
            written = std::min(written + count, frames);
            if (cursor == frames) {
                cursor = 0;
                if (!last) {
                    progress = Progress::complete;
                    return;
                }
            }
        }
        if (written == frames) start = expected - frames;
        progress = written == frames ? Progress::armed : Progress::recording;
    }
};

void Capture::process(ProcessData& d) noexcept {
    if (!realtimeSetup || d.processMode != kRealtime || bypass.load()) {
        if (!offline.exchange(true)) invalidate();
        playing = false;
        return;
    }
    if (offline.load(std::memory_order_relaxed)) offline = false;
    if (d.numSamples <= 0) return;
    auto ctx = d.processContext;
    const bool running = ctx && (ctx->state & ProcessContext::kPlaying);
    if (playing && (!running || nextProjectSample != ctx->projectTimeSamples)) ++epoch;
    playing = running && ctx->projectTimeSamples <= INT64_MAX - d.numSamples;
    if (playing) nextProjectSample = ctx->projectTimeSamples + d.numSamples;
    if (!published.load()) return;
    // Sequential consistency pairs this second load with detach(). No waits,
    // reference-counting, allocation or socket work on the process thread.
    inCallback = true;
    if (auto w = published.load(); w && w->generation == generation.load()) w->accept(d, epoch);
    inCallback = false;
}
void Capture::detach() noexcept {
    published = nullptr;
    while (inCallback.load())
        std::this_thread::yield();
}
void Capture::configure(int rate, int maxBlock, int a, int b, bool realtime) {
    invalidate();
    sampleRate = rate;
    blockLimit = maxBlock;
    widths[0] = a;
    widths[1] = b;
    realtimeSetup = realtime;
    offline = !realtime;
}
Capture::~Capture() {
    {
        std::lock_guard lock(mutex);
        exiting = true;
        invalidate();
    }
    wake.notify_one();
    if (worker.joinable()) worker.join();
}
void Capture::reset() {
    std::lock_guard lock(mutex);
    invalidate();
    previous = catalog = Json();
    session.clear();
    instance.clear();
    status = "Connect to Oída or press Listen";
    phase = "idle";
}
void Capture::action(const Json& job) {
    const auto op = text(job, "action");
    std::lock_guard lock(mutex);
    if (op == "stop") {
        if (busy) {
            invalidate();
            phase = "stopping";
            status = "Stopping…";
        }
        return;
    }
    if (op == "submit_last") {
        if (phase == "armed") finishLast = true;
        return;
    }
    if (busy || (op != "listen" && op != "warm" && op != "discover")) return;
    if (op == "listen" && (offline || bypass || !sampleRate)) {
        phase = "error";
        status = "Offline or bypassed · playback unchanged";
        return;
    }
    if (!worker.joinable()) worker = std::thread(&Capture::run, this);
    pending = job;
    submitted = generation.load();
    busy = true;
    finishLast = false;
    phase = "connecting";
    status = "Connecting to local owner…";
    wake.notify_one();
}
void Capture::update(std::string stage, std::string message) {
    std::lock_guard lock(mutex);
    if (submitted != generation.load()) return;
    phase = std::move(stage);
    status = std::move(message);
}
Json Capture::snapshot() {
    std::lock_guard lock(mutex);
    if (Clock::now() >= expires) previous = Json();
    return {{"busy", busy},
            {"phase", phase},
            {"status", status},
            {"catalog", catalog},
            {"result", previous},
            {"routed_b", widths[1].load() > 0},
            {"bypassed", bypass.load()},
            {"rate", sampleRate.load()},
            {"offline", offline.load()}};
}
void Capture::run() {
    std::unique_lock lock(mutex);
    for (;;) {
        if (pending.is_null() && !exiting) {
            if (previous.is_null())
                wake.wait(lock);
            else
                wake.wait_until(lock, expires);
        }
        if (Clock::now() >= expires) {
            previous = Json();
            if (phase == "done") {
                phase = "idle";
                status = "Reading expired";
            }
        }
        if (exiting) return;
        if (pending.is_null()) continue;
        auto job = std::exchange(pending, Json());
        Stop stop{&generation, submitted};
        lock.unlock();
        try {
            execute(std::move(job), stop);
        } catch (...) {
            update("error", "Invalid request or insufficient memory");
        }
        lock.lock();
        if (stop() && phase != "idle") {
            phase = "stopped";
            status = "Stopped · external settlement unknown";
        }
        busy = false;
    }
}

void Capture::execute(Json job, Stop stop) {
    if (stop()) return;
    Json base;
    {
        std::lock_guard lock(mutex);
        if (instance.empty()) instance = uniqueId();
        base = {{"v", 1}, {"instance_id", instance}, {"operation_id", uniqueId()}};
        if (!session.empty()) base["session"] = session;
    }
    base["op"] = "discover";
    auto owner = exchange(base, stop, 3s);
    if (stop()) return;
    {
        std::lock_guard lock(mutex);
        if (stop()) return;
        if (!owner.ok || owner.session != session) previous = Json();
        catalog = owner.catalog;
        session = owner.session;
        if (!owner.ok) instance.clear();
    }
    if (!owner.ok) return update("error", owner.error);
    base["session"] = owner.session;
    auto action = text(job, "action");
    if (action == "discover") return update("ready", "Connected · local owner");
    auto model = text(job, "audio_model");
    std::string provider;
    if (!model.empty()) {
        const Json* selection = nullptr;
        for (const auto& row : owner.catalog["models"]) {
            if (text(row, "id") != model) continue;
            if (selection) return update("error", "Ambiguous model selection");
            selection = &row;
        }
        if (!selection || modelKind(*selection) == ModelKind::Unavailable)
            return update("error", "Model unavailable · refresh choices");
        if (modelKind(*selection) == ModelKind::External) provider = text(*selection, "provider");
    }
    const bool external = !provider.empty();
    if (action == "warm") {
        if (external) return update("error", "External models cannot be loaded here");
        Json request = base;
        request["op"] = "warm";
        if (!model.empty()) request["audio_model"] = model;
        update("warming", "Loading local model…");
        auto reply = exchange(request, stop, 240s);
        if (stop()) {
            base["op"] = "cancel";
            exchange(base, {}, 300ms);
            return;
        }
        return update(reply.ok ? "ready" : "error", reply.ok ? "Model ready" : reply.error);
    }
    const int seconds = job.value("seconds", 10);
    const int rate = sampleRate.load();
    auto source = text(job, "source");
    auto direction = text(job, "direction");
    if (seconds < 1 || seconds > 30 || rate < 8000 || rate > 192000 ||
        (source != "A" && source != "B" && source != "AB") ||
        (direction != "next" && direction != "last" && direction != "live"))
        return update("error", "Invalid capture settings");
    if (external) {
        if (source == "AB" || job.contains("group_id") || rate > 48000 ||
            text(job, "route_preset") != "basic" || !text(job, "listening_mode").empty())
            return update("error", "External listening needs General, one bus and at most 48 kHz");
        if (!job.value("allow_external_audio", false) || !job.value("allow_speech", false))
            return update("error", "Confirm audio and possible speech for this listen");
        if (!job.value("allow_external_text", false)) job.erase("focus_question");
    }
    if (job.contains("focus_question") && text(job, "focus_question", external ? 1800 : 2048).empty())
        return update("error", external ? "Shorten the question to 1800 UTF-8 bytes"
                                        : "Shorten the question to 2048 UTF-8 bytes");
    if (!job.value("consent_granted", false)) return update("error", "Listen requires consent");
    Window w{};
    w.rate = rate;
    w.generation = stop.expected;
    w.frames = rate * seconds;
    w.limit = blockLimit.load();
    w.live = direction == "live";
    w.last = direction == "last";
    w.linked = job.contains("group_id");
    Json request = base;
    request.update({{"op", "prepare"},
                    {"sample_rate", rate},
                    {"seconds", seconds},
                    {"consent_granted", true},
                    {"buses", Json::array()},
                    {"route_preset", job.value("route_preset", "basic")}});
    if (external) {
        request["allow_external_audio"] = true;
        request["allow_speech"] = true;
        if (job.value("allow_external_text", false)) request["allow_external_text"] = true;
    }
    if (w.linked) {
        auto id = text(job, "group_id", 64);
        int size = job.value("group_size", 0);
        int slot = job.value("group_slot", 0);
        w.target = job.at("start_sample").get<int64_t>();
        if (id.size() < 8 ||
            id.find_first_not_of("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_") !=
                id.npos ||
            size < 2 || size > 8 || slot < 1 || slot > size || source == "AB" || w.last || w.live)
            return update("error", "Set a shared group code, slot, size and Next start sample");
        for (auto key : {"group_id", "group_size", "group_slot", "start_sample"})
            request[key] = job.at(key);
    }
    for (int b = 0; b < 2; ++b) {
        if (source.find(buses[b]) == source.npos) continue;
        w.channels[b] = widths[b].load();
        if (!w.channels[b]) return update("error", b ? "B not routed" : "A not routed");
        request["buses"].push_back(buses[b]);
        request["channels"][buses[b]] = w.channels[b];
    }
    for (auto key : {"audio_model", "listening_mode", "focus_question"})
        if (!text(job, key, 2048).empty()) request[key] = job.at(key);
    size_t bytes = size_t(w.channels[0] + w.channels[1]) * w.frames * sizeof(float);
    if (bytes > 48u * 1024 * 1024) return update("error", "Shorten this capture");
    Reservation reservation(bytes);
    if (!reservation.bytes) return update("error", "Capture budget full · shorten duration");
    for (int b = 0; b < 2; ++b)
        w.audio[b].resize(w.channels[b] * w.frames);
    if (stop() || offline || bypass) return update("error", "Offline or bypassed");
    auto requestedAt = Clock::now();
    update("preparing", "Checking listening permissions…");
    auto grant = exchange(request, stop, 10s);
    base["op"] = "cancel";
    auto cancel = [&](std::string error) {
        exchange(base, {}, 350ms);
        update("error", std::move(error));
    };
    if (stop()) return cancel("Stopped");
    if (!grant.ok) return cancel(grant.error);
    w.deadline = requestedAt + std::chrono::seconds(std::min(115, grant.ticketSeconds));
    base["ticket"] = grant.ticket;
    auto checkSession = Clock::now() + 5s;
    published = &w;
    Progress shown = Progress::waiting;
    bool sessionLost = false;
    try {
        // The host may issue the very first block as soon as it sees waiting.
        update("waiting", w.live     ? "Waiting for live input"
                          : w.linked ? "Waiting for shared project sample"
                                     : "Waiting for playback");
        while (!stop() && Clock::now() < w.deadline && !finishLast) {
            auto state = w.progress.load();
            if (state >= Progress::complete) break;
            if (state != shown) {
                shown = state;
                if (state == Progress::armed)
                    update("armed", "Last armed · rolling in memory");
                else
                    update("capturing",
                           w.last ? "Filling Last · rolling in memory" : "Listening to " + source + "…");
            }
            if (Clock::now() >= checkSession) {
                auto probe = base;
                probe.erase("ticket");
                probe["op"] = "discover";
                auto fresh = exchange(probe, stop, 2s);
                if (!fresh.ok || fresh.session != owner.session) {
                    sessionLost = true;
                    break;
                }
                checkSession = Clock::now() + 5s;
            }
            std::this_thread::sleep_for(3ms);
        }
    } catch (...) {
        detach();
        throw;
    }
    detach();
    if (stop()) return cancel("Stopped");
    if (sessionLost) {
        {
            std::lock_guard lock(mutex);
            previous = catalog = Json();
            session.clear();
            instance.clear();
        }
        return cancel("Owner session changed · capture discarded");
    }
    if (Clock::now() >= w.deadline) return cancel("Capture expired");
    switch (w.progress.load()) {
    case Progress::complete:
    case Progress::armed:
        break;
    case Progress::missed:
        return cancel("Group start missed · choose a later sample");
    case Progress::overflow:
        return cancel("Block overflow · capture discarded");
    case Progress::disconnected:
        return cancel("Input disconnected · capture discarded");
    default:
        return cancel("Transport gap · listen again");
    }
    Json transfer = base;
    transfer["op"] = "listen";
    transfer["epoch"] = w.epoch;
    if (!w.live) transfer["start_sample"] = w.start;
    std::string silent;
    for (int b = 0; b < 2; ++b) {
        auto& audio = w.audio[b];
        if (audio.empty()) continue;
        if (w.cursor) std::rotate(audio.begin(), audio.begin() + w.cursor * w.channels[b], audio.end());
        if (std::all_of(audio.begin(), audio.end(), [](float x) { return x == 0; }))
            silent += std::string(" · No sound in ") + buses[b];
        transfer["audio"][buses[b]] = encode(audio);
    }
    w.wipe();
    update("processing", (external ? "Submitting to " + provider : std::string("Processing")) + silent);
    if (stop()) return cancel("Stopped");
    auto answer = exchange(std::move(transfer), stop, 240s);
    if (stop()) return cancel("Stopped");
    if (!answer.ok) return cancel(answer.error);
    std::lock_guard lock(mutex);
    if (stop()) return;
    previous = {{"reading", answer.reading},
                {"outcome", answer.outcome},
                {"evidence", answer.evidence},
                {"model_id", answer.model},
                {"provider", provider},
                {"seconds", seconds},
                {"source", source},
                {"silence", silent},
                {"start_sample", w.live ? Json(nullptr) : Json(w.start)},
                {"rate", rate}};
    expires = Clock::now() + 5min;
    phase = "done";
    status = (answer.outcome.empty() ? "Complete" : answer.outcome) + silent;
    if (external) status += " · Audio sent to " + provider;
}
} // namespace oida
