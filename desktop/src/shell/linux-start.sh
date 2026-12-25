#!/bin/sh
# Starts the app on Linux. The system's font library writes its cache before any of the app's own
# code runs, so the app's cache folder has to be set out here. main.ts uses the same folder.
export XDG_CACHE_HOME="$HOME/.cache/cgt-calc test build"
exec "$(dirname "$(readlink -f "$0")")/cgt-calc-testbuild" "$@"
