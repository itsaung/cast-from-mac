#!/bin/sh
# Builds the system-audio tap and the window-capture helper next to this script.
set -e
cd "$(dirname "$0")"
xcrun swiftc -O -swift-version 5 \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker Info.plist \
    systap.swift -o systap
xcrun swiftc -O -swift-version 5 \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker wincast.plist \
    wincast.swift -o wincast
echo "built $(pwd)/systap and $(pwd)/wincast"
