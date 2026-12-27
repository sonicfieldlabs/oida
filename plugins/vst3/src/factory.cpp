#include "plugin.h"
#include "public.sdk/source/main/pluginfactory.h"

namespace {
using namespace Steinberg;
#if OIDA_MULTI
#define INSERT_NAME "Oída Multi"
const FUID processorId(0xC137210F, 0x212D4719, 0xB6288C91, 0x9B02333F);
const FUID controllerId(0xAFC61B24, 0x908C431F, 0x9D6593B5, 0xF7AA873D);
#else
#define INSERT_NAME "Oída"
const FUID processorId(0xA811CB04, 0x647A4B4B, 0xBD6577D7, 0x0CCF2671);
const FUID controllerId(0xB66390BA, 0xA6AD4FB4, 0xA6849050, 0xCF41C365);
#endif

// Some hosts compare legacy UTF-8 class names against IPluginFactory3.
// The SDK default widens each byte instead of decoding multibyte names.
class Factory final : public CPluginFactory {
  public:
    using CPluginFactory::CPluginFactory;
    tresult PLUGIN_API getClassInfoUnicode(int32 index, PClassInfoW* info) override {
        auto result = CPluginFactory::getClassInfoUnicode(index, info);
        if (result == kResultOk) {
            constexpr auto name = OIDA_MULTI ? u"Oída Multi" : u"Oída";
            auto full = std::u16string(name) + (index ? u" Controller" : u"");
            std::copy_n(full.c_str(), full.size() + 1, info->name);
        }
        return result;
    }
};

FUnknown* makeProcessor(void*) {
    return static_cast<Vst::IAudioProcessor*>(new oida::Processor(OIDA_MULTI, controllerId));
}
FUnknown* makeController(void*) {
    return static_cast<Vst::IEditController*>(new oida::Controller(OIDA_MULTI));
}
} // namespace

BEGIN_FACTORY_CLASS(Factory, "Sonic Field", "https://sonicfield.org", "", PFactoryInfo::kUnicode)
DEF_CLASS2(INLINE_UID_FROM_FUID(processorId), PClassInfo::kManyInstances, kVstAudioEffectClass, INSERT_NAME,
           0, "Fx|Analyzer", "0.1.0", kVstVersionString, makeProcessor)
DEF_CLASS2(INLINE_UID_FROM_FUID(controllerId), PClassInfo::kManyInstances, kVstComponentControllerClass,
           INSERT_NAME " Controller", 0, "", "0.1.0", kVstVersionString, makeController)
END_FACTORY
