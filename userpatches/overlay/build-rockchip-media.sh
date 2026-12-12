#!/usr/bin/env bash
# RUN THIS MANUALLY on a booted board first (not in the image build) to prove hardware encode works.
# Once it works, move the proven steps into customize-image.sh.
# NOTE: repo build steps below are unverified here; check each README if a step fails.
set -euo pipefail
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO=sudo
WORK=$(mktemp -d); cd "$WORK"
$SUDO apt-get update
$SUDO apt-get install -y build-essential git cmake meson ninja-build pkg-config autoconf automake libtool \
  libdrm-dev libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev libgstreamer-plugins-bad1.0-dev

# Rockchip Media Process Platform userspace library (Apache-2.0)
git clone --depth=1 https://github.com/rockchip-linux/mpp
cmake -S mpp -B mpp/build -DCMAKE_BUILD_TYPE=Release -DRKPLATFORM=ON -DHAVE_DRM=ON
cmake --build mpp/build -j"$(nproc)"
$SUDO cmake --install mpp/build
$SUDO ldconfig

# GStreamer plugin exposing mpph264enc / mpph265enc (LGPL)
git clone --depth=1 https://github.com/rockchip-linux/gstreamer-rockchip
cd gstreamer-rockchip
./autogen.sh --disable-gtk-doc
make -j"$(nproc)"
$SUDO make install
cd /; rm -rf "$WORK"
echo "Done. Now run: beacon-test-encode"
