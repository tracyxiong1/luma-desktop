"""Native settings for the current Luma session."""
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.append(str(ROOT / 'shell'))

from appearance import Appearance
from preference_watch import enable_preference_hints
from atspi_announcements import announcement_listeners
from control_frames import ControlFrames
from control_status import RuntimeStatus
from default_applications import DefaultApplications
from output_observer import show_window_with_work_area
from session_recovery import SessionRecovery
from screen_reader import ScreenReaderSettings
from wallpaper import Wallpapers
from power_status import PowerStatus
from audio_output import AudioOutput
from desktop_preferences import DesktopVisibilityPreference
from search_locations import SearchLocations
from settings_sections import startup_section
from usage_settings import UsageTime
from keyboard_settings import KeyboardSettings
from shortcut_settings import ShortcutSettings
from widget_extensions import WidgetExtensions

from PySide6.QtCore import QObject, Property, QLocale, QEvent, QThread, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickItem, QQuickWindow

SCALES = (1.0, 1.25, 1.5, 2.0)
ROTATIONS = (0, 90, 180, 270)
DISPLAY_PREVIEWS = ('preview_output', 'preview_virtual_output')
DISPLAY_CHANGES = (*DISPLAY_PREVIEWS, 'configure_output', 'configure_virtual_output_scale', 'configure_virtual_output',
                   'set_virtual_secondary_connected')
DISPLAY_DECISIONS = ('confirm_output_preview', 'revert_output_preview')
DISPLAY_CHANGE_TIMEOUT = 10
AUDIO_INPUT_EVENTS = (QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.KeyPress, QEvent.KeyRelease)


class SettingsApplication(QGuiApplication):
    def __init__(self, arguments):
        self.audio_input_window = None
        super().__init__(arguments)

    def notify(self, receiver, event):
        if (not isinstance(receiver, QQuickWindow) or event.type() not in AUDIO_INPUT_EVENTS
                or QThread.currentThread() != self.thread()):
            return super().notify(receiver, event)
        # Qt Quick can forward keys with a native scan code in a new event.
        hardware_key = event.type() in (QEvent.KeyPress, QEvent.KeyRelease) and event.nativeScanCode() != 0
        if not (event.spontaneous() or hardware_key):
            return super().notify(receiver, event)
        previous = self.audio_input_window
        self.audio_input_window = receiver
        try:
            return super().notify(receiver, event)
        finally:
            self.audio_input_window = previous


class Displays(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.announcement_listeners = announcement_listeners(QGuiApplication.instance())
        self.socket = QLocalSocket(self)
        self.socket.connected.connect(self.hello)
        self.socket.readyRead.connect(self.receive)
        self.socket.disconnected.connect(self.disconnected)
        self.socket.errorOccurred.connect(lambda _: self.disconnected())
        self.frames = ControlFrames()
        self.sequence = 0
        self.requests = {}
        self.epoch = None
        self.ready = False
        self.snapshot_received = False
        self.remote = None
        self.output = {}
        self.outputs = []
        self.scrolling = {}
        self.display_profile = {}
        self.display_preview = None
        self.confirmation = None
        self.display_decision = None
        self.scroll_request = None
        self.scroll_error = ''
        self.virtual_scale_output = {}
        self.virtual_secondary_connected = None
        self.wallpapers = Wallpapers(self, editable=True)
        self.windows = []
        self.draft = {'width': 1280, 'height': 800, 'scale': 1.0}
        self.dirty = False
        self.pending = None
        self.deadline = None
        self.message = 'Connecting to your desktop…'
        self.error = False
        self.change_error = ''
        self.ui = {}
        self.events = []
        self.keyboard = KeyboardSettings(self)
        self.shortcuts = ShortcutSettings(self)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.connect()

    def connect(self):
        if self.socket.state() == QLocalSocket.UnconnectedState:
            self.socket.connectToServer(str(Path(os.environ['XDG_RUNTIME_DIR']) / 'control.sock'))

    def send(self, command, **values):
        self.sequence += 1
        self.requests[self.sequence] = command
        encoded = (json.dumps(dict(command=command, id=self.sequence, epoch=self.epoch, **values)) + '\n').encode()
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort()
        elif command in DISPLAY_CHANGES:
            self.audit(dict(event='queued', request=dict(id=self.sequence, **values)))
        return self.sequence

    def hello(self):
        self.frames.clear()
        self.requests.clear()
        try:
            token = (Path(os.environ['XDG_RUNTIME_DIR']) / 'control.token').read_text()
            self.send('hello', version=1, snapshot_streams=True, token=token)
        except OSError:
            self.socket.abort()

    def disconnected(self):
        if self.pending is not None or self.confirmation is not None:
            self.fail_change('Connection was lost during the change. Check the current display before applying again.')
        self.ready = False
        self.snapshot_received = False
        self.remote = None
        self.scroll_request = None
        self.display_preview = self.confirmation = self.display_decision = None
        self.frames.clear()
        self.requests.clear()
        self.keyboard.disconnected()
        self.shortcuts.disconnected()
        self.pending = self.deadline = None
        self.message = self.change_error or 'Reconnecting to your desktop…'
        self.error = True
        self.publish()

    def tick(self):
        self.connect()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            if self.display_decision is not None:
                self.requests.pop(self.display_decision, None)
                self.display_decision = None
                if self.confirmation != (self.display_preview or {}).get('configuration_id'):
                    self.confirmation = None
                self.fail_change('The display did not acknowledge your choice. Check its current settings.')
            else:
                self.requests.pop(self.pending['request'], None)
                self.fail_change('The display did not finish updating. Check its current size before applying again.')
            self.publish()

    def receive(self):
        while True:
            try:
                value = self.frames.read(self.socket.read)
                if value is None:
                    return
                self.process(value)
            except (ValueError, KeyError, TypeError, RecursionError):
                self.socket.abort()
                return

    def process(self, value):
        if value.get('event') == 'snapshot':
            if value.get('epoch') != self.epoch:
                return
            state = value['state']
            self.windows = state['windows']
            self.outputs = state['outputs']
            self.scrolling = state.get('scrolling', {})
            self.keyboard.update_session(state.get('keyboard_layout', {}))
            self.shortcuts.update(state.get('shortcuts', {}))
            self.display_profile = state.get('display_profile', {})
            self.display_preview = state.get('display_preview')
            self.output = self.outputs[0] if self.outputs else {}
            self.snapshot_received = True
            self.ready = self.remote is not None and bool(self.output)
            previous_scale_target = self.virtual_scale_output.get('name')
            self.virtual_scale_output = next((o for o in self.outputs if o.get('virtual_scale_editable')), {})
            if previous_scale_target != self.virtual_scale_output.get('name'):
                self.dirty = False
            self.virtual_secondary_connected = state.get('virtual_secondary_connected')
            self.wallpapers.update(self.outputs)
            if not self.dirty and self.pending is None:
                self.sync_draft()
            self.settle()
            if (self.confirmation is not None and self.display_decision is None
                    and self.confirmation != (self.display_preview or {}).get('configuration_id')):
                self.confirmation = None
                self.message = self.change_error or 'Display preview ended. The current size is shown above.'
            self.publish()
            return
        if value.get('event') != 'reply':
            return
        command = self.requests.pop(value.get('id'), None)
        if command == 'hello':
            if value.get('status') != 'accepted' or (self.epoch and value.get('epoch') != self.epoch):
                self.socket.abort()
                return
            self.epoch = value['epoch']
            self.send('subscribe')
            self.send('runtime_status')
        elif command == 'subscribe' and value.get('status') != 'accepted':
            self.socket.abort()
        elif command in ('runtime_status', 'metrics'):
            status = RuntimeStatus.decode(value, self.epoch, command)
            if status is None:
                self.send('metrics')
                return
            self.remote = status.remote_enabled
            self.ready = self.snapshot_received and bool(self.output)
            self.error = bool(self.change_error)
            self.message = self.change_error or (
                'Use the display options in your browser to resize this remote desktop.' if self.remote else '')
            self.publish()
        elif command == 'set_keyboard_layout':
            self.keyboard.applied(value)
        elif command == 'set_shortcuts':
            self.shortcuts.applied(value)
        elif command == 'set_reverse_scrolling':
            if value['id'] == self.scroll_request:
                self.scroll_request = None
                self.scroll_error = '' if value.get('status') == 'accepted' else 'Could not apply scrolling preference.'
                self.publish()
        elif command in DISPLAY_DECISIONS and value.get('id') == self.display_decision:
            self.display_decision = self.deadline = None
            if (command == 'confirm_output_preview' and value.get('reason') == 'output_preview_not_presented'
                    and self.confirmation is not None
                    and self.confirmation == (self.display_preview or {}).get('configuration_id')):
                self.message = 'Wait for the resized display before confirming.'
                self.publish()
                return
            self.confirmation = None
            if value.get('status') != 'accepted':
                self.fail_change('The display preview is no longer available. Check the current display.')
            elif command == 'confirm_output_preview':
                self.message = 'Display settings applied.'
            else:
                self.pending = dict(rollback=True, request=value['id'], configuration_id=value['configuration_id'])
                self.deadline = time.monotonic() + DISPLAY_CHANGE_TIMEOUT
                self.message = 'Restoring the previous display…'
                self.settle()
            self.publish()
        elif command in DISPLAY_CHANGES:
            self.audit(dict(event='reply', reply={key: value.get(key) for key in
                ('id', 'status', 'reason', 'configuration_id')}))
            if self.pending is None or value.get('id') != self.pending['request']:
                return
            if value.get('status') != 'accepted':
                self.fail_change('This display change was not accepted. Its current size is shown above.')
            else:
                self.pending['configuration_id'] = value['configuration_id']
                self.message = 'Updating display and application layouts…'
                self.settle()
            self.publish()

    def settle(self):
        if not self.pending or 'configuration_id' not in self.pending or not self.output:
            return
        target = self.output
        keys = ('width', 'height', 'scale')
        if self.pending.get('rollback') or 'connected' in self.pending:
            keys = ()
        elif 'output' in self.pending:
            target = self.output if self.output['name'] == self.pending['output'] else self.virtual_scale_output
            keys = ('scale', 'rotation') if 'rotation' in self.pending else ('scale',)
            if target.get('name') != self.pending['output']:
                self.fail_change('The selected display is no longer available.')
                return
        expected = self.pending['configuration_id']
        actual = target['configuration_id']
        if actual < expected:
            return
        if actual > expected:
            self.fail_change('The display was changed by another operation. Review its current size.')
            return
        if 'connected' in self.pending and self.virtual_secondary_connected is not self.pending['connected']:
            return
        if any(target[key] != self.pending[key] for key in keys):
            return
        if 'primary_scale' in self.pending and self.output['scale'] != self.pending['primary_scale']:
            return
        if target.get('presented_configuration_id', actual) < expected:
            return
        if any(window['layout_pending'] for window in self.windows if window['mapped'] and not window['minimized']):
            return
        preview = self.pending.get('preview')
        rollback = self.pending.get('rollback')
        self.pending = self.deadline = None
        self.dirty = False
        self.error = False
        self.sync_draft()
        if preview:
            if expected == (self.display_preview or {}).get('configuration_id'):
                self.confirmation = expected
                self.message = 'Confirm the new display settings.'
            else:
                self.message = 'Display preview ended. The current size is shown above.'
        else:
            self.message = 'Previous display settings restored.' if rollback else 'Display settings applied.'

    def sync_draft(self):
        output = self.virtual_scale_output or self.output
        if output:
            self.draft = {key: output[key] for key in ('width', 'height', 'scale')}
            if self.virtual_secondary_connected is not None:
                self.draft['primary_scale'] = self.output['scale']
            if self.virtual_scale_output:
                self.draft['rotation'] = output['rotation']

    def fail_change(self, message):
        self.pending = self.deadline = None
        # Transport readiness cannot turn an incomplete operation into success.
        # Keep this outcome until an explicit Reset or a new Apply.
        self.change_error = self.message = message
        self.error = True

    @Property('QVariantMap', notify=changed)
    def model(self):
        maximum = self.output.get('max_physical_size', [1280, 800])
        scale = self.draft['scale']
        maximum_width = min(3200, int(maximum[0] / scale) // 4 * 4)
        maximum_height = min(2400, int(maximum[1] / scale) // 4 * 4)
        valid = (640 <= self.draft['width'] <= maximum_width and self.draft['width'] % 4 == 0
                 and 480 <= self.draft['height'] <= maximum_height and self.draft['height'] % 4 == 0)
        multiple = len(self.outputs) > 1
        controls_ready = (self.ready and self.remote is False and self.pending is None
                          and self.confirmation is None and self.display_preview is None
                          and self.output.get('pending_configuration_id') is None)
        virtual_secondary_available = self.remote is False and self.virtual_secondary_connected is not None
        can_edit = controls_ready and not multiple and not virtual_secondary_available
        can_edit_virtual_primary = controls_ready and virtual_secondary_available
        can_edit_virtual_scale = controls_ready and bool(self.virtual_scale_output)
        message = self.message or ('Resize the host window to change the virtual displays’ pixel dimensions.'
                                   if self.ready and (multiple or virtual_secondary_available) else '')
        storage = self.display_profile
        save_failed = (storage.get('status') == 'unavailable'
                       or (storage.get('status') == 'write_failed'
                           and storage.get('requested_revision') == str(self.output.get('configuration_id'))))
        profile_warning = ''
        retry_save = False
        if self.message == 'Display settings applied.' and save_failed:
            profile_warning = 'Display settings applied. Could not save them to this session profile.'
            retry_save = storage.get('status') == 'write_failed'
        elif not self.message and self.ready and not self.dirty and storage.get('startup') == 'invalid':
            profile_warning = 'Saved display settings could not be restored.'
        can_decide = self.confirmation is not None and self.display_decision is None
        return dict(ready=self.ready, remote=self.remote is True, output=self.output,
                    scrolling=self.scrolling, scroll_pending=self.scroll_request is not None,
                    scroll_error=self.scroll_error,
                    display_profile=storage,
                    outputs=self.outputs, multiple_outputs=multiple,
                    draft=self.draft, dirty=self.dirty, busy=self.pending is not None,
                    confirming=self.confirmation is not None,
                    can_decide=can_decide,
                    can_keep=can_decide and (self.display_preview or {}).get('presented', False),
                    confirmation_seconds=(self.display_preview or {}).get('seconds', 0),
                    can_edit=can_edit,
                    can_edit_virtual_primary=can_edit_virtual_primary,
                    can_edit_virtual_scale=can_edit_virtual_scale,
                    virtual_secondary_available=virtual_secondary_available,
                    virtual_secondary_connected=self.virtual_secondary_connected is True,
                    can_toggle_secondary=controls_ready and virtual_secondary_available and not self.dirty,
                    virtual_scale_supported=bool(self.virtual_scale_output),
                    can_reset=(can_edit or can_edit_virtual_primary) and (self.dirty or self.error),
                    can_apply=(self.dirty or retry_save) and ((can_edit and valid)
                                                            or can_edit_virtual_primary),
                    max_width=maximum_width, max_height=maximum_height,
                    supported_rotations=list(ROTATIONS),
                    supported_scales=list(SCALES) if virtual_secondary_available else
                        [s for s in SCALES if 640*s <= maximum[0] and 480*s <= maximum[1]],
                    message=profile_warning or message, error=self.error or bool(profile_warning))

    @Slot(int, int, float)
    def edit(self, width, height, scale):
        if not self.model['can_edit'] or scale not in self.model['supported_scales']:
            # AT-SPI Value setters can reach a disabled Qt control. Reassert
            # the authoritative draft so a rejected edit cannot leave its
            # displayed value different from the actual read-only state.
            self.publish()
            return
        maximum = self.output['max_physical_size']
        width = max(640, min(width, min(3200, int(maximum[0] / scale)) // 4 * 4))
        height = max(480, min(height, min(2400, int(maximum[1] / scale)) // 4 * 4))
        self.draft = dict(width=width, height=height, scale=scale)
        self.dirty = any(self.output.get(key) != val for key, val in self.draft.items())
        self.message = self.change_error
        self.error = bool(self.change_error)
        if width % 4 or height % 4:
            self.message = 'Use desktop dimensions in steps of 4 pixels.'
            self.error = True
        self.publish()

    @Slot()
    def reset(self):
        if not self.model['can_reset']:
            return
        self.sync_draft()
        self.dirty = False
        self.change_error = ''
        self.error = False
        self.message = ''
        self.publish()

    @Slot(float)
    def edit_virtual_primary(self, scale):
        if self.model['can_edit_virtual_primary'] and scale in SCALES:
            self.edit_virtual(primary_scale=scale)

    @Slot(float)
    def edit_virtual_scale(self, scale):
        if self.model['can_edit_virtual_scale'] and scale in SCALES:
            self.edit_virtual(scale=scale)

    @Slot(int)
    def edit_virtual_rotation(self, rotation):
        if self.model['can_edit_virtual_scale'] and rotation in ROTATIONS:
            self.edit_virtual(rotation=rotation)

    def edit_virtual(self, **change):
        self.draft = dict(self.draft, **change)
        self.dirty = (self.draft['primary_scale'] != self.output['scale']
                      or (bool(self.virtual_scale_output) and any(
                          self.draft[key] != self.virtual_scale_output[key] for key in ('scale', 'rotation'))))
        self.message = self.change_error
        self.error = bool(self.change_error)
        self.publish()

    @Slot()
    def apply(self):
        if not self.model['can_apply']:
            return
        # Exactly one user request; never replay it after timeout or reconnect.
        if self.virtual_scale_output:
            command = 'configure_virtual_output_scale'
            values = dict(output=self.virtual_scale_output['name'], scale=self.draft['scale'])
            if self.dirty:
                command = 'preview_virtual_output'
                values['rotation'] = self.draft['rotation']
                if self.draft['primary_scale'] != self.output['scale']:
                    values['primary_scale'] = self.draft['primary_scale']
        elif self.model['virtual_secondary_available']:
            command = 'preview_virtual_output' if self.dirty else 'configure_virtual_output_scale'
            values = dict(output=self.output['name'], scale=self.draft['primary_scale'])
        else:
            command = 'preview_output' if self.dirty else 'configure_output'
            values = self.draft
        self.request_change(command, values)

    @Slot()
    def toggle_secondary(self):
        if self.model['can_toggle_secondary']:
            self.request_change('set_virtual_secondary_connected',
                                dict(connected=not self.virtual_secondary_connected))

    def request_change(self, command, values):
        self.pending = dict(values, request=self.sequence + 1)
        if command in DISPLAY_PREVIEWS:
            self.pending['preview'] = True
        self.deadline = time.monotonic() + DISPLAY_CHANGE_TIMEOUT
        self.message = 'Requesting display change…'
        self.error = False
        self.change_error = ''
        # Set the pending identity before write: an immediate socket error may
        # synchronously clear it. Never recreate pending after such an EOF.
        self.send(command, **values)
        self.publish()

    @Slot(bool)
    def decideDisplay(self, keep):
        if not self.model['can_keep' if keep else 'can_decide']:
            return
        self.display_decision = self.sequence + 1
        self.deadline = time.monotonic() + DISPLAY_CHANGE_TIMEOUT
        self.error = False
        self.change_error = ''
        self.send('confirm_output_preview' if keep else 'revert_output_preview',
                  configuration_id=self.confirmation)
        self.publish()

    @Property(bool, constant=True)
    def diagnosticsEnabled(self):
        return bool(os.environ.get('LUMA_SETTINGS_STATE_LOG'))

    @Slot('QVariantMap')
    def recordUi(self, value):
        if value != self.ui:
            self.ui = value
            self.record()

    @Slot(QObject)
    def watchEditor(self, editor):
        if isinstance(editor, QQuickItem):
            editor.installEventFilter(self)

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.MouseButtonPress
                and event.button() == Qt.LeftButton
                and isinstance(watched, QQuickItem)
                and watched.isEnabled() and watched.property('activeFocusOnPress')
                and not watched.hasActiveFocus()):
            # Qt 6.11.3 TextInput can select all and return before restoring
            # focus on a third click, even after an intervening Reset. Restore
            # its normal press focus first; retain Qt's selection/cursor event.
            watched.forceActiveFocus(Qt.MouseFocusReason)
        return False

    @Slot(QObject, result=bool)
    def windowFocused(self, window):
        return window is not None and QGuiApplication.focusWindow() == window

    @Slot(result=bool)
    def hasAnnouncementListener(self):
        return self.announcement_listeners.available

    @Slot(QObject, bool)
    def setReverseScrolling(self, window, reversed):
        if not self.ready or not self.scrolling or self.scroll_request is not None or not self.windowFocused(window):
            return
        self.scroll_error = ''
        self.scroll_request = self.sequence + 1
        self.send('set_reverse_scrolling', reversed=reversed)
        self.publish()

    @Slot(result=bool)
    def audioInput(self):
        app = QGuiApplication.instance()
        return (self.ready and isinstance(app, SettingsApplication) and app.audio_input_window is not None
                and app.focusWindow() == app.audio_input_window)

    def authorize_audio(self, window, accessible):
        return self.ready and self.windowFocused(window) and (
            self.remote is False if accessible else self.audioInput())

    def audit(self, value):
        self.events.append(value)
        self.events = self.events[-64:]
        self.record()

    def publish(self):
        self.changed.emit()
        self.record()

    def record(self):
        destination = os.environ.get('LUMA_SETTINGS_STATE_LOG')
        if destination:
            path = Path(destination)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(dict(model=self.model, ui=self.ui, pending=self.pending, events=self.events,
                defaults=self.preferences.state()if getattr(self,'preferences',None)is not None else None)))
            temporary.replace(path)


def main():
    os.environ["QT_WAYLAND_DISABLE_WINDOWDECORATION"] = "1"
    app = SettingsApplication(sys.argv) if os.environ.get('LUMA_AUDIO_SERVER') else QGuiApplication(sys.argv)
    # On Wayland, compressed pointer frames can be dispatched after the
    # following Ctrl+A, clearing the selection. Set this after Qt initializes
    # its platform defaults, and only for the Settings process.
    if app.platformName() == 'wayland':
        app.setAttribute(Qt.AA_CompressHighFrequencyEvents, False)
    app.setApplicationName('Luma Settings')
    app.setDesktopFileName('org.luma.Settings')
    locale = QLocale.system()
    if locale.language() == QLocale.Chinese and locale.script() == QLocale.SimplifiedHanScript:
        from panel_translations import PanelTranslator
        translator = PanelTranslator(app)
        app.installTranslator(translator)
    app.setApplicationDisplayName(app.translate('Displays', 'System Settings'))
    displays = Displays()
    enable_preference_hints(announcement_listeners(app).session_bus)
    preferences = DefaultApplications(displays)
    recovery = SessionRecovery(displays)
    desktop_items = DesktopVisibilityPreference(displays, 'items', editable=True)
    desktop_calendar = DesktopVisibilityPreference(displays, 'calendar', editable=True)
    search_locations = SearchLocations(displays, editable=True)
    displays.preferences = preferences
    preferences.changed.connect(displays.record)
    appearance = Appearance(app)
    engine = QQmlApplicationEngine()
    appearance.bind_token_engine(engine)
    engine.rootContext().setContextProperty("theme", appearance)
    engine.rootContext().setContextProperty('displays', displays)
    engine.rootContext().setContextProperty('preferences', preferences)
    engine.rootContext().setContextProperty('sessionRecovery', recovery)
    engine.rootContext().setContextProperty('screenReaderSettings', ScreenReaderSettings(displays))
    engine.rootContext().setContextProperty('wallpapers', displays.wallpapers)
    engine.rootContext().setContextProperty('batteryStatus', PowerStatus(displays, details=True))
    engine.rootContext().setContextProperty('soundOutput', AudioOutput(displays, authorize=displays.authorize_audio))
    engine.rootContext().setContextProperty('desktopItemsPreference', desktop_items)
    engine.rootContext().setContextProperty('desktopCalendarPreference', desktop_calendar)
    engine.rootContext().setContextProperty('searchLocations', search_locations)
    engine.rootContext().setContextProperty('widgetSettings', WidgetExtensions(displays))
    usage = UsageTime(displays)
    engine.rootContext().setContextProperty('usageTime', usage)
    engine.rootContext().setContextProperty('keyboardSettings', displays.keyboard)
    engine.rootContext().setContextProperty('shortcutSettings', displays.shortcuts)
    if section := startup_section(sys.argv[1:]):
        engine.setInitialProperties(dict(section=section, sectionTrail=[section]))
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name('Displays.qml'))))
    if not engine.rootObjects():
        return 1
    show_window_with_work_area(engine.rootObjects()[0], displays.changed,
                               lambda: displays.output.get('work_area', {}), fallback_size=(320, 300))
    try:
        return app.exec()
    finally:
        displays.keyboard.close()
        usage.close()
        displays.wallpapers.close()


if __name__ == '__main__':
    raise SystemExit(main())
