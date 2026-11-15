// Private validation scheduling only: forward the unchanged WSI event to the
// already-installed receipt handler. Never create events or input authority.
#include <qpa/qwindowsysteminterface_p.h>
#include <QtCore/QFile>
#include <QtCore/QJsonDocument>
#include <QtCore/QJsonObject>
#include <QtCore/QJsonArray>
#include <QtCore/QThread>
#include <chrono>
#include <csignal>
#include <unistd.h>
#include <execinfo.h>
#include <dlfcn.h>

using Wsi = QWindowSystemInterfacePrivate;
static QWindowSystemEventHandler *original = nullptr;

static QString decimal(quintptr value) { return QString::number(value); }
static qint64 nowNs() {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}
static void writeRecord(const QString &path, const QJsonObject &value) {
    QFile file(path + ".tmp");
    if (!file.open(QIODevice::WriteOnly)) std::abort();
    const auto bytes = QJsonDocument(value).toJson(QJsonDocument::Compact);
    if (file.write(bytes) != bytes.size()) std::abort();
    file.close();
    QFile::remove(path);
    if (!file.rename(path)) std::abort();
}

class Probe final : public QWindowSystemEventHandler {
public:
    bool sendEvent(Wsi::WindowSystemEvent *event) override {
        if (!QThread::isMainThread() || !original) std::abort();
        const QString gate = qEnvironmentVariable("LUMA_CALLBACK_GATE");
        QJsonObject held;
        QString armPath = gate + "/armed.json";
        QFile arm(armPath);
        if (event->type == Wsi::Key && arm.open(QIODevice::ReadOnly)) {
            const auto config = QJsonDocument::fromJson(arm.readAll()).object();
            arm.close();
            const auto *key = static_cast<const Wsi::KeyEvent *>(event);
            const auto phase = config["phase"].toString();
            const auto expected = phase == "press" ? QEvent::KeyPress : QEvent::KeyRelease;
            if (key->key == Qt::Key_Return && !key->repeat && key->keyType == expected) {
                held = {{"stage",config["stage"]},{"phase",phase},{"pid",int(getpid())},
                    {"wsi_event",decimal(quintptr(event))}, {"wsi_type",int(event->type)},
                    {"event_type",int(key->keyType)}, {"key",key->key},
                    {"scan",int(key->nativeScanCode)}, {"timestamp",decimal(key->timestamp)},
                    {"queued_remaining",qint64(Wsi::windowSystemEventsQueued())},
                    {"time_ns",nowNs()}, {"boundary","WSI dequeued before original receipt Handler"}};
                void *frames[32];
                const int count = backtrace(frames,32);
                QJsonArray callers;
                bool queuedCaller = false;
                for (int i=0;i<count;++i) {
                    Dl_info info{};
                    if (dladdr(frames[i],&info) && info.dli_sname) {
                        const QString symbol = QString::fromLatin1(info.dli_sname);
                        callers.append(symbol);
                        if (symbol.contains("sendWindowSystemEvents")) queuedCaller = true;
                    }
                }
                held["queue_caller"] = queuedCaller;
                held["callers"] = callers;
                held["synchronous_delivery"] = Wsi::synchronousWindowSystemEvents;
                if (!QFile::remove(armPath)) std::abort();
                writeRecord(gate + "/held.json",held);
                std::raise(SIGSTOP);
                auto resumed = held;
                resumed["resumed_ns"] = nowNs();
                resumed["same_event"] = decimal(quintptr(event));
                writeRecord(gate + "/resumed.json",resumed);
            }
        }
        // The native receipt Carrier and all original event fields are intact.
        const bool accepted = original->sendEvent(event);
        if (!held.isEmpty()) {
            held["returned_ns"] = nowNs();
            held["same_event"] = decimal(quintptr(event));
            held["delivered"] = accepted;
            writeRecord(gate + "/returned.json",held);
        }
        return accepted;
    }
};
static Probe *probe = nullptr;
extern "C" __attribute__((visibility("default"))) bool luma_wsi_probe_install() {
    if (!QThread::isMainThread() || probe || !Wsi::eventHandler) return false;
    original = Wsi::eventHandler;
    probe = new Probe;
    Wsi::removeWindowSystemEventhandler(original);
    Wsi::installWindowSystemEventHandler(probe);
    return Wsi::eventHandler == probe;
}
extern "C" __attribute__((visibility("default"))) bool luma_wsi_probe_remove() {
    if (!QThread::isMainThread() || !probe || Wsi::eventHandler != probe) return false;
    Wsi::removeWindowSystemEventhandler(probe);
    Wsi::installWindowSystemEventHandler(original);
    delete probe;
    probe = nullptr;
    original = nullptr;
    return true;
}
