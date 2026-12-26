// A first-party accessible application for Luma's Quick Shell.
#include <QAccessible>
#include <QAccessibleApplication>
#include <QGuiApplication>
#include <QScopeGuard>
#include <QThread>
#include <QWindow>

namespace {

class ShellApplicationRoot final : public QAccessibleApplication
{
    QObject *directChild(QWindow *window) const
    {
        if (window->type() != Qt::Popup) {
            auto *node = window->accessibleRoot();
            return node ? node->object() : nullptr;
        }
        // A popup can outlive its native opening. It can also be represented
        // inside its owner's accessible tree instead of as an application child.
        if (!window->isVisible() || !window->transientParent())
            return nullptr;
        auto *popup = window->accessibleRoot();
        if (!popup || !popup->object())
            return nullptr;
        const auto *parent = popup->parent();
        return parent && parent->object() == object() ? popup->object() : nullptr;
    }

    // Never retain borrowed interfaces or windows between accessibility calls.
    // All three operations use the same live order, including non-popup roots.
    QList<QObject *> children() const
    {
        QList<QObject *> result;
        const auto windows = QGuiApplication::topLevelWindows();
        for (auto *window : windows) {
            if (auto *item = directChild(window))
                result.append(item);
        }
        return result;
    }

public:
    int childCount() const override { return int(children().size()); }

    QAccessibleInterface *child(int index) const override
    {
        auto *target = children().value(index, nullptr);
        return target ? QAccessible::queryAccessibleInterface(target) : nullptr;
    }

    int indexOfChild(const QAccessibleInterface *candidate) const override
    {
        return candidate ? int(children().indexOf(candidate->object())) : -1;
    }
};

// The factory is installed only during a synchronous request for the exact
// first-party application object. Qt owns the returned interface.
struct FactoryScope {
    QObject *application;
    QAccessibleInterface *created = nullptr;
};
thread_local FactoryScope *current = nullptr;

QAccessibleInterface *createRoot(const QString &name, QObject *object)
{
    if (!current || current->created || object != current->application
        || name != QStringLiteral("ReceiptApplication"))
        return nullptr;
    current->created = new ShellApplicationRoot;
    return current->created;
}

} // namespace

extern "C" Q_DECL_EXPORT bool luma_shell_accessible_root_v1(void *expected)
{
    auto *app = qobject_cast<QGuiApplication *>(QCoreApplication::instance());
    if (!app || app != expected || app->thread() != QThread::currentThread() || current)
        return false;
    FactoryScope scope{app};
    current = &scope;
    QAccessible::installFactory(createRoot);
    const auto cleanup = qScopeGuard([] {
        QAccessible::removeFactory(createRoot);
        current = nullptr;
    });
    const auto *actual = QAccessible::queryAccessibleInterface(app);
    // Never delete, override or reparent an existing cached interface.
    return scope.created && actual == scope.created;
}
