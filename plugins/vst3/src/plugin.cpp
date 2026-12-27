#include "plugin.h"
#include "pluginterfaces/base/ibstream.h"
#include "pluginterfaces/vst/ivstparameterchanges.h"
#include "public.sdk/source/vst/utility/stringconvert.h"
#include <cmath>
#include <string_view>

namespace oida {
namespace {
Json preferences(const Json& j) {
    int seconds = j.is_object() && j.contains("seconds") && j["seconds"].is_number_integer()
                      ? j["seconds"].get<int>()
                      : 10;
    if (seconds != 1 && seconds != 5 && seconds != 10 && seconds != 15 && seconds != 30) seconds = 10;
    auto preset = text(j, "route_preset", 64);
    if (preset.empty() || preset.find_first_not_of("abcdefghijklmnopqrstuvwxyz0123456789_-") != preset.npos)
        preset = "basic";
    Json out = {{"seconds", seconds}, {"route_preset", preset}};
    for (auto key : {"alias", "alias_b"}) {
        auto label = text(j, key, 96);
        if (label.find_first_of("/\\:\r\n") != label.npos || label.starts_with("~")) label.clear();
        out[key] = label;
    }
    return out;
}
bool readState(IBStream* stream, Json& prefs, bool& bypass) {
    if (!stream) return false;
    uint32 size = 0;
    int32 got = 0;
    if (stream->read(&size, 4, &got) != kResultOk || got != 4 || size > 1024 || !size) return false;
    std::string s(size, 0);
    if (stream->read(s.data(), int32(size), &got) != kResultOk || got != int32(size)) return false;
    auto j = Json::parse(s, nullptr, false);
    if (!j.is_object() || j["version"] != 1 || !j["bypass"].is_boolean()) return false;
    prefs = preferences(j);
    bypass = j["bypass"];
    return true;
}
Json payload(IMessage* m) {
    const void* ptr = nullptr;
    uint32 size = 0;
    if (!m->getAttributes() || m->getAttributes()->getBinary("json", ptr, size) != kResultOk || !ptr ||
        !size || size > 512 * 1024)
        return {};
    const auto* p = static_cast<const char*>(ptr);
    return Json::parse(p, p + size, nullptr, false);
}
bool send(ComponentBase& sender, const char* name, const Json& data) {
    auto message = owned(sender.allocateMessage());
    if (!message || !message->getAttributes()) return false;
    message->setMessageID(name);
    auto wire = data.dump();
    if (message->getAttributes()->setBinary("json", wire.data(), uint32(wire.size())) != kResultOk)
        return false;
    return sender.sendMessage(message) == kResultOk;
}
template <class T> void pass(ProcessData& d, bool active) noexcept {
    if (!d.outputs || d.numOutputs < 1 || d.numSamples <= 0) return;
    auto& out = d.outputs[0];
    auto* in = active && d.inputs && d.numInputs ? &d.inputs[0] : nullptr;
    T** dst;
    T** src;
    if constexpr (std::is_same_v<T, float>) {
        dst = out.channelBuffers32;
        src = in ? in->channelBuffers32 : nullptr;
    } else {
        dst = out.channelBuffers64;
        src = in ? in->channelBuffers64 : nullptr;
    }
    out.silenceFlags = in ? in->silenceFlags : 0;
    if (!dst) return;
    for (int c = 0; c < out.numChannels && c < 2; ++c) {
        if (!dst[c]) continue;
        if (!src || c >= in->numChannels || !src[c]) {
            std::memset(dst[c], 0, sizeof(T) * d.numSamples);
            out.silenceFlags |= uint64(1) << c;
        } else if (src[c] != dst[c]) {
            std::memmove(dst[c], src[c], sizeof(T) * d.numSamples);
        }
    }
}
} // namespace

Processor::Processor(bool m, const FUID& id) : multi(m), prefs(preferences({})) {
    setControllerClass(id);
    processContextRequirements.needTransportState().needContinousTimeSamples().needCycleMusic();
}
tresult Processor::initialize(FUnknown* context) {
    if (AudioEffect::initialize(context) != kResultOk) return kResultFalse;
    addAudioInput(STR16("A"), SpeakerArr::kStereo);
    if (multi) addAudioInput(STR16("B"), SpeakerArr::kStereo, kAux, 0);
    addAudioOutput(STR16("A"), SpeakerArr::kStereo);
    return kResultOk;
}
tresult Processor::terminate() {
    capture.reset();
    return AudioEffect::terminate();
}
void Processor::configure() {
    double rate = processSetup.sampleRate;
    capture.configure(rate >= 8000 && rate <= 192000 && rate == std::floor(rate) ? int(rate) : 0,
                      processSetup.maxSamplesPerBlock, enabled[0] ? widths[0] : 0, enabled[1] ? widths[1] : 0,
                      processSetup.processMode == kRealtime);
}
tresult Processor::setBusArrangements(SpeakerArrangement* ins, int32 n, SpeakerArrangement* outs, int32 m) {
    if (!ins || !outs || n < 1 || n > (multi ? 2 : 1) || m != 1 || outs[0] != ins[0]) return kResultFalse;
    for (int b = 0; b < n; ++b)
        if (ins[b] != SpeakerArr::kMono && ins[b] != SpeakerArr::kStereo) return kResultFalse;
    auto result = AudioEffect::setBusArrangements(ins, n, outs, m);
    if (result == kResultOk) {
        for (int b = 0; b < n; ++b)
            widths[b] = ins[b] == SpeakerArr::kMono ? 1 : 2;
        if (n == 1) enabled[1] = false;
        configure();
    }
    return result;
}
tresult Processor::activateBus(MediaType type, BusDirection dir, int32 i, TBool active) {
    auto r = AudioEffect::activateBus(type, dir, i, active);
    if (r == kResultOk && type == kAudio && dir == kInput && i >= 0 && i < 2) {
        enabled[i] = active;
        configure();
    }
    return r;
}
tresult Processor::canProcessSampleSize(int32 size) {
    return size == kSample32 || size == kSample64 ? kResultTrue : kResultFalse;
}
tresult Processor::setupProcessing(ProcessSetup& setup) {
    auto r = AudioEffect::setupProcessing(setup);
    if (r == kResultOk) configure();
    return r;
}
tresult Processor::setActive(TBool active) {
    if (!active) capture.invalidate();
    return AudioEffect::setActive(active);
}
tresult Processor::setProcessing(TBool active) {
    if (!active) capture.invalidate();
    return kResultOk;
}
tresult Processor::process(ProcessData& data) {
    if (auto changes = data.inputParameterChanges) {
        for (int i = 0; i < changes->getParameterCount(); ++i) {
            auto queue = changes->getParameterData(i);
            if (!queue || queue->getParameterId() != bypassId) continue;
            for (int j = 0; j < queue->getPointCount(); ++j) {
                int32 at;
                ParamValue value;
                if (queue->getPoint(j, at, value) == kResultOk) {
                    capture.bypass = value >= 0.5;
                    if (value >= 0.5) capture.invalidate();
                }
            }
        }
    }
    capture.process(data);
    if (data.symbolicSampleSize == kSample64)
        pass<double>(data, enabled[0]);
    else
        pass<float>(data, enabled[0]);
    return kResultOk;
}
tresult Processor::getState(IBStream* stream) {
    if (!stream) return kInvalidArgument;
    Json j = prefs;
    j["version"] = 1;
    j["bypass"] = capture.bypass.load();
    auto s = j.dump();
    uint32 size = uint32(s.size());
    int32 count = 0;
    return stream->write(&size, 4, &count) == kResultOk && count == 4 &&
                   stream->write(s.data(), int32(size), &count) == kResultOk && count == int32(size)
               ? kResultOk
               : kResultFalse;
}
tresult Processor::setState(IBStream* stream) {
    bool bypass;
    if (!readState(stream, prefs, bypass)) return kResultFalse;
    capture.reset();
    capture.bypass = bypass;
    return kResultOk;
}
tresult Processor::notify(IMessage* message) {
    if (!message || !message->getMessageID()) return kInvalidArgument;
    if (std::strcmp(message->getMessageID(), "oida.control")) return AudioEffect::notify(message);
    try {
        auto j = payload(message);
        if (!j.is_object()) return kInvalidArgument;
        if (text(j, "action") == "preferences")
            prefs = preferences(j);
        else
            capture.action(j);
        return send(*this, "oida.snapshot", capture.snapshot()) ? kResultOk : kResultFalse;
    } catch (...) {
        return kResultFalse;
    }
}

Controller::Controller(bool m) : multi(m), prefs(preferences({})), state(Json::object()) {}
tresult Controller::initialize(FUnknown* context) {
    if (EditController::initialize(context) != kResultOk) return kResultFalse;
    parameters.addParameter(STR16("Bypass"), nullptr, 1, 0,
                            ParameterInfo::kCanAutomate | ParameterInfo::kIsBypass, bypassId);
    return kResultOk;
}
tresult Controller::getParamValueByString(ParamID tag, TChar* value, ParamValue& normalized) {
    if (!value) return kInvalidArgument;
    if (tag == bypassId) {
        if (std::basic_string_view<TChar>(value) == STR16("On")) {
            normalized = 1.0;
            return kResultTrue;
        }
        if (std::basic_string_view<TChar>(value) == STR16("Off")) {
            normalized = 0.0;
            return kResultTrue;
        }
    }
    return EditController::getParamValueByString(tag, value, normalized);
}
tresult Controller::setComponentState(IBStream* stream) {
    bool bypass;
    if (!readState(stream, prefs, bypass)) return kResultFalse;
    state = Json::object();
    ++stateRevision;
    return setParamNormalized(bypassId, bypass ? 1 : 0);
}
tresult Controller::setChannelContextInfos(IAttributeList* list) {
    if (!list) return kInvalidArgument;
    String128 name{};
    int64 index;
    track.clear();
    if (list->getString(ChannelContext::kChannelNameKey, name, sizeof(name)) == kResultOk)
        track = Vst::StringConvert::convert(name, 127);
    if (list->getInt(ChannelContext::kChannelIndexKey, index) == kResultOk)
        track = std::to_string(index) + "  " + track;
    return kResultOk;
}
bool Controller::command(Json j) {
    if (text(j, "action") == "preferences") {
        prefs = preferences(j);
        setDirty(true);
    }
    if (send(*this, "oida.control", j)) return true;
    state = {{"status", "Host connection unavailable · audio passes through"}};
    return false;
}
tresult Controller::notify(IMessage* message) {
    if (!message || !message->getMessageID()) return kInvalidArgument;
    if (std::strcmp(message->getMessageID(), "oida.snapshot")) return EditController::notify(message);
    auto j = payload(message);
    if (!j.is_object()) return kInvalidArgument;
    state = std::move(j);
    return kResultOk;
}
IPlugView* Controller::createView([[maybe_unused]] FIDString name) {
#ifdef __APPLE__
    if (name && !std::strcmp(name, ViewType::kEditor)) return createNativeEditor(this);
#endif
    return nullptr;
}
} // namespace oida
