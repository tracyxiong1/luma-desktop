// XIM for Luma's private XWayland display. The XIM connection is serviced
// by the Fcitx main loop. A client waiting for an IC teardown must not rely
// on another input event to wake a second reader of the same XCB socket.
#include "xim_text.h"
#include <cstdlib>
#include <limits>
#include <memory>
#include <stdexcept>
#include <unordered_set>
#include <fcitx-module/xcb/xcb_public.h>
#include <fcitx-utils/event.h>
#include <fcitx-utils/log.h>
#include <fcitx/addonfactory.h>
#include <fcitx/addonmanager.h>
#include <fcitx/inputcontext.h>
#include <fcitx/instance.h>
#include <xcb-imdkit/encoding.h>
#include <xcb-imdkit/imdkit.h>
#include <xkbcommon/xkbcommon.h>

namespace {
using namespace fcitx;

struct Display {
    Instance &instance;
    AddonInstance &xcb;
    const std::string name;
    FocusGroup *group;
    xcb_connection_t *connection;
    xcb_window_t root;
    xcb_im_t *server;
    std::unordered_set<xcb_im_client_t *> utf8;
    std::unique_ptr<xkb_state, decltype(&xkb_state_unref)> keys{nullptr, xkb_state_unref};

    xkb_state *keyboard(uint16_t state) {
        auto *shared = xcb.call<IXCBModule::xkbState>(name);
        if (!shared) return nullptr;
        auto *keymap = xkb_state_get_keymap(shared);
        if (!keys || xkb_state_get_keymap(keys.get()) != keymap)
            keys.reset(xkb_state_new(keymap));
        // XKB encodes the active group in bits 13-14 of the core event.
        // Use the client's modifier snapshot, without modifying Fcitx's seat.
        if (keys)
            xkb_state_update_mask(keys.get(), state & 255, 0, 0, 0, 0, (state >> 13) & 3);
        return keys.get();
    }
};

class Context final : public InputContext {
    Display &display;
    xcb_im_input_context_t *ic;
    bool utf8;
    xcb_key_press_event_t previous{};

public:
    Context(Display &d, xcb_im_input_context_t *input, bool utf)
        : InputContext(d.instance.inputContextManager()), display(d), ic(input), utf8(utf) {
        setFocusGroup(d.group);
        created();
        setCapabilityFlags(CapabilityFlag::ReportKeyRepeat);
    }
    ~Context() override { destroy(); }

    const char *frontend() const override { return "xim"; }

    xcb_window_t target() const {
        auto focus = xcb_im_input_context_get_focus_window(ic);
        return focus ? focus : xcb_im_input_context_get_client_window(ic);
    }

    void updateCursor() {
        auto window = target();
        if (!window || !hasFocus()) return;
        auto *conn = display.connection;
        xcb_point_t point{};
        if (xcb_im_input_context_get_preedit_attr_mask(ic) & XCB_XIM_XNSpotLocation_MASK) {
            point = xcb_im_input_context_get_preedit_attr(ic)->spot_location;
        } else {
            auto query = xcb_get_geometry(conn, window);
            auto *geometry = xcb_get_geometry_reply(conn, query, nullptr);
            if (!geometry) return;
            point.y = geometry->height;
            free(geometry);
        }
        auto query = xcb_translate_coordinates(conn, window, display.root, point.x, point.y);
        if (auto *position = xcb_translate_coordinates_reply(conn, query, nullptr)) {
            setCursorRect(Rect().setPosition(position->dst_x, position->dst_y));
            free(position);
        }
    }

    void dispatch(uint8_t opcode, void *payload) {
        switch (opcode) {
        case XCB_XIM_SET_IC_FOCUS:
            focusIn();
            updateCursor();
            break;
        case XCB_XIM_UNSET_IC_FOCUS:
            previous = {};
            focusOut();
            break;
        case XCB_XIM_SET_IC_VALUES:
            updateCursor();
            break;
        case XCB_XIM_RESET_IC:
            previous = {};
            reset();
            break;
        case XCB_XIM_FORWARD_EVENT:
            if (payload) process(*static_cast<xcb_key_press_event_t *>(payload));
            break;
        }
    }

    void process(xcb_key_press_event_t &input) {
        auto *state = display.keyboard(input.state);
        const bool release = (input.response_type & 0x7f) == XCB_KEY_RELEASE;
        if (state) {
            const auto sym = xkb_state_key_get_one_sym(state, input.detail);
            KeyStates flags(input.state & 255);
            if (!release && previous.detail == input.detail &&
                ((previous.response_type & 0x7f) == XCB_KEY_PRESS || previous.time == input.time))
                flags |= KeyState::Repeat;
            previous = input;
            Key key(static_cast<KeySym>(sym), flags, input.detail);
            KeyEvent event(this, key, release, input.time);
            if (keyEvent(event)) return;
        }
        xcb_im_forward_event(display.server, ic, &input);
    }

    void commitStringImpl(const std::string &text) override {
        std::string_view rest(text);
        while (!rest.empty()) {
            auto part = luma::ximCommitPrefix(rest);
            if (part.empty()) return;
            size_t size = part.size();
            std::unique_ptr<char, decltype(&free)> encoded(nullptr, free);
            if (!utf8) {
                encoded.reset(xcb_utf8_to_compound_text(part.data(), size, &size));
                if (!encoded || size > std::numeric_limits<uint16_t>::max()) {
                    FCITX_ERROR() << "Cannot encode XIM commit as COMPOUND_TEXT";
                    return;
                }
            }
            xcb_im_commit_string(display.server, ic, XCB_XIM_LOOKUP_CHARS,
                                 utf8 ? part.data() : encoded.get(), size, 0);
            rest.remove_prefix(part.size());
        }
    }

    void forwardKeyImpl(const ForwardKeyEvent &event) override {
        auto key = event.rawKey();
        int code = key.code();
        if (!code) {
            auto *state = display.keyboard(key.states().toInteger());
            if (!state) return;
            auto *map = xkb_state_get_keymap(state);
            for (auto i = xkb_keymap_min_keycode(map); i <= xkb_keymap_max_keycode(map); ++i)
                if (xkb_state_key_get_one_sym(state, i) == key.sym()) {
                    code = i;
                    break;
                }
        }
        if (code < 8 || code > 255) return;
        xcb_key_press_event_t input{};
        input.response_type = event.isRelease() ? XCB_KEY_RELEASE : XCB_KEY_PRESS;
        input.detail = code;
        input.event = target();
        input.root = display.root;
        input.time = event.time();
        input.same_screen = true;
        input.state = key.states().toInteger();
        xcb_im_forward_event(display.server, ic, &input);
    }

    // Only root/position preedit styles are advertised. Fcitx renders
    // composition and candidates, the XIM client receives committed text.
    void updatePreeditImpl() override {}
    void deleteSurroundingTextImpl(int, unsigned int) override {}
};

void message(xcb_im_t *, xcb_im_client_t *client, xcb_im_input_context_t *ic,
             const xcb_im_packet_header_fr_t *header, void *, void *payload, void *data) {
    auto &display = *static_cast<Display *>(data);
    switch (header->major_opcode) {
    case XCB_XIM_ENCODING_NEGOTIATION:
        display.utf8.erase(client);
        if (payload && *static_cast<uint16_t *>(payload) == 1)
            display.utf8.insert(client);
        break;
    case XCB_XIM_DISCONNECT:
        display.utf8.erase(client);
        break;
    case XCB_XIM_CREATE_IC:
        if (ic)
            xcb_im_input_context_set_data(ic, new Context(display, ic, display.utf8.count(client)),
                                          [](void *p) { delete static_cast<Context *>(p); });
        break;
    default:
        if (!ic) return;
        if (auto *context = static_cast<Context *>(xcb_im_input_context_get_data(ic)))
            context->dispatch(header->major_opcode, payload);
    }
}

void dispose(xcb_im_t *server) {
    xcb_im_close_im(server);
    xcb_im_destroy(server);
}

class Server {
    std::unique_ptr<xcb_connection_t, decltype(&xcb_disconnect)> connection;
    Display display;
    std::unique_ptr<xcb_im_t, decltype(&dispose)> server{nullptr, dispose};
    std::unique_ptr<EventSourceIO> readable;
    std::unique_ptr<EventSource> flush;

public:
    bool ready() const { return server && readable && flush; }

    Server(Instance &instance, AddonInstance &xcb, const std::string &name, int screen, FocusGroup *group)
        : connection(xcb_connect(name.empty() ? nullptr : name.c_str(), nullptr), xcb_disconnect),
          display{instance, xcb, name, group, connection.get(), XCB_NONE, nullptr, {}} {
        auto *conn = connection.get();
        if (!conn || xcb_connection_has_error(conn)) return;
        auto it = xcb_setup_roots_iterator(xcb_get_setup(conn));
        for (int i = 0; i < screen && it.rem; ++i) xcb_screen_next(&it);
        if (!it.rem) return;
        display.root = it.data->root;
        const auto owner = xcb_generate_id(conn);
        xcb_create_window(conn, XCB_COPY_FROM_PARENT, owner, display.root, 0, 0, 1, 1, 0,
                          XCB_WINDOW_CLASS_INPUT_OUTPUT, XCB_COPY_FROM_PARENT, 0, nullptr);
        uint32_t supported[] = {
            XCB_IM_PreeditPosition | XCB_IM_StatusNothing,
            XCB_IM_PreeditPosition | XCB_IM_StatusNone,
            XCB_IM_PreeditPosition | XCB_IM_StatusArea,
            XCB_IM_PreeditNothing | XCB_IM_StatusNothing,
            XCB_IM_PreeditNothing | XCB_IM_StatusNone,
        };
        xcb_im_styles_t styles{std::size(supported), supported};
        char compound[] = "COMPOUND_TEXT", utf8[] = "UTF8_STRING";
        char *names[] = {compound, utf8};
        xcb_im_encodings_t encodings{std::size(names), names};
        auto *im = xcb_im_create(conn, screen, owner, "fcitx", XCB_IM_ALL_LOCALES,
                                 &styles, nullptr, nullptr, &encodings,
                                 XCB_EVENT_MASK_KEY_PRESS | XCB_EVENT_MASK_KEY_RELEASE,
                                 message, &display);
        if (!im) return;
        // Only the client waits. Its next physical key cannot overtake the
        // returned key, and neither side waits for a reciprocal acknowledge.
        xcb_im_set_use_sync_mode(im, false);
        xcb_im_set_use_sync_event(im, true);
        if (!xcb_im_open_im(im)) {
            xcb_im_destroy(im);
            return;
        }
        display.server = im;
        server.reset(im);
        auto &loop = instance.eventLoop();
        readable = loop.addIOEvent(xcb_get_file_descriptor(conn), IOEventFlag::In,
            [this, conn](EventSourceIO *, int, IOEventFlags) {
                while (auto *event = xcb_poll_for_event(conn)) {
                    xcb_im_filter_event(server.get(), event);
                    free(event);
                }
                return xcb_connection_has_error(conn) == 0;
            });
        flush = loop.addPostEvent([conn](EventSource *) { return xcb_flush(conn) > 0; });
        xcb_flush(conn);
    }
};

class Frontend final : public AddonInstance {
    std::unique_ptr<Server> server;
    std::unique_ptr<HandlerTableEntry<XCBConnectionCreated>> created;
    std::unique_ptr<HandlerTableEntry<XCBConnectionClosed>> closed;
public:
    explicit Frontend(AddonManager &manager) {
        xcb_compound_text_init();
        auto *xcb = manager.addon("xcb");
        if (!xcb) throw std::runtime_error("The XIM frontend requires Fcitx XCB");
        created = xcb->call<IXCBModule::addConnectionCreatedCallback>(
            [this, &manager, xcb](const std::string &name, xcb_connection_t *, int screen, FocusGroup *group) {
                server = std::make_unique<Server>(*manager.instance(), *xcb, name, screen, group);
                if (!server->ready()) {
                    FCITX_ERROR() << "Cannot register XIM on the private XWayland display";
                    server.reset();
                }
            });
        closed = xcb->call<IXCBModule::addConnectionClosedCallback>(
            [this](const std::string &, xcb_connection_t *) { server.reset(); });
    }
};

struct Factory final : AddonFactory {
    AddonInstance *create(AddonManager *manager) override { return new Frontend(*manager); }
};
} // namespace

FCITX_ADDON_FACTORY_V2(lumaxim, Factory);
