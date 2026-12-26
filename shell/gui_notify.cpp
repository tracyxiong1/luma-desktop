// Public Qt API only. This is a Luma library, independent of Qt's Wayland plugin.
#include <QtCore/QEvent>
#include <QtGui/QGuiApplication>

// ctypes.CDLL drops the GIL while a synchronous QML load may be waiting for
// another thread to enter the application override. Qualify the base call
// to avoid re-entering that override for the same event.
extern "C" Q_DECL_EXPORT bool luma_gui_notify_v1(void *application, void *receiver, void *event)
{
    auto *gui = qobject_cast<QGuiApplication *>(QCoreApplication::instance());
    if (!gui || gui != application || !receiver || !event)
        return false;
    return gui->QGuiApplication::notify(static_cast<QObject *>(receiver), static_cast<QEvent *>(event));
}
