"""Read the UPower display device for the desktop's power status views."""
import math

from PySide6.QtCore import Slot

from system_service_status import SystemServiceStatus

SERVICE = 'org.freedesktop.UPower'
DEVICE = f'{SERVICE}.Device'
ROOT = '/org/freedesktop/UPower'
DISPLAY = '/org/freedesktop/UPower/devices/DisplayDevice'
PROPERTIES = ('IsPresent', 'Type', 'State', 'Percentage', 'WarningLevel')


class PowerStatus(SystemServiceStatus):
    def __init__(self, parent, *, details=False):
        super().__init__(SERVICE, parent)
        self._details = details
        self._expanded = False

    @Slot(bool)
    def watchPanel(self, expanded):
        # Keep the bar current without running the popup's fast poll all day.
        self._expanded = expanded
        self._timer.setInterval(2000 if expanded else 15000)
        self.watch(True)
        if expanded:
            self._refresh()

    def refresh_service(self):
        if not (self._details or self._expanded):
            self.read_properties(DISPLAY, DEVICE, PROPERTIES, self._publish_device)
            return

        # Both replies belong to the unique owner resolved by this refresh.
        values = {}

        def receive(part):
            values.update(part)
            if 'OnBattery' in values and 'IsPresent' in values:
                self._publish_device(values)

        self.read_properties(ROOT, SERVICE, ('OnBattery',), receive)
        self.read_properties(DISPLAY, DEVICE, (*PROPERTIES, 'TimeToEmpty', 'TimeToFull'), receive)

    def _publish_device(self, values):
        present, kind = values['IsPresent'], values['Type']
        if present is False:
            self._publish(status='absent')
        elif present is not True or kind not in (2, 3):
            self._publish(status='unavailable')
        else:
            level = values['Percentage']
            percentage = math.floor(level + .5) if type(level) is float and 0 <= level <= 100 else -1
            state, warning = values['State'], values['WarningLevel']
            state = state if type(state) is int and 1 <= state <= 6 else 0
            view = dict(status='ready', ups=kind == 3, percentage=percentage, state=state,
                        warning=warning if type(warning) is int and 3 <= warning <= 5 else 0)
            if 'OnBattery' in values:
                on_battery = values['OnBattery']
                estimate_property = {1: 'TimeToFull', 2: 'TimeToEmpty'}.get(state)
                estimate = values.get(estimate_property) if kind == 2 else None
                view['on_battery'] = on_battery if type(on_battery) is bool else None
                view['estimate_seconds'] = estimate if type(estimate) is int and 0 < estimate < 2**53 else 0
            self._publish(**view)
