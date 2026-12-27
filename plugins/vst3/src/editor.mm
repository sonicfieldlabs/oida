#import <Cocoa/Cocoa.h>
#include "plugin.h"

// Objective-C classes share the host's runtime even across different bundles.
#if OIDA_MULTI
#define OidaPanel SFLMultiInsertPanel
#else
#define OidaPanel SFLSingleInsertPanel
#endif

namespace {
using oida::Json;
using oida::text;
NSString* ns(const std::string& s) { return [NSString stringWithUTF8String:s.c_str()] ?: @""; }
std::string utf8(NSString* s) { return s.UTF8String ?: ""; }
NSString* value(NSPopUpButton* menu) { return menu.selectedItem.representedObject ?: @""; }
void add(NSPopUpButton* menu, NSString* title, NSString* key) {
    auto item = [[NSMenuItem alloc] initWithTitle:title action:nil keyEquivalent:@""];
    item.representedObject = key;
    [menu.menu addItem:item];
}
void select(NSPopUpButton* menu, NSString* key) {
    NSInteger index = [menu indexOfItemWithRepresentedObject:key];
    [menu selectItemAtIndex:index < 0 ? 0 : index];
}
NSURL* documentURL(NSString* raw) {
    auto url = [NSURLComponents componentsWithString:raw];
    if (![url.scheme isEqual:@"http"] || ![url.host isEqual:@"127.0.0.1"] || url.port.intValue < 1 ||
        url.port.intValue > 65535 || url.query || url.user || url.password || ![url.path isEqual:@"/"] ||
        ![url.fragment isEqual:@"settings-listening"])
        return nil;
    // Reconstruct a fixed loopback destination. Never open arbitrary owner or project URLs.
    return [NSURL URLWithString:[NSString stringWithFormat:@"http://127.0.0.1:%d/#settings-listening",
                                                           url.port.intValue]];
}
constexpr int minWidth = 670, minHeight = 430;
} // namespace

@interface OidaPanel : NSView <NSTextFieldDelegate> {
    oida::Controller* owner;
    uint64_t revision;
    NSTimer* timer;
    NSPopUpButton *preset, *model, *mode, *source, *duration, *direction;
    NSButton *listen, *connect, *load, *identity, *question, *evidence, *link, *disarm;
    NSTextField *alias, *aliasB, *details, *heading, *status, *focus, *group, *slot, *size, *sample, *hint;
    NSButton *shareAudio, *shareSpeech, *shareText;
    NSScrollView* reader;
    NSTextView* reading;
    NSView* card;
    Json catalog;
    BOOL openDocument, showEvidence, linked, clearRemoteWhenSettled, submittedText;
}
- (instancetype)initWithController:(oida::Controller*)controller frame:(NSRect)frame;
- (void)closePanel;
@end

@implementation OidaPanel
- (BOOL)isFlipped {
    return YES;
}
- (NSButton*)button:(NSString*)title action:(SEL)action {
    NSButton* b = [NSButton buttonWithTitle:title target:self action:action];
    b.bezelStyle = NSBezelStyleRounded;
    b.accessibilityLabel = title;
    [self addSubview:b];
    return b;
}
- (NSButton*)permission:(NSString*)title {
    auto b = [NSButton checkboxWithTitle:title target:self action:@selector(permissionChanged:)];
    b.font = [NSFont systemFontOfSize:12];
    b.state = NSControlStateValueOff;
    b.hidden = YES;
    [self addSubview:b];
    return b;
}
- (void)clearPermissions {
    for (NSButton* b in @[ shareAudio, shareSpeech, shareText ])
        b.state = NSControlStateValueOff;
}
- (void)permissionChanged:(id)sender {
    [self refresh:nil];
}
- (NSPopUpButton*)menu:(NSString*)label {
    NSPopUpButton* m = [[NSPopUpButton alloc] initWithFrame:NSZeroRect pullsDown:NO];
    m.target = self;
    m.action = @selector(changed:);
    m.accessibilityLabel = label;
    m.autoenablesItems = NO;
    [self addSubview:m];
    return m;
}
- (NSTextField*)field:(NSString*)placeholder {
    auto f = [NSTextField textFieldWithString:@""];
    f.placeholderString = placeholder;
    f.delegate = self;
    f.accessibilityLabel = placeholder;
    f.bezelStyle = NSTextFieldRoundedBezel;
    f.lineBreakMode = NSLineBreakByTruncatingTail;
    f.usesSingleLineMode = YES;
    [self addSubview:f];
    return f;
}
- (NSTextField*)label:(CGFloat)pointSize {
    auto label = [NSTextField labelWithString:@""];
    label.font = [NSFont systemFontOfSize:pointSize weight:NSFontWeightMedium];
    label.textColor = NSColor.secondaryLabelColor;
    label.lineBreakMode = NSLineBreakByTruncatingTail;
    [self addSubview:label];
    return label;
}
- (instancetype)initWithController:(oida::Controller*)controller frame:(NSRect)frame {
    self = [super initWithFrame:frame];
    if (!self) return nil;
    owner = controller;
    revision = owner->stateRevision;
    self.wantsLayer = YES;
    self.layer.backgroundColor = NSColor.windowBackgroundColor.CGColor;
    card = [[NSView alloc] init];
    card.wantsLayer = YES;
    card.layer.cornerRadius = 13;
    card.layer.backgroundColor = NSColor.controlBackgroundColor.CGColor;
    [self addSubview:card];
    alias = [self field:@"Local track alias"];
    alias.stringValue = ns(text(owner->prefs, "alias"));
    source = [self menu:@"Input"];
    add(source, @"A", @"A");
    if (owner->multi) {
        add(source, @"B", @"B");
        add(source, @"Compare", @"AB");
    }
    source.hidden = !owner->multi;
    aliasB = [self field:@"B · local alias"];
    aliasB.hidden = !owner->multi;
    aliasB.stringValue = ns(text(owner->prefs, "alias_b"));
    link = [self button:@"Link…" action:@selector(toggleLink:)];
    identity = [self button:@"LISTENING.md" action:@selector(document:)];
    identity.image = [NSImage imageWithSystemSymbolName:@"doc.text"
                               accessibilityDescription:@"Listening identity"];
    identity.imagePosition = NSImageLeading;
    identity.toolTip = @"Edit the owner's shared listening identity. Changes apply to your next listen.";
    preset = [self menu:@"Listening preset"];
    add(preset, @"General", @"basic");
    add(preset, @"Signal", @"signal");
    auto initial = ns(text(owner->prefs, "route_preset"));
    if ([preset indexOfItemWithRepresentedObject:initial] < 0) add(preset, initial, initial);
    select(preset, initial);
    mode = [self menu:@"Listening mode"];
    add(mode, @"Default mode", @"");
    model = [self menu:@"Audio model"];
    add(model, @"Local default", @"");
    connect = [self button:@"Connect" action:@selector(discover:)];
    load = [self button:@"Load" action:@selector(load:)];
    shareAudio = [self permission:@"Send audio once"];
    shareSpeech = [self permission:@"Allow possible speech"];
    shareText = [self permission:@"Share question and identity"];
    shareText.toolTip = @"Optional. Without this grant, question and LISTENING.md stay local.";
    details = [self label:11];
    heading = [self label:12];
    heading.textColor = NSColor.labelColor;
    evidence = [self button:@"Evidence" action:@selector(toggleEvidence:)];
    reader = [[NSScrollView alloc] init];
    reader.hasVerticalScroller = YES;
    reader.autohidesScrollers = YES;
    reader.drawsBackground = NO;
    reading = [[NSTextView alloc] initWithFrame:NSMakeRect(0, 0, 480, 100)];
    reading.editable = NO;
    reading.selectable = YES;
    reading.richText = NO;
    reading.drawsBackground = NO;
    reading.font = [NSFont systemFontOfSize:16];
    reading.accessibilityLabel = @"Listening result";
    reading.textContainer.widthTracksTextView = YES;
    reading.autoresizingMask = NSViewWidthSizable;
    reading.verticallyResizable = YES;
    reading.maxSize = NSMakeSize(CGFLOAT_MAX, CGFLOAT_MAX);
    reader.documentView = reading;
    [self addSubview:reader];
    status = [self label:12];
    focus = [self field:@"Optional question · cleared after submission"];
    focus.hidden = YES;
    direction = [self menu:@"Capture direction"];
    add(direction, @"Next", @"next");
    add(direction, @"Last", @"last");
    add(direction, @"Live", @"live");
    direction.toolTip = @"Next follows playback. Last requires arming. Live uses this insert while stopped.";
    duration = [self menu:@"Duration in seconds"];
    for (int n : {1, 5, 10, 15, 30})
        add(duration, [NSString stringWithFormat:@"%d s", n], @(n).stringValue);
    select(duration, @(owner->prefs.value("seconds", 10)).stringValue);
    question = [self button:@"+ Question" action:@selector(toggleQuestion:)];
    disarm = [self button:@"Disarm" action:@selector(stop:)];
    listen = [self button:@"Listen" action:@selector(listen:)];
    listen.bezelColor = NSColor.controlAccentColor;
    listen.toolTip = @"Authorise this capture from the selected DAW buses";
    group = [self field:@"Shared project code (8–64 characters)"];
    slot = [self field:@"Slot"];
    size = [self field:@"Total"];
    sample = [self field:@"Start sample"];
    hint = [self label:11];
    hint.stringValue =
        @"Link only inserts in this project. Use a unique code, distinct slots and the same future sample.";
    for (NSView* v in @[ group, slot, size, sample, hint ])
        v.hidden = YES;
    [self refresh:nil];
    timer = [NSTimer scheduledTimerWithTimeInterval:0.18
                                             target:self
                                           selector:@selector(refresh:)
                                           userInfo:nil
                                            repeats:YES];
    return self;
}
- (void)viewDidChangeEffectiveAppearance {
    [super viewDidChangeEffectiveAppearance];
    self.layer.backgroundColor = NSColor.windowBackgroundColor.CGColor;
    card.layer.backgroundColor = NSColor.controlBackgroundColor.CGColor;
}
- (void)layout {
    [super layout];
    CGFloat w = self.bounds.size.width, h = self.bounds.size.height;
    CGFloat left = w - 258;
    alias.frame = NSMakeRect(17, 15, owner->multi ? (left - 131) * .55 : left - 21, 24);
    CGFloat ax = NSMaxX(alias.frame) + 7;
    source.frame = NSMakeRect(ax, 12, 103, 30);
    aliasB.frame = NSMakeRect(ax + 109, 15, std::max(0., left - ax - 112), 24);
    link.frame = NSMakeRect(left, 12, 82, 30);
    identity.frame = NSMakeRect(left + 85, 12, 159, 30);
    preset.frame = NSMakeRect(14, 46, 121, 30);
    mode.frame = NSMakeRect(138, 46, 132, 30);
    model.frame = NSMakeRect(273, 46, w - 464, 30);
    load.frame = NSMakeRect(w - 189, 46, 70, 30);
    connect.frame = NSMakeRect(w - 116, 46, 102, 30);
    details.frame = NSMakeRect(20, 80, w - 40, 17);
    CGFloat top = linked ? 162 : (shareAudio.hidden ? 104 : 136);
    shareAudio.frame = NSMakeRect(19, 103, 175, 24);
    shareSpeech.frame = NSMakeRect(195, 103, 198, 24);
    shareText.frame = NSMakeRect(396, 103, w - 414, 24);
    group.frame = NSMakeRect(17, 104, w - 314, 24);
    slot.frame = NSMakeRect(w - 290, 104, 56, 24);
    size.frame = NSMakeRect(w - 226, 104, 60, 24);
    sample.frame = NSMakeRect(w - 158, 104, 141, 24);
    hint.frame = NSMakeRect(20, 133, w - 40, 17);
    CGFloat bottom = h - (focus.hidden ? 62 : 98);
    card.frame = NSMakeRect(16, top, w - 32, bottom - top);
    heading.frame = NSMakeRect(34, top + 16, w - 188, 20);
    evidence.frame = NSMakeRect(w - 142, top + 8, 113, 30);
    reader.frame = NSMakeRect(30, top + 44, w - 60, bottom - top - 83);
    status.frame = NSMakeRect(34, bottom - 29, w - 68, 20);
    focus.frame = NSMakeRect(17, h - 87, w - 34, 24);
    direction.frame = NSMakeRect(14, h - 47, 99, 30);
    duration.frame = NSMakeRect(116, h - 47, 86, 30);
    question.frame = NSMakeRect(205, h - 47, 126, 30);
    disarm.frame = NSMakeRect(w - 252, h - 47, 96, 30);
    listen.frame = NSMakeRect(w - 154, h - 48, 140, 32);
}
- (void)closePanel {
    [timer invalidate];
    timer = nil;
    focus.stringValue = @"";
    [self clearPermissions];
    if (owner->state.value("busy", false) && [value(direction) isEqual:@"last"] &&
        text(owner->state, "phase") != "processing")
        owner->command({{"action", "stop"}});
    // The processor alone retains the expiring reading when the editor closes.
    owner->state.erase("result");
}
- (void)controlTextDidEndEditing:(NSNotification*)notification {
    if (notification.object == alias || notification.object == aliasB) [self savePreferences];
}
- (void)savePreferences {
    owner->command({{"action", "preferences"},
                    {"route_preset", utf8(value(preset))},
                    {"seconds", value(duration).intValue},
                    {"alias", utf8(alias.stringValue)},
                    {"alias_b", utf8(aliasB.stringValue)}});
}
- (void)changed:(id)sender {
    [self clearPermissions];
    if (sender == duration || sender == preset) [self savePreferences];
    [self refresh:nil];
}
- (void)toggleLink:(id)sender {
    linked = !linked;
    link.title = linked ? @"Unlink" : @"Link…";
    for (NSView* v in @[ group, slot, size, sample, hint ])
        v.hidden = !linked;
    if (linked) select(direction, @"next");
    self.needsLayout = YES;
    [self refresh:nil];
}
- (void)toggleQuestion:(id)sender {
    focus.hidden = !focus.hidden;
    question.title = focus.hidden ? @"+ Question" : @"− Question";
    self.needsLayout = YES;
    if (focus.hidden)
        focus.stringValue = @"";
    else
        [self.window makeFirstResponder:focus];
}
- (void)toggleEvidence:(id)sender {
    showEvidence = !showEvidence;
    [self refresh:nil];
}
- (void)discover:(id)sender {
    [self clearPermissions];
    owner->command({{"action", "discover"}});
    [self refresh:nil];
}
- (void)document:(id)sender {
    openDocument = YES;
    [self discover:sender];
}
- (void)load:(id)sender {
    owner->command({{"action", "warm"}, {"audio_model", utf8(value(model))}});
    [self refresh:nil];
}
- (void)stop:(id)sender {
    owner->command({{"action", "stop"}});
    [self refresh:nil];
}
- (void)listen:(id)sender {
    if (owner->state.value("busy", false)) {
        if (text(owner->state, "phase") == "armed")
            owner->command({{"action", "submit_last"}});
        else
            [self stop:nil];
        return;
    }
    bool remote = model.selectedItem.tag == 1;
    if (remote && (shareAudio.state != NSControlStateValueOn || shareSpeech.state != NSControlStateValueOn))
        return;
    Json j = {{"action", "listen"},
              {"source", utf8(value(source))},
              {"direction", utf8(value(direction))},
              {"route_preset", utf8(value(preset))},
              {"seconds", value(duration).intValue},
              {"consent_granted", true}};
    if (![value(preset) isEqual:@"signal"]) {
        if (value(model).length) j["audio_model"] = utf8(value(model));
        if (!remote && value(mode).length) j["listening_mode"] = utf8(value(mode));
    }
    if (remote) {
        j["allow_external_audio"] = true;
        j["allow_speech"] = true;
        submittedText = shareText.state == NSControlStateValueOn;
        if (submittedText) j["allow_external_text"] = true;
        [self clearPermissions];
        clearRemoteWhenSettled = YES;
    }
    if (linked) {
        NSScanner* scanner = [NSScanner scannerWithString:sample.stringValue];
        long long offset;
        if (![scanner scanLongLong:&offset] || !scanner.atEnd) {
            status.stringValue = @"Enter an exact project start sample.";
            [self.window makeFirstResponder:sample];
            return;
        }
        j.update({{"group_id", utf8(group.stringValue)},
                  {"group_size", size.intValue},
                  {"group_slot", slot.intValue},
                  {"start_sample", offset}});
    }
    if (!focus.hidden) {
        NSString* s = [focus.stringValue
            stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        if (s.length && (!remote || j.contains("allow_external_text"))) j["focus_question"] = utf8(s);
        [self toggleQuestion:nil];
    }
    owner->command(std::move(j));
    [self refresh:nil];
}
- (void)populate {
    [self clearPermissions];
    NSString *lastPreset = value(preset), *lastMode = value(mode), *lastModel = value(model);
    [preset removeAllItems];
    [mode removeAllItems];
    [model removeAllItems];
    add(mode, @"Default mode", @"");
    add(model, @"Local default", @"");
    for (const auto& r : catalog["presets"])
        add(preset, ns(text(r, "name")), ns(text(r, "id")));
    if (!preset.numberOfItems) {
        add(preset, @"General", @"basic");
        add(preset, @"Signal", @"signal");
    }
    for (const auto& r : catalog["modes"]) {
        NSString* name = ns(r.get<std::string>());
        add(mode, name, name);
    }
    for (const auto& r : catalog["models"]) {
        auto kind = oida::modelKind(r);
        bool external = kind == oida::ModelKind::External;
        NSString* scope = external ? @"Remote" : (kind == oida::ModelKind::Local ? @"Local" : @"Unavailable");
        NSString* title = [NSString stringWithFormat:@"%@ · %@", scope, ns(text(r, "name"))];
        add(model, title, ns(text(r, "id")));
        model.lastItem.enabled = kind != oida::ModelKind::Unavailable;
        model.lastItem.tag = external ? 1 : 0;
        model.lastItem.toolTip =
            ns(text(r, "name") + "  " + text(r, "role") + "  " + text(r, "state") + "  " + text(r, "reason"));
        if (kind == oida::ModelKind::Local && text(catalog, "model_id") == text(r, "id")) {
            [model itemAtIndex:0].title = [@"Default · " stringByAppendingString:ns(text(r, "name"))];
            [model itemAtIndex:0].toolTip = model.lastItem.toolTip;
        }
    }
    select(preset, lastPreset);
    select(mode, lastMode);
    select(model, lastModel);
    if (!model.selectedItem.enabled) [model selectItemAtIndex:0];
}
- (void)refresh:(NSTimer*)sender {
    if (revision != owner->stateRevision) {
        revision = owner->stateRevision;
        openDocument = showEvidence = linked = clearRemoteWhenSettled = submittedText = NO;
        link.title = @"Link…";
        for (NSTextField* f in @[ group, slot, size, sample, focus ]) {
            f.hidden = YES;
            f.stringValue = @"";
        }
        hint.hidden = YES;
        question.title = @"+ Question";
        alias.stringValue = ns(text(owner->prefs, "alias"));
        aliasB.stringValue = ns(text(owner->prefs, "alias_b"));
        [self clearPermissions];
        select(model, @"");
        select(mode, @"");
        select(source, @"A");
        select(direction, @"next");
        select(duration, @(owner->prefs.value("seconds", 10)).stringValue);
        auto chosen = ns(text(owner->prefs, "route_preset"));
        if ([preset indexOfItemWithRepresentedObject:chosen] < 0) add(preset, chosen, chosen);
        select(preset, chosen);
        self.needsLayout = YES;
    }
    owner->command({{"action", "poll"}});
    const Json& state = owner->state;
    auto phase = text(state, "phase");
    bool busy = state.value("busy", false);
    bool armed = phase == "armed";
    bool hasB = state.value("routed_b", false);
    bool signal = [value(preset) isEqual:@"signal"];
    alias.placeholderString = owner->track.empty() ? @"A · local alias" : ns(owner->track);
    if (state.contains("catalog") && state.at("catalog").is_object() && catalog != state.at("catalog")) {
        catalog = state.at("catalog");
        [self populate];
    }
    if (state.contains("catalog") && state["catalog"].is_null() && catalog.is_object()) {
        catalog = Json::object();
        [self populate];
        catalog = Json();
        auto chosen = ns(text(owner->prefs, "route_preset"));
        if ([preset indexOfItemWithRepresentedObject:chosen] < 0) add(preset, chosen, chosen);
        select(preset, chosen);
    }
    if (!busy && clearRemoteWhenSettled) {
        clearRemoteWhenSettled = NO;
        [model selectItemAtIndex:0];
        [self clearPermissions];
    }
    bool remote = model.selectedItem.tag == 1;
    bool eligible = !linked && [value(preset) isEqual:@"basic"] && ![value(source) isEqual:@"AB"] &&
                    state.value("rate", 0) > 0 && state.value("rate", 0) <= 48000;
    for (NSMenuItem* item in model.itemArray)
        if (item.tag == 1) item.enabled = eligible;
    if (shareAudio.hidden != (!remote || busy)) self.needsLayout = YES;
    for (NSButton* b in @[ shareAudio, shareSpeech, shareText ]) {
        b.hidden = !remote || busy;
        b.enabled = !busy && eligible;
    }
    NSString* chosen = signal ? @"DSP only" : @"Local audio";
    if (catalog.contains("models"))
        for (const auto& row : catalog.at("models")) {
            auto selected = value(model).length ? utf8(value(model)) : text(catalog, "model_id");
            if (text(row, "id") != selected || signal) continue;
            if (remote)
                chosen = [NSString stringWithFormat:@"External audio to %@", ns(text(row, "provider"))];
            else if (!text(row, "state").empty())
                chosen = [@"Local · " stringByAppendingString:ns(text(row, "state"))];
        }
    model.toolTip = model.selectedItem.toolTip;
    NSString* route =
        owner->multi ? (hasB ? @"B available · routing unknown" : @"B not routed") : @"Main insert";
    NSString* identityLabel = @"Shared identity · connect to inspect";
    if (catalog.is_object() && catalog.contains("identity_active")) {
        auto hash = text(catalog, "identity_sha256").substr(0, 10);
        identityLabel = [NSString
            stringWithFormat:@"Shared identity · %@ %@ · applies next listen",
                             catalog.value("identity_active", false) ? @"active" : @"empty", ns(hash)];
    }
    if (remote)
        identityLabel = (busy ? submittedText : shareText.state == NSControlStateValueOn)
                            ? @"Text sharing enabled for this listen"
                            : @"Question and identity withheld";
    details.stringValue =
        [NSString stringWithFormat:@"%@    ·    %@    ·    %@", route, chosen, identityLabel];
    details.textColor = remote ? NSColor.systemOrangeColor : NSColor.secondaryLabelColor;
    details.toolTip = details.stringValue;
    status.stringValue = ns(text(state, "status", 2048));
    status.toolTip = status.stringValue;
    status.textColor = phase == "error" ? NSColor.systemOrangeColor : NSColor.secondaryLabelColor;
    if (openDocument && !busy) {
        openDocument = NO;
        NSURL* url = phase == "ready" ? documentURL(ns(text(catalog, "identity_url"))) : nil;
        if (url)
            [NSWorkspace.sharedWorkspace openURL:url];
        else
            status.stringValue = @"Shared editor unavailable · check the owner";
    }
    for (NSControl* c in @[
             preset, source, link, duration, group, slot, size, sample, connect, question, identity, alias,
             aliasB
         ])
        c.enabled = !busy;
    model.enabled = !busy && !signal;
    mode.enabled = load.enabled = !busy && !signal && !remote;
    preset.enabled = link.enabled = !busy && !remote;
    if (remote && !busy) {
        if (!eligible) {
            [self clearPermissions];
            status.stringValue = @"External audio requires General, one bus and at most 48 kHz.";
        } else if (!focus.hidden && shareText.state != NSControlStateValueOn) {
            status.stringValue = @"Question and identity withheld unless you grant text sharing.";
        } else if (shareAudio.state == NSControlStateValueOn && shareSpeech.state == NSControlStateValueOn) {
            status.stringValue = @"Ready for one external listen. Stop cannot recall audio already sent.";
        } else {
            status.stringValue = @"Confirm audio and possible speech for this listen only.";
        }
    }
    direction.enabled = !busy && !linked;
    connect.title = catalog.is_object() && catalog.contains("identity_active") ? @"Refresh" : @"Connect";
    listen.title = busy                                 ? (armed ? @"Listen last" : @"Stop")
                   : [value(direction) isEqual:@"last"] ? @"Arm last"
                   : [value(direction) isEqual:@"live"] ? @"Listen live"
                                                        : @"Listen";
    listen.accessibilityLabel = listen.title;
    disarm.hidden = !armed;
    if (owner->multi) {
        [source itemAtIndex:1].enabled = hasB;
        [source itemAtIndex:2].enabled = hasB && !linked && !remote;
    }
    listen.enabled =
        busy || ((hasB || [value(source) isEqual:@"A"]) && !(linked && [value(source) isEqual:@"AB"]) &&
                 (!remote || (eligible && shareAudio.state == NSControlStateValueOn &&
                              shareSpeech.state == NSControlStateValueOn)));
    NSString* body = @"";
    heading.stringValue = owner->multi ? @"Oída Multi" : @"Oída";
    evidence.hidden = YES;
    if (state.contains("result") && state.at("result").is_object()) {
        auto& result = state.at("result");
        auto start = result.at("start_sample");
        NSString* time = start.is_null()
                             ? @"Live"
                             : [NSString stringWithFormat:@"%.3f s", start.get<double>() /
                                                                         result.at("rate").get<double>()];
        heading.stringValue = [NSString
            stringWithFormat:@"%@%@  ·  %@  +  %d s  ·  %@  ·  %@", phase == "done" ? @"" : @"Previous  ·  ",
                             ns(text(result, "source")), time, result.value("seconds", 0),
                             ns(text(result, "outcome")), ns(text(result, "model_id"))];
        if (!text(result, "provider").empty())
            heading.stringValue = [NSString
                stringWithFormat:@"Remote · %@    %@", ns(text(result, "provider")), heading.stringValue];
        body = ns(text(result, "reading", 65536));
        NSString* facts = ns(text(result, "evidence", 32768));
        evidence.hidden = !facts.length;
        evidence.title = showEvidence ? @"Hide evidence" : @"Evidence";
        if (facts.length && showEvidence) body = [body stringByAppendingFormat:@"\n\nEvidence\n%@", facts];
    }
    heading.toolTip = heading.stringValue;
    if (![body isEqual:reading.string]) {
        reading.string = body;
        [reading scrollRangeToVisible:NSMakeRange(0, 0)];
    }
}
@end

namespace oida {
class NativeEditor final : public EditorView {
    OidaPanel* panel = nil;

  public:
    explicit NativeEditor(Controller* c) : EditorView(c) { rect = ViewRect(0, 0, 710, 458); }
    ~NativeEditor() override {
        if (panel) removed();
    }
    tresult PLUGIN_API isPlatformTypeSupported(FIDString type) override {
        return type && !std::strcmp(type, kPlatformTypeNSView) ? kResultTrue : kResultFalse;
    }
    tresult PLUGIN_API attached(void* parent, FIDString type) override {
        if (!parent || panel || isPlatformTypeSupported(type) != kResultTrue || !NSThread.isMainThread)
            return kResultFalse;
        panel = [[OidaPanel alloc] initWithController:static_cast<Controller*>(getController())
                                                frame:NSMakeRect(0, 0, rect.getWidth(), rect.getHeight())];
        [(__bridge NSView*)parent addSubview:panel];
        return EditorView::attached(parent, type);
    }
    tresult PLUGIN_API removed() override {
        [panel closePanel];
        [panel removeFromSuperview];
        panel = nil;
        return EditorView::removed();
    }
    tresult PLUGIN_API canResize() override { return kResultTrue; }
    tresult PLUGIN_API checkSizeConstraint(ViewRect* size) override {
        if (!size) return kInvalidArgument;
        size->right = size->left + std::clamp<int>(size->getWidth(), minWidth, 2000);
        size->bottom = size->top + std::clamp<int>(size->getHeight(), minHeight, 1400);
        return kResultTrue;
    }
    tresult PLUGIN_API onSize(ViewRect* size) override {
        if (!size) return kInvalidArgument;
        [panel setFrameSize:NSMakeSize(size->getWidth(), size->getHeight())];
        return EditorView::onSize(size);
    }
};
IPlugView* createNativeEditor(Controller* c) { return new NativeEditor(c); }
} // namespace oida
