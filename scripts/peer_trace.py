"""Keep paired benchmark diagnostics off the exporter's synchronous disk path."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil


@contextmanager
def delivery_log(run, memory):
    destination = run / 'remote-exporter-1.log'
    if not memory:
        yield destination, None
        return
    # The probe and exporter use separate file offsets. In particular,
    # inspecting a live trace cannot rewind output being written by the child.
    with os.fdopen(os.memfd_create('luma-exporter-trace'), 'rb') as log:
        reader = Path(f'/proc/self/fd/{log.fileno()}')
        try:
            yield reader, log.fileno()
        finally:
            # Unwind after launch() has stopped the exporter, even on an
            # assertion. Preserve the same local evidence as a normal run.
            if run.is_dir() and reader.stat().st_size:
                with reader.open('rb') as source, destination.open('xb') as archive:
                    shutil.copyfileobj(source, archive)
