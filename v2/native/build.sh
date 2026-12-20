#!/bin/sh
set -eu
cd "$(dirname "$0")"
: "${RKNN_INCLUDE:?Set RKNN_INCLUDE to the directory containing rknn_api.h}"
cc=${CC:-aarch64-linux-gnu-gcc}
"$cc" -std=c11 -O2 -Wall -Wextra -Werror -fPIC -shared -I"$RKNN_INCLUDE" infer.c -o infer.so
"$cc" -std=c11 -O2 -Wall -Wextra -Werror -static capture.c -o capture
