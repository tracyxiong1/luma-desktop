// Qt 5 Wayland clients use the same seat and text-input-v3 transactions as
// native Luma clients. Ordinary keys never take a second trip through D-Bus.
#include "qt5_text.h"
#include "text-input.h"

#include <QGuiApplication>
#include <QInputMethod>
#include <QInputMethodEvent>
#include <QPalette>
#include <QPointer>
#include <QScopedValueRollback>
#include <QTextCharFormat>
#include <QTimer>
#include <QWindow>
#include <qpa/qplatforminputcontext.h>
#include <qpa/qplatforminputcontextfactory_p.h>
#include <qpa/qplatforminputcontextplugin_p.h>
#include <qpa/qplatformnativeinterface.h>
#include <qpa/qwindowsysteminterface.h>

#include <cstring>
#include <utility>

namespace {
using namespace luma::text_input;

std::string_view bytes(const QByteArray &text) {
    return {text.constData(), static_cast<size_t>(text.size())};
}

struct Surrounding {
    QByteArray text;
    int cursor = 0;
    int anchor = 0;

    static Surrounding read(QObject *field) {
        QInputMethodQueryEvent event(Qt::ImSurroundingText | Qt::ImCursorPosition | Qt::ImAnchorPosition);
        QCoreApplication::sendEvent(field, &event);
        const auto value = event.value(Qt::ImSurroundingText).toString();
        const int cursor = event.value(Qt::ImCursorPosition).toInt();
        const auto selected = event.value(Qt::ImAnchorPosition);
        const int anchor = selected.isValid() ? selected.toInt() : cursor;
        const auto [left, right] = std::minmax(cursor, anchor);
        if (left < 0 || right > value.size() || right - left > 4000)
            return {};
        // Avoid encoding an entire large paragraph on every cursor change.
        int start = std::max(0, left - 4000);
        if (start && value.at(start).isLowSurrogate())
            --start;
        const auto block = value.midRef(start, right - start + 4000);
        const auto utf8 = block.toUtf8();
        if (utf8.contains('\0'))
            return {};
        const int c = block.left(cursor - start).toUtf8().size();
        const int a = block.left(anchor - start).toUtf8().size();
        const auto range = surrounding(bytes(utf8), c, a);
        if (range.start == range.end)
            return {};
        return {utf8.mid(range.start, range.end - range.start),
                c - int(range.start), a - int(range.start)};
    }
};

void contentType(zwp_text_input_v3 *input, Qt::InputMethodHints hints) {
    uint32_t flags = ZWP_TEXT_INPUT_V3_CONTENT_HINT_NONE;
    if (hints & Qt::ImhSensitiveData)
        flags |= ZWP_TEXT_INPUT_V3_CONTENT_HINT_SENSITIVE_DATA;
    else if (!(hints & Qt::ImhNoPredictiveText))
        flags |= ZWP_TEXT_INPUT_V3_CONTENT_HINT_COMPLETION | ZWP_TEXT_INPUT_V3_CONTENT_HINT_SPELLCHECK;
    if (hints & Qt::ImhMultiLine)
        flags |= ZWP_TEXT_INPUT_V3_CONTENT_HINT_MULTILINE;
    if (hints & (Qt::ImhUppercaseOnly | Qt::ImhPreferUppercase))
        flags |= ZWP_TEXT_INPUT_V3_CONTENT_HINT_UPPERCASE;
    if (hints & (Qt::ImhLowercaseOnly | Qt::ImhPreferLowercase))
        flags |= ZWP_TEXT_INPUT_V3_CONTENT_HINT_LOWERCASE;
    if (hints & (Qt::ImhLatinOnly | Qt::ImhPreferLatin))
        flags |= ZWP_TEXT_INPUT_V3_CONTENT_HINT_LATIN;
    auto purpose = ZWP_TEXT_INPUT_V3_CONTENT_PURPOSE_NORMAL;
    if (hints & Qt::ImhDigitsOnly)
        purpose = ZWP_TEXT_INPUT_V3_CONTENT_PURPOSE_DIGITS;
    else if (hints & (Qt::ImhFormattedNumbersOnly | Qt::ImhPreferNumbers))
        purpose = ZWP_TEXT_INPUT_V3_CONTENT_PURPOSE_NUMBER;
    else if (hints & Qt::ImhDialableCharactersOnly)
        purpose = ZWP_TEXT_INPUT_V3_CONTENT_PURPOSE_PHONE;
    else if (hints & Qt::ImhEmailCharactersOnly)
        purpose = ZWP_TEXT_INPUT_V3_CONTENT_PURPOSE_EMAIL;
    else if (hints & Qt::ImhUrlCharactersOnly)
        purpose = ZWP_TEXT_INPUT_V3_CONTENT_PURPOSE_URL;
    zwp_text_input_v3_set_content_type(input, flags, purpose);
}

struct Changes {
    QByteArray preedit;
    QString commit;
    int begin = -1, end = -1;
    uint32_t before = 0, after = 0;
};

class Input final : public QPlatformInputContext {
    wl_registry *registry_ = nullptr;
    zwp_text_input_v3 *input_ = nullptr;
    wl_surface *surface_ = nullptr;
    QPointer<QObject> field_;
    uint32_t serial_ = 0, enabledAt_ = 0;
    bool active_ = false, updating_ = false;
    Qt::InputMethodHints hints_;
    QRect cursor_;
    Surrounding context_;
    Changes pending_;
    QString preedit_;

    static Input &self(void *data) { return *static_cast<Input *>(data); }

    static void global(void *data, wl_registry *registry, uint32_t name, const char *interface, uint32_t) {
        auto &client = self(data);
        if (client.input_ || std::strcmp(interface, zwp_text_input_manager_v3_interface.name) != 0)
            return;
        auto *seat = static_cast<wl_seat *>(
            QGuiApplication::platformNativeInterface()->nativeResourceForIntegration("wl_seat"));
        if (!seat)
            return;
        auto *manager = static_cast<zwp_text_input_manager_v3 *>(
            wl_registry_bind(registry, name, &zwp_text_input_manager_v3_interface, 1));
        client.input_ = zwp_text_input_manager_v3_get_text_input(manager, seat);
        zwp_text_input_manager_v3_destroy(manager);
        static const zwp_text_input_v3_listener listener{
            [](void *data, auto *, wl_surface *surface) {
                auto &client = self(data);
                client.surface_ = surface;
                client.refresh();
            },
            [](void *data, auto *, wl_surface *) {
                auto &client = self(data);
                client.surface_ = nullptr;
                client.disable();
            },
            [](void *data, auto *, const char *text, int32_t begin, int32_t end) {
                auto &change = self(data).pending_;
                change.preedit = text;
                change.begin = begin;
                change.end = end;
            },
            [](void *data, auto *, const char *text) {
                self(data).pending_.commit += QString::fromUtf8(text);
            },
            [](void *data, auto *, uint32_t before, uint32_t after) {
                self(data).pending_.before = before;
                self(data).pending_.after = after;
            },
            [](void *data, auto *, uint32_t serial) { self(data).done(serial); }
        };
        zwp_text_input_v3_add_listener(client.input_, &listener, data);
    }

    void initialize() {
        if (!QGuiApplication::platformName().startsWith(QStringLiteral("wayland")))
            return;
        auto *native = QGuiApplication::platformNativeInterface();
        auto *display = static_cast<wl_display *>(native->nativeResourceForIntegration("wl_display"));
        if (!display)
            return;
        registry_ = wl_display_get_registry(display);
        static const wl_registry_listener listener{global, [](void *, wl_registry *, uint32_t) {}};
        wl_registry_add_listener(registry_, &listener, this);
    }

    QObject *focus() const {
        auto *window = QGuiApplication::focusWindow();
        if (!surface_ || !window || QGuiApplication::platformNativeInterface()->nativeResourceForWindow(
                                       "surface", window) != surface_)
            return nullptr;
        return QGuiApplication::focusObject();
    }

    void publish() {
        zwp_text_input_v3_commit(input_);
        ++serial_;
    }

    void disable(bool commitText = false) {
        if (!active_)
            return;
        if (surface_) {
            zwp_text_input_v3_disable(input_);
            publish();
        }
        active_ = false;
        auto old = field_;
        field_.clear();
        pending_ = {};
        context_ = {};
        const auto preedit = std::exchange(preedit_, {});
        if (old && !preedit.isEmpty()) {
            QInputMethodEvent event;
            if (commitText && old == focus())
                event.setCommitString(preedit);
            QCoreApplication::sendEvent(old, &event);
        }
    }

    void refresh(bool fromInputMethod = false) {
        if (updating_ || !surface_)
            return;
        QScopedValueRollback<bool> guard(updating_, true);
        QPointer<QObject> field = focus();
        QInputMethodQueryEvent query(Qt::ImEnabled | Qt::ImHints);
        if (field)
            QCoreApplication::sendEvent(field, &query);
        const Qt::InputMethodHints hints(query.value(Qt::ImHints).toUInt());
        if (!field || !query.value(Qt::ImEnabled).toBool() || (hints & Qt::ImhHiddenText)) {
            disable();
            return;
        }
        if (active_ && (field_ != field || hints_ != hints))
            disable();
        if (!field || field != focus())
            return;
        Surrounding next;
        if (!(hints & Qt::ImhSensitiveData))
            next = Surrounding::read(field);
        auto cursor = QGuiApplication::inputMethod()->cursorRectangle().toAlignedRect();
        if (!field || field != focus())
            return;
        // Qt reports a client-area rectangle. Wayland wants surface-local
        // logical coordinates including any client-side decorations.
        const auto margins = QGuiApplication::focusWindow()->frameMargins();
        cursor.translate(margins.left(), margins.top());
        const bool moved = !active_ || cursor_ != cursor;
        const bool edited = !active_ || next.text != context_.text ||
                            next.cursor != context_.cursor || next.anchor != context_.anchor;
        if (!moved && !edited)
            return;
        if (!active_) {
            active_ = true;
            enabledAt_ = serial_ + 1;
            field_ = field;
            hints_ = hints;
            zwp_text_input_v3_enable(input_);
            contentType(input_, hints);
        }
        if (moved) {
            cursor_ = cursor;
            zwp_text_input_v3_set_cursor_rectangle(input_, cursor.x(), cursor.y(), cursor.width(), cursor.height());
        }
        if (edited && !(hints & Qt::ImhSensitiveData)) {
            if (!fromInputMethod)
                zwp_text_input_v3_set_text_change_cause(input_, ZWP_TEXT_INPUT_V3_CHANGE_CAUSE_OTHER);
            context_ = std::move(next);
            zwp_text_input_v3_set_surrounding_text(input_, context_.text.constData(), context_.cursor, context_.anchor);
        }
        publish();
    }

    void done(uint32_t serial) {
        const auto change = std::exchange(pending_, {});
        if (!active_ || !belongsToField(enabledAt_, serial_, serial))
            return;
        // Qt 5 queues native keys, whereas a QInputMethodEvent is synchronous.
        // Deliver any earlier selection or deletion, then recheck its owner.
        QWindowSystemInterface::flushWindowSystemEvents();
        if (!active_ || !field_ || field_ != focus() || !belongsToField(enabledAt_, serial_, serial))
            return;
        QList<QInputMethodEvent::Attribute> attributes;
        const auto preedit = QString::fromUtf8(change.preedit);
        if (!preedit.isEmpty()) {
            const auto position = units(bytes(change.preedit), 0, change.begin);
            attributes.append({QInputMethodEvent::Cursor, position.value_or(0), int(position.has_value()), {}});
            QTextCharFormat format;
            format.setFontUnderline(true);
            attributes.append({QInputMethodEvent::TextFormat, 0, preedit.size(), format});
            const auto end = units(bytes(change.preedit), 0, change.end);
            if (position && end && *position != *end) {
                format.setBackground(QGuiApplication::palette().highlight());
                format.setForeground(QGuiApplication::palette().highlightedText());
                attributes.append({QInputMethodEvent::TextFormat, std::min(*position, *end),
                                   std::abs(*position - *end), format});
            }
        }
        QInputMethodEvent event(preedit, attributes);
        if (change.before || change.after) {
            // A stale delete must never remove a different selection.
            const auto text = bytes(context_.text);
            const auto [start, end] = std::minmax(context_.cursor, context_.anchor);
            if (change.before > size_t(start) || change.after > text.size() - end)
                return;
            const auto before = units(text, size_t(start) - change.before, start);
            const auto after = units(text, end, size_t(end) + change.after);
            if (serial != serial_ || !before || !after)
                return;
            event.setCommitString(change.commit, -*before, *before + *after);
        } else if (!change.commit.isEmpty()) {
            event.setCommitString(change.commit);
        } else if (preedit.isEmpty() && preedit_.isEmpty()) {
            return;
        }
        preedit_ = preedit;
        {
            QScopedValueRollback<bool> guard(updating_, true);
            QCoreApplication::sendEvent(field_, &event);
        }
        if (serial == serial_ || field_ != focus())
            refresh(true);
    }

public:
    Input() {
        // The Wayland platform integration is still being constructed when
        // the factory runs. Bind on its GUI thread without a display round trip.
        QTimer::singleShot(0, this, [this] { initialize(); });
    }
    ~Input() override {
        if (input_)
            zwp_text_input_v3_destroy(input_);
        if (registry_)
            wl_registry_destroy(registry_);
    }
    bool isValid() const override { return true; }
    void update(Qt::InputMethodQueries) override { refresh(); }
    void setFocusObject(QObject *) override { refresh(); }
    void reset() override {
        if (!updating_ && !preedit_.isEmpty()) {
            disable();
            refresh();
        }
    }
    void commit() override {
        if (!updating_ && !preedit_.isEmpty()) {
            disable(true);
            refresh();
        }
    }
};
} // namespace

class LumaQt5Input final : public QPlatformInputContextPlugin {
    Q_OBJECT
    Q_PLUGIN_METADATA(IID QPlatformInputContextFactoryInterface_iid FILE "qt5_input.json")
public:
    QPlatformInputContext *create(const QString &, const QStringList &) override {
        // Qt 5 constructs the Wayland input context before publishing the
        // platform name. XCB creates it later, in initialize(). Preserve
        // applications' explicit -platform xcb via Debian's second plugin key.
        const auto platform = QGuiApplication::platformName();
        if (!platform.isEmpty() && !platform.startsWith(QStringLiteral("wayland")))
            return QPlatformInputContextFactory::create(QStringLiteral("fcitx5"));
        return new Input;
    }
};

#include "qt5_input.moc"
