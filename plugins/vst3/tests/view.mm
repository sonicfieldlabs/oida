#import <Cocoa/Cocoa.h>
#include "pluginterfaces/vst/ivsteditcontroller.h"
#include "pluginterfaces/gui/iplugview.h"
#include <stdexcept>

using namespace Steinberg;
using namespace Steinberg::Vst;
#define REQUIRE(c)                                                                                           \
    do {                                                                                                     \
        if (!(c)) throw std::runtime_error("View check failed: " #c);                                        \
    } while (0)

void testView(IEditController* controller, bool multi, bool withReading) {
    @autoreleasepool {
        [NSApplication sharedApplication];
        auto parent = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, 900, 610)];
        for (int pass = 0; pass < 2; ++pass) {
            auto editor = owned(controller->createView(ViewType::kEditor));
            REQUIRE(editor && editor->canResize() == kResultTrue);
            REQUIRE(editor->isPlatformTypeSupported(kPlatformTypeNSView) == kResultTrue);
            REQUIRE(editor->attached((__bridge void*)parent, kPlatformTypeNSView) == kResultOk);
            REQUIRE(parent.subviews.count == 1);
            auto panel = parent.subviews.firstObject;
            ViewRect size(0, 0, pass ? 900 : 10, pass ? 610 : 10);
            REQUIRE(editor->checkSizeConstraint(&size) == kResultTrue);
            REQUIRE(editor->onSize(&size) == kResultTrue);
            [panel layoutSubtreeIfNeeded];
            REQUIRE(size.getWidth() >= 670 && size.getHeight() >= 430);
            REQUIRE(panel.frame.size.width == size.getWidth() && panel.frame.size.height == size.getHeight());
            NSButton *question = nil, *identity = nil, *listen = nil, *link = nil;
            NSTextField* focus = nil;
            NSPopUpButton *input = nil, *model = nil, *duration = nil;
            NSButton *audio = nil, *speech = nil, *text = nil, *load = nil, *evidence = nil;
            NSTextView* reading = nil;
            for (NSView* view in panel.subviews) {
                if ([view isKindOfClass:NSButton.class]) {
                    NSButton* b = (NSButton*)view;
                    if ([b.title isEqual:@"+ Question"]) question = b;
                    if ([b.title isEqual:@"LISTENING.md"]) identity = b;
                    if ([b.title isEqual:@"Link…"]) link = b;
                    if ([b.title isEqual:@"Listen"]) listen = b;
                    if ([b.title isEqual:@"Send audio once"]) audio = b;
                    if ([b.title isEqual:@"Allow possible speech"]) speech = b;
                    if ([b.title isEqual:@"Share question and identity"]) text = b;
                    if ([b.title isEqual:@"Load"]) load = b;
                    if ([b.title isEqual:@"Evidence"]) evidence = b;
                }
                if ([view isKindOfClass:NSTextField.class] &&
                    [((NSTextField*)view).placeholderString hasPrefix:@"Optional question"])
                    focus = (NSTextField*)view;
                if ([view isKindOfClass:NSPopUpButton.class] &&
                    [((NSPopUpButton*)view).accessibilityLabel isEqual:@"Input"])
                    input = (NSPopUpButton*)view;
                if ([view isKindOfClass:NSPopUpButton.class] &&
                    [((NSPopUpButton*)view).accessibilityLabel isEqual:@"Audio model"])
                    model = (NSPopUpButton*)view;
                if ([view isKindOfClass:NSPopUpButton.class] &&
                    [((NSPopUpButton*)view).accessibilityLabel isEqual:@"Duration in seconds"])
                    duration = (NSPopUpButton*)view;
                if ([view isKindOfClass:NSScrollView.class]) reading = ((NSScrollView*)view).documentView;
            }
            REQUIRE(question && identity && listen && focus && link && input);
            REQUIRE(audio && speech && text && model && load && evidence && reading);
            REQUIRE(audio.hidden && speech.hidden && text.hidden);
            if (withReading) {
                REQUIRE([reading.string isEqual:@"Synthetic reading"] && !evidence.hidden);
                [evidence performClick:nil];
                REQUIRE([reading.string containsString:@"Native samples checked"]);
                REQUIRE(model.numberOfItems == 3 && model.indexOfSelectedItem == 0);
                [model selectItemAtIndex:2];
                [model sendAction:model.action to:model.target];
                REQUIRE(!audio.hidden && !speech.hidden && !text.hidden);
                REQUIRE(!listen.enabled && !load.enabled && !text.state);
                [audio performClick:nil];
                REQUIRE(!listen.enabled);
                [speech performClick:nil];
                REQUIRE(listen.enabled && !text.state);
                [panel layoutSubtreeIfNeeded];
            }
            if (withReading) {
                [model selectItemAtIndex:0];
                [model sendAction:model.action to:model.target];
                REQUIRE(!audio.state && !speech.state && !text.state);
                REQUIRE(audio.hidden && speech.hidden && text.hidden);
            }
            REQUIRE(input.isHidden == !multi && input.numberOfItems == (multi ? 3 : 1));
            REQUIRE(focus.hidden && !focus.stringValue.length);
            [question performClick:nil];
            REQUIRE(!focus.hidden);
            focus.stringValue = @"A private question";
            [question performClick:nil];
            REQUIRE(focus.hidden && !focus.stringValue.length);
            [link performClick:nil];
            REQUIRE([link.title isEqual:@"Unlink"]);
            [link performClick:nil];
            REQUIRE([link.title isEqual:@"Link…"]);
            if (withReading && pass == 1) {
                // Submit through the real UI. The synthetic peer must receive
                // audio/speech permission once, with neither text nor focus.
                REQUIRE(duration);
                [duration selectItemAtIndex:0];
                [duration sendAction:duration.action to:duration.target];
                [model selectItemAtIndex:2];
                [model sendAction:model.action to:model.target];
                [audio performClick:nil];
                [speech performClick:nil];
                [question performClick:nil];
                focus.stringValue = @"Never forward this";
                [listen performClick:nil];
                REQUIRE(focus.hidden && !focus.stringValue.length);
                REQUIRE(!audio.state && !speech.state && !text.state);
                REQUIRE([listen.title isEqual:@"Stop"]);
            }
            REQUIRE(editor->removed() == kResultOk);
            REQUIRE(!parent.subviews.count);
        }
    }
}
