"""Select the wheel's unmodified Qt for individual Portal child processes."""
import os
from pathlib import Path

from qt_runtime import (GUI_LIBRARY_ENV, GUI_NOTIFY_SHA256_ENV, GUI_SHA256_ENV,
                        PLUGIN_ENV, PLUGIN_SHA256_ENV, PREFIX_ENV)


def upstream_child_environment(parent):
    # prepare(..., 'luma') puts the project libraries ahead of the wheel.
    # Keep that selection for Files and the other children of this backend.
    env = dict(parent)
    if project := env.get(GUI_LIBRARY_ENV):
        project_lib = str(Path(project).parent)
        env['LD_LIBRARY_PATH'] = os.pathsep.join(path for path in env['LD_LIBRARY_PATH'].split(os.pathsep)
                                                 if path and path != project_lib)
    for key in (GUI_LIBRARY_ENV, GUI_SHA256_ENV, GUI_NOTIFY_SHA256_ENV, PLUGIN_ENV, PLUGIN_SHA256_ENV,
                PREFIX_ENV, 'LUMA_SHELL_INPUT_RECEIPTS', 'QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH'):
        env.pop(key, None)
    return env
