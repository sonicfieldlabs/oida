#pragma once
#include "capture.h"
#include "public.sdk/source/vst/vstaudioeffect.h"
#include "public.sdk/source/vst/vsteditcontroller.h"
#include "pluginterfaces/vst/ivstchannelcontextinfo.h"

namespace oida {
using namespace Steinberg;
using namespace Steinberg::Vst;
constexpr ParamID bypassId = 1;

class Processor final : public AudioEffect {
  public:
    Processor(bool multi, const FUID& controller);
    tresult PLUGIN_API initialize(FUnknown*) override;
    tresult PLUGIN_API terminate() override;
    tresult PLUGIN_API setBusArrangements(SpeakerArrangement*, int32, SpeakerArrangement*, int32) override;
    tresult PLUGIN_API activateBus(MediaType, BusDirection, int32, TBool) override;
    tresult PLUGIN_API setupProcessing(ProcessSetup&) override;
    tresult PLUGIN_API setActive(TBool) override;
    tresult PLUGIN_API setProcessing(TBool) override;
    tresult PLUGIN_API canProcessSampleSize(int32 size) override;
    tresult PLUGIN_API process(ProcessData&) override;
    tresult PLUGIN_API setState(IBStream*) override;
    tresult PLUGIN_API getState(IBStream*) override;
    tresult PLUGIN_API notify(IMessage*) override;

  private:
    void configure();
    bool multi;
    bool enabled[2]{true, false};
    int widths[2]{2, 2};
    Capture capture;
    Json prefs;
};

class Controller final : public EditController, public ChannelContext::IInfoListener {
  public:
    explicit Controller(bool multi);
    tresult PLUGIN_API initialize(FUnknown*) override;
    tresult PLUGIN_API setComponentState(IBStream*) override;
    tresult PLUGIN_API getParamValueByString(ParamID, TChar*, ParamValue&) override;
    tresult PLUGIN_API setChannelContextInfos(IAttributeList*) override;
    IPlugView* PLUGIN_API createView(FIDString) override;
    tresult PLUGIN_API notify(IMessage*) override;
    DEFINE_INTERFACES
    DEF_INTERFACE(ChannelContext::IInfoListener)
    END_DEFINE_INTERFACES(EditController)
    REFCOUNT_METHODS(EditController)

    bool command(Json);
    bool multi;
    uint64_t stateRevision = 0;
    std::string track;
    Json prefs, state;
};
#ifdef __APPLE__
IPlugView* createNativeEditor(Controller*);
#endif
} // namespace oida
