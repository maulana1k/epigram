#!/bin/sh
# Spike build: system clang, no CMake, no link-time ORT dependency.
set -eu
cd "$(dirname "$0")"
mkdir -p build
CFLAGS="-std=c11 -O2 -Wall -Wextra -Wno-unused-parameter -Iinclude"
clang $CFLAGS -o build/spike spike.c
clang $CFLAGS -DSPIKE_LIB -dynamiclib -fvisibility=hidden -o build/libspike.dylib spike.c
echo "built build/spike build/libspike.dylib"
