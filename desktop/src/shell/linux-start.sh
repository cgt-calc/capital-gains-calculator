#!/bin/sh
# Starts the app on Linux. The system's font library writes its cache before any of the app's own
# code runs, so the app's cache folder has to be set out here. main.ts uses the same folder.
export XDG_CACHE_HOME="$HOME/.cache/cgt-calc test build"
# The graphics library would keep a cache too, of which the app has no use.
export MESA_SHADER_CACHE_DISABLE=true
exec "$(dirname "$(readlink -f "$0")")/cgt-calc-testbuild" "$@"
