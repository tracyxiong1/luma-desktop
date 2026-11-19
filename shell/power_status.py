"""Read the system's UPower display device while Control Center is open."""
import math

from system_service_status import SystemServiceStatus

SERVICE = 'org.freedesktop.UPower'
DEVICE = f'{SERVICE}.Device'
DISPLAY = '/org/freedesktop/UPower/devices/DisplayDevice'
PROPERTIES = ('IsPresent', 'Type', 'State', 'Percentage', 'WarningLevel')


class PowerStatus(SystemServiceStatus):
    def __init__(self, parent):
        super().__init__(SERVICE, parent)

    def refresh_service(self):
        self.read_properties(DISPLAY, DEVICE, PROPERTIES, self._publish_device)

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
            self._publish(status='ready', ups=kind == 3, percentage=percentage,
                          state=state if type(state) is int and 1 <= state <= 6 else 0,
                          warning=warning if type(warning) is int and 3 <= warning <= 5 else 0)
