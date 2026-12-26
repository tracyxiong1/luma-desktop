#include <QtCore/QCoreApplication>
#include <QtCore/QEvent>
#include <QtCore/QUrl>
#include <chrono>
#include <condition_variable>
#include <mutex>

namespace {
std::condition_variable resume;
std::mutex hold;
bool entered;
bool acknowledged;
class Gate final : public QObject {
public:
    Gate() : QObject(QCoreApplication::instance()) {}
    bool event(QEvent *event) override {
        if (event->type() != QEvent::User)
            return QObject::event(event);
        std::unique_lock<std::mutex> lock(hold);
        entered = true;
        bool passed = resume.wait_for(lock, std::chrono::milliseconds(450), [](){ return acknowledged; });
        entered = false;
        acknowledged = false;
        return passed;
    }
};
}
extern "C" Q_DECL_EXPORT QObject *gate_create() { return new Gate; }
extern "C" Q_DECL_EXPORT bool gate_acknowledge() {
    std::unique_lock<std::mutex> lock(hold);
    if (!entered) return false;
    acknowledged = true;
    resume.notify_one();
    return true;
}

// Exercise the Qt loader synchronously *inside* native event dispatch. Avoid
// a Python frame between QObject::event and QQmlApplicationEngine::load,
// since the Python load binding may independently release the GIL.
namespace {
class LoadEvent final : public QObject {
public:
    LoadEvent(QObject *engine, const char *path)
        : QObject(engine), source(QUrl::fromLocalFile(QString::fromUtf8(path))) {}
    bool event(QEvent *event) override {
        if (event->type() != QEvent::User)
            return QObject::event(event);
        return QMetaObject::invokeMethod(parent(), "load", Qt::DirectConnection, Q_ARG(QUrl, source));
    }
private:
    QUrl source;
};
}

extern "C" Q_DECL_EXPORT QObject *load_receiver(QObject *engine, const char *path) {
    return new LoadEvent(engine, path);
}
