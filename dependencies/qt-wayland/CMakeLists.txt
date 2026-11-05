# Build the pinned Qt Wayland module with Qt's own sources, header generation,
# protocol scanner and symbol version script. Core/Gui remain the PySide wheels.
cmake_minimum_required(VERSION 3.22)
project(LumaQtWayland VERSION 6.11.3 LANGUAGES C CXX)
set(QT_SKIP_AUTO_PLUGIN_INCLUSION ON)
find_package(Qt6BuildInternals 6.11.3 EXACT REQUIRED)
find_package(Qt6 6.11.3 EXACT REQUIRED COMPONENTS Core Gui DBus CorePrivate GuiPrivate WaylandScannerTools)
foreach(module Core Gui DBus)
    foreach(suffix "" _RELEASE _RELWITHDEBINFO _MINSIZEREL)
        set_property(TARGET Qt6::${module} PROPERTY IMPORTED_LOCATION${suffix}
            "${LUMA_QT_RUNTIME_LIBS}/libQt6${module}.so.6")
    endforeach()
endforeach()
qt_build_repo_begin()
qt_make_features_available(Qt6::GuiPrivate)
# The existing wheel plugins are kept. Only rebuild the client library here.
set(QT_FEATURE_wayland_client OFF)
find_package(Wayland REQUIRED COMPONENTS Client Cursor)
find_package(WaylandScanner REQUIRED)
add_subdirectory("${LUMA_QT_SOURCE_DIR}/src/plugins/platforms/wayland" wayland)
set_property(TARGET WaylandClient PROPERTY BUILD_WITH_INSTALL_RPATH ON)
install(TARGETS WaylandClient LIBRARY DESTINATION lib COMPONENT LumaRuntime)
qt_build_repo_end()
