"""Environment for the selected private WebRTC runtime."""


def worker_environment(runtime, registry):
    libraries = runtime / 'root/usr/lib/x86_64-linux-gnu'
    plugins = runtime / 'plugins'
    scanner = libraries / 'gstreamer1.0/gstreamer-1.0/gst-plugin-scanner'
    for required in (plugins / 'libgstwebrtc.so', libraries / 'libgstreamer-1.0.so.0', scanner):
        if not required.is_file():
            raise RuntimeError(f'Incomplete WebRTC runtime at {runtime}. Run scripts/bootstrap-webrtc.sh.')
    return dict(LD_LIBRARY_PATH=str(libraries),
                GI_TYPELIB_PATH=str(libraries / 'girepository-1.0'),
                PYTHONPATH=str(runtime / 'root/usr/lib/python3/dist-packages'),
                GST_PLUGIN_PATH='', GST_PLUGIN_PATH_1_0='',
                GST_PLUGIN_SYSTEM_PATH=str(plugins), GST_PLUGIN_SYSTEM_PATH_1_0=str(plugins),
                GST_PLUGIN_SCANNER=str(scanner), GST_PLUGIN_SCANNER_1_0=str(scanner),
                GST_REGISTRY=str(registry), GST_REGISTRY_1_0=str(registry))
