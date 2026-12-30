# Local to one hosted job. The image, user data and downloaded packages are never published.
FROM debian:bookworm
ARG UID
ARG GID
COPY packages /tmp/packages
COPY ime-host-packages.tsv /tmp/ime
RUN set -eu; export DEBIAN_FRONTEND=noninteractive; \
    apt-get -q -o Acquire::Retries=3 update; \
    apt-get -q -o Acquire::Retries=3 install -y --no-install-recommends \
        build-essential ca-certificates curl git patch pkg-config python3-venv python3-pip \
        zlib1g-dev libssl-dev libelf-dev libffi-dev libbsd-dev \
        python3-gi python3-gi-cairo python3-pil gir1.2-gtk-3.0 libuv1 libxml2 libglib2.0-0 liblzo2-2 \
        dbus-daemon dbus-bin dbus-x11 procps file xz-utils libegl1 libgl1-mesa-dri libgl1 \
        libxkbcommon0 xkb-data libwayland-client0 libwayland-cursor0 libwayland-egl1 \
        libwayland-server0 libfontconfig1 libpangoft2-1.0-0 libpangocairo-1.0-0 xdotool \
        libx11-xcb1 x11-xkb-utils x11-utils x11-xserver-utils xauth libxcvt0 libxfont2 \
        libxres1 libxcursor1 libxcb-cursor0 libglu1-mesa libxkbcommon-x11-0 libsm6 libxcb-xinerama0 \
        libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxcb-xkb1 \
        libxtst6 libxss1 libnotify4 libsecret-1-0 libvulkan1 fonts-liberation fonts-noto-cjk \
        fonts-dejavu-core xfonts-base adwaita-icon-theme hicolor-icon-theme shared-mime-info \
        libglib2.0-bin libgtk-3-bin gsettings-desktop-schemas xdg-utils desktop-file-utils chromium chromium-sandbox \
        qtwayland5 qt6-wayland fcitx5-frontend-gtk3 fcitx5-frontend-qt5 fcitx5-frontend-qt6 \
        libreoffice-gtk3 ffmpeg mpv mediainfo frei0r-plugins $(awk '{print $1 "=" $2}' /tmp/ime) $(cat /tmp/packages); \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --gid "$GID" luma; useradd --create-home --uid "$UID" --gid "$GID" luma; \
    dbus-uuidgen --ensure
# Extract verified archives without running vendor install scripts or adding apt repositories.
RUN --mount=type=bind,target=/input --network=none set -eu; \
    for archive in /input/*.deb; do \
        if [ -f "$archive" ]; then dpkg-deb -x "$archive" /; fi; \
    done; \
    if [ -x /opt/wechat/wechat ]; then ln -sf /opt/wechat/wechat /usr/bin/wechat; fi; \
    if [ -x /opt/bytedance/feishu/bytedance-feishu ]; then \
        ln -sf /opt/bytedance/feishu/bytedance-feishu /usr/bin/bytedance-feishu-stable; \
    fi; \
    if [ -x /opt/google/chrome/google-chrome ]; then ln -sf /opt/google/chrome/google-chrome /usr/bin/google-chrome; fi; \
    update-desktop-database /usr/share/applications
ENV LANG=C.UTF-8 LC_ALL=C.UTF-8 USER=luma LOGNAME=luma HOME=/home/luma SHELL=/bin/bash
USER luma
WORKDIR /luma
