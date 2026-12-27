// Load the bundles as an independent host. This executable never links a
// processor implementation. Its only control channel is VST3 IConnectionPoint.
#include "json.hpp"
#include "pluginterfaces/base/funknownimpl.h"
#include "pluginterfaces/vst/ivstaudioprocessor.h"
#include "pluginterfaces/vst/ivsteditcontroller.h"
#include "pluginterfaces/vst/ivstprocesscontext.h"
#include "public.sdk/source/vst/hosting/module.h"
#include "public.sdk/source/vst/hosting/hostclasses.h"
#include "public.sdk/source/vst/hosting/parameterchanges.h"
#include "public.sdk/source/common/memorystream.h"
#include <array>
#include <chrono>
#include <iostream>
#include <thread>

using namespace std::chrono_literals;
using namespace Steinberg;
using namespace Steinberg::Vst;
using Json = nlohmann::json;
using VST3::Hosting::Module;
#define CHECK(x)                                                                                             \
    do {                                                                                                     \
        if (!(x)) throw std::runtime_error(std::string("line ") + std::to_string(__LINE__) + ": " + #x);     \
    } while (0)

#ifdef __APPLE__
void testView(IEditController*, bool, bool withReading = false);
#endif

struct Relay final : U::Implements<U::Directly<IConnectionPoint>> {
    Json state;
    IPtr<IConnectionPoint> destination;
    tresult PLUGIN_API connect(IConnectionPoint* peer) override {
        destination = peer;
        return kResultOk;
    }
    tresult PLUGIN_API disconnect(IConnectionPoint*) override {
        destination = nullptr;
        return kResultOk;
    }
    tresult PLUGIN_API notify(IMessage* m) override {
        const void* bytes = nullptr;
        uint32 size = 0;
        CHECK(m->getAttributes()->getBinary("json", bytes, size) == kResultOk);
        auto p = static_cast<const char*>(bytes);
        state = Json::parse(p, p + size);
        return destination->notify(m);
    }
};

struct Host {
    IPtr<HostApplication> app = owned(new HostApplication);
    IPtr<Relay> relay = owned(new Relay);
    IPtr<IComponent> component;
    IPtr<IAudioProcessor> audio;
    IPtr<IEditController> controller;
    IPtr<IConnectionPoint> processorPort, editorPort;
    bool multi;
    int a = 2, b = 0, rate = 48000, format = kSample32;
    bool active = false;
    int64 position = 0;

    Host(const Module::Ptr& module, bool multi) : multi(multi) {
        auto& factory = module->getFactory();
        auto classes = factory.classInfos();
        CHECK(classes.size() == 2 && classes[0].name() == (multi ? "Oída Multi" : "Oída"));
        component = factory.createInstance<IComponent>(classes[0].ID());
        CHECK(component && component->initialize(app) == kResultOk);
        CHECK(component->getBusCount(kAudio, kInput) == (multi ? 2 : 1));
        CHECK(component->getBusCount(kAudio, kOutput) == 1);
        TUID cid;
        CHECK(component->getControllerClassId(cid) == kResultOk);
        controller = factory.createInstance<IEditController>(VST3::UID(cid));
        CHECK(controller && controller->initialize(app) == kResultOk);
        audio = U::cast<IAudioProcessor>(component);
        processorPort = U::cast<IConnectionPoint>(component);
        editorPort = U::cast<IConnectionPoint>(controller);
        CHECK(audio && processorPort && editorPort);
        CHECK(audio->getLatencySamples() == 0 && audio->getTailSamples() == kNoTail);
        CHECK(relay->connect(editorPort) == kResultOk);
        CHECK(processorPort->connect(relay) == kResultOk);
        CHECK(editorPort->connect(processorPort) == kResultOk);
    }
    void suspend() {
        if (!active) return;
        audio->setProcessing(false);
        component->setActive(false);
        active = false;
    }
    ~Host() {
        suspend();
        editorPort->disconnect(processorPort);
        processorPort->disconnect(relay);
        relay->disconnect(editorPort);
        controller->terminate();
        component->terminate();
    }
    void setup(int hz = 48000, int width = 2, int side = 0, int bits = kSample32, int mode = kRealtime) {
        suspend();
        a = width;
        b = side;
        rate = hz;
        format = bits;
        SpeakerArrangement inputs[]{a == 1 ? SpeakerArr::kMono : SpeakerArr::kStereo,
                                    b == 1 ? SpeakerArr::kMono : SpeakerArr::kStereo};
        auto output = inputs[0];
        CHECK(audio->setBusArrangements(inputs, b ? 2 : 1, &output, 1) == kResultOk);
        CHECK(component->activateBus(kAudio, kInput, 0, true) == kResultOk);
        CHECK(component->activateBus(kAudio, kOutput, 0, true) == kResultOk);
        if (multi) CHECK(component->activateBus(kAudio, kInput, 1, b != 0) == kResultOk);
        ProcessSetup setup{mode, format, 2048, double(rate)};
        CHECK(audio->setupProcessing(setup) == kResultOk);
        CHECK(component->setActive(true) == kResultOk);
        CHECK(audio->setProcessing(true) == kResultOk);
        active = true;
        position = 0;
    }
    Json command(const Json& j) {
        HostMessage m;
        m.setMessageID("oida.control");
        auto s = j.dump();
        CHECK(m.getAttributes()->setBinary("json", s.data(), uint32(s.size())) == kResultOk);
        CHECK(processorPort->notify(&m) == kResultOk);
        return relay->state;
    }
    Json poll() { return command({{"action", "poll"}}); }
    Json waitFor(std::string phase, std::chrono::seconds timeout = 5s) {
        auto deadline = std::chrono::steady_clock::now() + timeout;
        Json state;
        do {
            state = poll();
            if (state.at("phase") == phase &&
                (state["busy"] == false || phase == "waiting" || phase == "armed" || phase == "processing" ||
                 phase == "capturing"))
                return state;
            if (!state.at("busy").get<bool>() && state.at("phase") == "error") break;
            std::this_thread::sleep_for(2ms);
        } while (std::chrono::steady_clock::now() < deadline);
        throw std::runtime_error("Expected " + phase + "; got " + state.dump());
    }
    void bypass(bool bypass) {
        ParameterChanges params(1);
        int32 index = 0;
        auto queue = params.addParameterData(1, index);
        CHECK(queue && queue->addPoint(0, bypass ? 1 : 0, index) == kResultOk);
        ProcessData d{};
        d.inputParameterChanges = &params;
        CHECK(audio->process(d) == kResultOk);
    }
    // Bit-exact dry signal including signed zero, irregular blocks, independent
    // B data and in-place aliasing. The Python peer checks every captured frame.
    template <class T>
    void block(int n, bool inplace = false, bool playing = true, int mode = kRealtime, int silence = 0,
               bool clock = true, bool swap = false, bool disabled = false, int64 continuous = -1) {
        std::array<T, 2050> l, r, bl, br, outL, outR;
        for (int i = 0; i < n; ++i) {
            auto t = position + i;
            T x = t % 97 == 0 ? T(-0.0) : T(t % 127) / 128;
            T y = t % 191 == 11 ? T(0.75) : T(-0.25);
            l[i] = swap ? y : x;
            r[i] = -l[i];
            bl[i] = swap ? x : y;
            br[i] = -bl[i];
            outL[i] = outR[i] = T(2);
        }
        auto dryL = l, dryR = r;
        T* main[]{l.data(), r.data()};
        T* aux[]{bl.data(), br.data()};
        T* out[]{outL.data(), outR.data()};
        AudioBusBuffers inputs[2]{}, output{};
        inputs[0].numChannels = output.numChannels = a;
        inputs[1].numChannels = b;
        inputs[0].silenceFlags = silence & 3;
        inputs[1].silenceFlags = silence >> 2;
        if constexpr (std::is_same_v<T, float>) {
            inputs[0].channelBuffers32 = main;
            inputs[1].channelBuffers32 = aux;
            output.channelBuffers32 = inplace ? main : out;
        } else {
            inputs[0].channelBuffers64 = main;
            inputs[1].channelBuffers64 = aux;
            output.channelBuffers64 = inplace ? main : out;
        }
        ProcessContext ctx{};
        ctx.state = playing ? ProcessContext::kPlaying : 0;
        if (continuous >= 0) {
            ctx.state |= ProcessContext::kContTimeValid | ProcessContext::kCycleActive;
            ctx.continousTimeSamples = continuous;
        }
        ctx.projectTimeSamples = position;
        ctx.sampleRate = rate;
        ProcessData d{};
        d.symbolicSampleSize = format;
        d.numSamples = n;
        d.processMode = mode;
        d.numInputs = b ? 2 : 1;
        d.numOutputs = 1;
        d.inputs = inputs;
        d.outputs = &output;
        d.processContext = clock ? &ctx : nullptr;
        CHECK(audio->process(d) == kResultOk);
        if (disabled) {
            dryL.fill(T(0));
            dryR.fill(T(0));
            CHECK(output.silenceFlags == uint64((1 << a) - 1));
        } else if (n)
            CHECK(output.silenceFlags == inputs[0].silenceFlags);
        CHECK(!memcmp((inplace ? main : out)[0], dryL.data(), n * sizeof(T)));
        if (a == 2) CHECK(!memcmp((inplace ? main : out)[1], dryR.data(), n * sizeof(T)));
        if (playing) position += n;
    }
    void play(int frames, int silence = 0, bool clock = true, bool swap = false) {
        while (frames > 0) {
            int n = std::min(509, frames);
            if (format == kSample32)
                block<float>(n, true, true, kRealtime, silence, clock, swap);
            else
                block<double>(n, false, true, kRealtime, silence, clock, swap);
            frames -= n;
        }
    }
};

Json listen(std::string source = "A", std::string direction = "next") {
    return {{"action", "listen"},      {"seconds", 1},           {"source", source}, {"direction", direction},
            {"consent_granted", true}, {"route_preset", "basic"}};
}

void integrity(Host& host) {
    for (int rate : {44100, 48000, 88200, 96000, 192000})
        for (int a : {1, 2})
            for (int bits : {kSample32, kSample64})
                for (int mode : {kRealtime, kOffline, kPrefetch}) {
                    host.setup(rate, a, host.multi ? 3 - a : 0, bits, mode);
                    for (int n : {0, 1, 32, 63, 127, 256, 509, 1024, 2048})
                        for (bool inplace : {true, false}) {
                            if (bits == kSample32)
                                host.block<float>(n, inplace, true, mode, inplace ? 1 : 0);
                            else
                                host.block<double>(n, inplace, true, mode, inplace ? 1 : 0);
                        }
                }
    host.setup();
    CHECK(host.component->activateBus(kAudio, kInput, 0, false) == kResultOk);
    host.block<float>(73, false, true, kRealtime, 0, true, false, true);
    CHECK(host.component->activateBus(kAudio, kInput, 0, true) == kResultOk);
    host.bypass(true);
    host.block<float>(37);
    CHECK(host.command(listen())["phase"] == "error");
    host.bypass(false);
    host.block<float>(64, false, true, kOffline);
    CHECK(host.command(listen())["phase"] == "error");
    host.setup();
    CHECK(host.poll()["result"].is_null());
    std::cout << "Transparent signal matrix passed for " << (host.multi ? "Multi" : "single") << std::endl;
}

void captures(Host& host) {
    host.setup();
    host.command({{"action", "discover"}});
    CHECK(host.waitFor("ready")["catalog"]["identity_active"] == true);
    host.command({{"action", "warm"}, {"audio_model", "fixture"}});
    host.waitFor("ready");
    auto job = listen();
    job["audio_model"] = "remote";
    host.command(job);
    host.waitFor("error");
    job["audio_model"] = "fixture";
    job["focus_question"] = "A private test question";
    host.command(job);
    host.waitFor("waiting");
    host.block<float>(67, false, false);
    CHECK(host.poll()["phase"] == "waiting");
    host.position = 210;
    host.play(48031);
    auto answer = host.waitFor("done")["result"];
    CHECK(answer["reading"] == "Synthetic reading" && answer["start_sample"] == 210);
    CHECK(answer["evidence"] == "Native samples checked");
#ifdef __APPLE__
    testView(host.controller, false, true);
    host.waitFor("waiting");
    host.play(48000);
    answer = host.waitFor("done")["result"];
    CHECK(answer["provider"] == "codex");
#endif
    host.command({{"action", "preferences"},
                  {"seconds", 5},
                  {"alias", "Tone"},
                  {"alias_b", "/private/path"},
                  {"focus_question", "never serialize"}});
    MemoryStream state;
    CHECK(host.component->getState(&state) == kResultOk);
    auto saved = Json::parse(state.getData() + 4, state.getData() + state.getSize());
    CHECK(saved == Json({{"alias", "Tone"},
                         {"alias_b", ""},
                         {"seconds", 5},
                         {"version", 1},
                         {"route_preset", "basic"},
                         {"bypass", false}}));
    host.command(listen());
    host.waitFor("waiting");
    host.play(100);
    host.position -= 40;
    host.play(75);
    CHECK(host.waitFor("error")["result"] == answer);
    host.command(listen());
    host.waitFor("waiting");
    host.command({{"action", "stop"}});
    host.waitFor("stopped");
    host.command(listen());
    host.waitFor("waiting");
    host.block<float>(128, false, true, kOffline);
    host.waitFor("stopped");
    host.setup();
    host.command(listen());
    host.waitFor("waiting");
    host.play(100);
    host.bypass(true);
    host.waitFor("stopped");
    host.bypass(false);
    host.setup();
    host.command(listen());
    host.waitFor("waiting");
    host.block<float>(2049);
    CHECK(host.waitFor("error")["status"].get<std::string>().find("overflow") != std::string::npos);
    host.setup();
    // A cycle or skipped callback cannot silently join two intervals, even
    // when project time alone appears contiguous.
    host.command(listen());
    host.waitFor("waiting");
    host.block<float>(50, false, true, kRealtime, 0, true, false, false, 100);
    host.block<float>(50, false, true, kRealtime, 0, true, false, false, 220);
    host.waitFor("error");
    host.setup();
    host.command(listen("A", "last"));
    host.waitFor("waiting");
    host.play(48257);
    host.waitFor("armed");
    host.command({{"action", "submit_last"}});
    CHECK(host.waitFor("done")["result"]["start_sample"] == 257);
    host.setup();
    host.command(listen("A", "live"));
    host.waitFor("waiting");
    host.play(48000, 0, false);
    CHECK(host.waitFor("done")["result"]["start_sample"].is_null());
    for (auto bad : {"refused", "malformed"}) {
        job = listen();
        job["focus_question"] = bad;
        host.command(job);
        auto reply = host.waitFor("error");
        CHECK(reply.at("result").at("reading") == "Synthetic reading");
        CHECK(reply["status"] ==
              (std::string(bad) == "refused" ? "Withheld by fixture" : "Invalid owner reply"));
    }
    host.setup();
    job = listen();
    job["focus_question"] = "incomplete";
    host.command(job);
    host.waitFor("waiting");
    host.play(48000);
    auto incomplete = host.waitFor("error");
    CHECK(incomplete["status"] == "Inconsistent listening receipt");
    CHECK(incomplete["result"]["reading"] == "Synthetic reading");
    host.setup();
    job = listen();
    job["focus_question"] = "slow";
    host.command(job);
    host.waitFor("waiting");
    host.play(48000);
    host.waitFor("processing");
    std::this_thread::sleep_for(60ms);
    host.command({{"action", "stop"}});
    host.waitFor("stopped");
    host.command(listen());
    host.waitFor("waiting");
    host.play(48000);
    CHECK(host.waitFor("done")["result"]["start_sample"] == 48000);
    std::this_thread::sleep_for(200ms);
    CHECK(host.poll()["result"]["reading"] == "Synthetic reading");
    host.command(listen());
    host.waitFor("waiting");
    state.seek(0, IBStream::kIBSeekSet, nullptr);
    CHECK(host.component->setState(&state) == kResultOk);
    state.seek(0, IBStream::kIBSeekSet, nullptr);
    CHECK(host.controller->setComponentState(&state) == kResultOk);
    CHECK(host.poll()["result"].is_null());
    host.waitFor("idle");
    std::cout << "Next, Last, Live, stop, offline, bypass, gap, overflow and state passed" << std::endl;
}

void sidechain(Host& host) {
    host.setup();
    host.command(listen("AB"));
    CHECK(host.waitFor("error")["status"] == "B not routed");
    for (bool swap : {false, true}) {
        host.setup(48000, 2, 1, kSample64);
        auto job = listen("AB");
        if (swap) job["focus_question"] = "swapped";
        host.command(job);
        host.waitFor("waiting");
        host.play(48000, 0, true, swap);
        CHECK(host.waitFor("done")["result"]["source"] == "AB");
    }
    host.setup(48000, 1, 2, kSample32);
    auto job = listen("B");
    job["focus_question"] = "silent";
    host.command(job);
    host.waitFor("waiting");
    host.play(48000, 12);
    CHECK(host.waitFor("done")["status"].get<std::string>().find("No sound in B") != std::string::npos);
    host.command(listen("AB"));
    host.waitFor("waiting");
    host.play(100);
    host.setup(44100, 2, 2);
    host.waitFor("stopped");
    std::cout << "A/B routing, stereo and mono, swaps, silence, sample-rate changes passed" << std::endl;
}

void externalGrants(Host& host) {
    host.setup(48000, 2, 1);
    std::string id = "agent-" + std::string(64, 'a') + "-high";
    auto request = listen();
    request["audio_model"] = id;
    auto refuse = [&](Json job) {
        host.command(job);
        host.waitFor("error");
    };
    refuse(request);
    request["allow_external_audio"] = true;
    refuse(request);
    request["allow_speech"] = true;
    for (auto override : {Json{{"source", "AB"}}, Json{{"route_preset", "music"}}, Json{{"action", "warm"}},
                          Json{{"audio_model", id + "2"}}, Json{{"group_id", "fixture-project-04"}},
                          Json{{"listening_mode", "custom"}}}) {
        auto denied = request;
        denied.update(override);
        refuse(denied);
    }
    host.setup(96000);
    refuse(request);
    host.setup();
    for (bool shareText : {false, true}) {
        request["focus_question"] = shareText ? "Share this focus" : "Keep this local";
        if (shareText) request["allow_external_text"] = true;
        host.command(request);
        host.waitFor("waiting");
        host.play(48000);
        CHECK(host.waitFor("done")["result"]["provider"] == "codex");
        auto next = listen();
        next["audio_model"] = id;
        refuse(next);
        MemoryStream state;
        CHECK(host.component->getState(&state) == kResultOk);
        auto saved = std::string(state.getData() + 4, state.getSize() - 4);
        CHECK(saved.find("allow_") == saved.npos && saved.find("agent-") == saved.npos);
    }
    std::cout << "Synthetic one-shot external permission boundaries passed" << std::endl;
}

void grouped(const Module::Ptr& module) {
    std::vector<std::unique_ptr<Host>> group;
    for (int i = 1; i <= 3; ++i) {
        auto& h = *group.emplace_back(std::make_unique<Host>(module, false));
        h.setup();
        auto j = listen();
        j.update({{"group_id", "fixture-project-01"},
                  {"group_size", 3},
                  {"group_slot", i},
                  {"start_sample", 1093}});
        h.command(j);
        h.waitFor("waiting");
    }
    for (auto& h : group)
        h->play(50000);
    for (auto& h : group)
        CHECK(h->waitFor("done")["result"]["start_sample"] == 1093);
    auto missed = listen();
    missed.update(
        {{"group_id", "fixture-project-02"}, {"group_size", 3}, {"group_slot", 1}, {"start_sample", 1000}});
    group[0]->command(missed);
    group[0]->waitFor("waiting");
    group[0]->play(200);
    CHECK(group[0]->waitFor("error")["status"] == "Group start missed · choose a later sample");
    std::cout << "Three linked instances at exact shared offset passed" << std::endl;
}

int bridgeSmoke(int argc, char** argv) {
    CHECK(argc == 4 || argc == 5);
    auto socket = std::getenv("OIDA_DAW_SOCKET");
    auto enabled = std::getenv("OIDA_DAW_SMOKE");
    CHECK(socket && socket[0] == '/' && enabled && std::string(enabled) == "1");
    std::string preset = argv[3];
    CHECK((preset == "signal" && argc == 4) || (preset == "basic" && argc == 5));
    std::string why;
    auto module = Module::create(argv[2], why);
    if (!module) throw std::runtime_error(why);
    bool multi = module->getFactory().classInfos()[0].name() == "Oída Multi";
    Host host(module, multi);
    host.setup(48000, 2, multi ? 1 : 0);
    auto job = listen(multi ? "AB" : "A");
    job["seconds"] = 5;
    job["route_preset"] = preset;
    if (preset == "basic") job["audio_model"] = argv[4];
    host.command(job);
    host.waitFor("waiting", 20s);
    host.play(48000 * 5);
    auto result = host.waitFor("done", 250s).at("result");
    CHECK(!result.at("reading").get<std::string>().empty());
    result.erase("reading");
    result.erase("evidence");
    std::cout << result.dump() << std::endl;
    return 0;
}

int main(int argc, char** argv) try {
    if (argc > 1 && std::string(argv[1]) == "--bridge") return bridgeSmoke(argc, argv);
    CHECK(argc == 3 && std::getenv("OIDA_DAW_SOCKET") && std::getenv("OIDA_DAW_FIXTURE"));
    std::string why;
    auto one = Module::create(argv[1], why);
    if (!one) throw std::runtime_error(why);
    auto many = Module::create(argv[2], why);
    if (!many) throw std::runtime_error(why);
    Host single(one, false), multi(many, true);
    integrity(single);
    integrity(multi);
#ifdef __APPLE__
    testView(single.controller, false);
    testView(multi.controller, true);
#endif
    captures(single);
    sidechain(multi);
    grouped(one);
    externalGrants(multi);
    setenv("OIDA_DAW_SOCKET", "/does-not-exist/oida.sock", 1);
    single.setup();
    single.command(listen());
    single.waitFor("error");
    single.play(3000);
    std::cout << "Missing owner leaves audio intact" << std::endl;
    return 0;
} catch (const std::exception& e) {
    std::cerr << e.what() << '\n';
    return 1;
}
