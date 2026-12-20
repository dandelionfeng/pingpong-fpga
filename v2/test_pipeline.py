import errno
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

V2_DIR = Path(__file__).resolve().parent
if str(V2_DIR) not in sys.path:
    sys.path.insert(0, str(V2_DIR))

from inputs import recorded, stereo
from movement import cpu_mask, reduced, refine
from detection import Detector, ROOT, decode, identity, letterbox


_V4L2_MOCK_C = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#undef open
#undef open64
#undef ioctl
#undef poll
#undef close

typedef int (*open_fn_t)(const char *, int, ...);
typedef int (*open2_fn_t)(const char *, int);
typedef int (*close_fn_t)(int);
typedef int (*ioctl_fn_t)(int, unsigned long, void *);
typedef int (*poll_fn_t)(struct pollfd *, nfds_t, int);

static int g_mock_fd = -1;
static unsigned g_buf_count = 0;
static unsigned g_buf_size = 65536;
static unsigned g_q_ring[512];
static unsigned g_q_head = 0;
static unsigned g_q_tail = 0;
static unsigned g_q_count = 0;
static uint8_t g_is_queued[512];

static int g_auto_val = V4L2_EXPOSURE_APERTURE_PRIORITY;
static int g_abs_val = 150;
static unsigned g_s_ctrl_auto = 0;
static unsigned g_s_ctrl_abs = 0;
static unsigned g_g_ctrl_auto = 0;
static unsigned g_g_ctrl_abs = 0;
static unsigned g_qbuf_total = 0;
static unsigned g_dqbuf_total = 0;
static unsigned g_streamon_calls = 0;
static unsigned g_streamoff_calls = 0;
static unsigned g_step_idx = 0;
static unsigned g_repeat_count = 0;
static int g_inited = 0;

static int env_int(const char *name, int def_val) {
    const char *v = getenv(name);
    if (!v || !v[0]) return def_val;
    return atoi(v);
}

static size_t build_gray_jpeg(uint8_t *dst, size_t cap, unsigned w, unsigned h) {
    unsigned blocks = (w / 8u) * (h / 8u);
    size_t entropy_bytes = ((size_t)blocks * 2u + 7u) / 8u;
    size_t total = 2u + 69u + 13u + 22u + 22u + 10u + entropy_bytes + 2u;
    if (total > cap) return 0;
    size_t p = 0;
    dst[p++] = 0xFFu; dst[p++] = 0xD8u;
    dst[p++] = 0xFFu; dst[p++] = 0xDBu; dst[p++] = 0x00u; dst[p++] = 0x43u; dst[p++] = 0x00u;
    memset(dst + p, 0x10, 64); p += 64;
    uint8_t sof[13] = {
        0xFFu, 0xC0u, 0x00u, 0x0Bu, 0x08u,
        (uint8_t)(h >> 8), (uint8_t)(h & 0xFFu),
        (uint8_t)(w >> 8), (uint8_t)(w & 0xFFu),
        0x01u, 0x01u, 0x11u, 0x00u
    };
    memcpy(dst + p, sof, sizeof(sof)); p += sizeof(sof);
    uint8_t dht_dc[22] = {0xFFu, 0xC4u, 0x00u, 0x14u, 0x00u, 0x01u};
    memcpy(dst + p, dht_dc, sizeof(dht_dc)); p += sizeof(dht_dc);
    uint8_t dht_ac[22] = {0xFFu, 0xC4u, 0x00u, 0x14u, 0x10u, 0x01u};
    memcpy(dst + p, dht_ac, sizeof(dht_ac)); p += sizeof(dht_ac);
    uint8_t sos[10] = {0xFFu, 0xDAu, 0x00u, 0x08u, 0x01u, 0x01u, 0x00u, 0x00u, 0x3Fu, 0x00u};
    memcpy(dst + p, sos, sizeof(sos)); p += sizeof(sos);
    memset(dst + p, 0x00, entropy_bytes); p += entropy_bytes;
    dst[p++] = 0xFFu; dst[p++] = 0xD9u;
    return p;
}

static void write_state_out(void) {
    const char *out = getenv("V4L2_MOCK_STATE_OUT");
    if (!out || !out[0]) return;
    FILE *f = fopen(out, "w");
    if (!f) return;
    fprintf(
        f,
        "{\"s_ctrl_auto_calls\":%u,\"s_ctrl_abs_calls\":%u,"
        "\"g_ctrl_auto_calls\":%u,\"g_ctrl_abs_calls\":%u,"
        "\"final_auto\":%d,\"final_abs\":%d,"
        "\"reqbufs_count\":%u,\"qbuf_total\":%u,\"dqbuf_total\":%u,"
        "\"queued_at_end\":%u,\"streamon_calls\":%u,\"streamoff_calls\":%u}\n",
        g_s_ctrl_auto, g_s_ctrl_abs,
        g_g_ctrl_auto, g_g_ctrl_abs,
        g_auto_val, g_abs_val,
        g_buf_count, g_qbuf_total, g_dqbuf_total,
        g_q_count, g_streamon_calls, g_streamoff_calls
    );
    fclose(f);
}

static void init_mock_state(void) {
    if (g_inited) return;
    g_inited = 1;
    g_auto_val = env_int("V4L2_MOCK_INIT_AUTO", V4L2_EXPOSURE_APERTURE_PRIORITY);
    g_abs_val = env_int("V4L2_MOCK_INIT_ABS", 150);
    g_buf_size = (unsigned)env_int("V4L2_MOCK_BUF_SIZE", 65536);
}

static int current_token(char *out, size_t cap, int *is_repeating) {
    const char *spec = getenv("V4L2_MOCK_FRAMES");
    if (!spec || !spec[0]) spec = "ok:0:100:5000:1:0+";
    unsigned idx = 0;
    const char *p = spec;
    const char *last_start = spec;
    size_t last_len = 0;
    while (*p) {
        const char *semi = strchr(p, ';');
        size_t len = semi ? (size_t)(semi - p) : strlen(p);
        last_start = p;
        last_len = len;
        if (idx == g_step_idx) {
            int rep = (len > 0 && p[len - 1] == '+');
            size_t copy_len = rep ? (len - 1) : len;
            if (copy_len >= cap) copy_len = cap - 1;
            memcpy(out, p, copy_len);
            out[copy_len] = '\0';
            *is_repeating = rep;
            return 0;
        }
        if (!semi) break;
        p = semi + 1;
        ++idx;
    }
    if (last_len > 0 && last_start[last_len - 1] == '+') {
        size_t copy_len = last_len - 1;
        if (copy_len >= cap) copy_len = cap - 1;
        memcpy(out, last_start, copy_len);
        out[copy_len] = '\0';
        *is_repeating = 1;
        return 0;
    }
    return -1;
}

static int match_mock_dev(const char *path) {
    const char *target = getenv("V4L2_MOCK_DEV");
    if (!target || !target[0]) target = "/dev/mock_video0";
    return path && strcmp(path, target) == 0;
}

static int open_mock_dev(void) {
    init_mock_state();
    const char *must_locked = getenv("V4L2_MOCK_ASSERT_LOCKED_FILE");
    if (must_locked && must_locked[0]) {
        void *sym = dlsym(RTLD_NEXT, "open");
        open_fn_t real_open = NULL;
        memcpy(&real_open, &sym, sizeof(real_open));
        void *csym = dlsym(RTLD_NEXT, "close");
        close_fn_t real_close = NULL;
        memcpy(&real_close, &csym, sizeof(real_close));
        int lfd = real_open(must_locked, O_RDWR | O_CLOEXEC, 0);
        if (lfd < 0) {
            errno = ENOLCK;
            return -1;
        }
        int lrc = flock(lfd, LOCK_EX | LOCK_NB);
        int lerr = errno;
        real_close(lfd);
        if (lrc == 0 || (lerr != EAGAIN && lerr != EWOULDBLOCK)) {
            errno = EPROTO;
            return -1;
        }
    }
    int open_err = env_int("V4L2_MOCK_OPEN_ERRNO", 0);
    if (open_err != 0) {
        errno = open_err;
        return -1;
    }
    int fd = memfd_create("v4l2_mock", MFD_CLOEXEC);
    if (fd < 0) return -1;
    g_mock_fd = fd;
    return fd;
}

int open(const char *path, int flags, ...) {
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    if (match_mock_dev(path)) return open_mock_dev();
    void *sym = dlsym(RTLD_NEXT, "open");
    open_fn_t real_open = NULL;
    memcpy(&real_open, &sym, sizeof(real_open));
    return real_open(path, flags, mode);
}

int open64(const char *path, int flags, ...) {
    mode_t mode = 0;
    if (flags & O_CREAT) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    if (match_mock_dev(path)) return open_mock_dev();
    void *sym = dlsym(RTLD_NEXT, "open64");
    open_fn_t real_open64 = NULL;
    memcpy(&real_open64, &sym, sizeof(real_open64));
    return real_open64(path, flags, mode);
}

int __open_2(const char *path, int oflag) {
    if (match_mock_dev(path)) return open_mock_dev();
    void *sym = dlsym(RTLD_NEXT, "__open_2");
    open2_fn_t real_fn = NULL;
    memcpy(&real_fn, &sym, sizeof(real_fn));
    return real_fn(path, oflag);
}

int __open64_2(const char *path, int oflag) {
    if (match_mock_dev(path)) return open_mock_dev();
    void *sym = dlsym(RTLD_NEXT, "__open64_2");
    open2_fn_t real_fn = NULL;
    memcpy(&real_fn, &sym, sizeof(real_fn));
    return real_fn(path, oflag);
}

int close(int fd) {
    if (fd >= 0 && fd == g_mock_fd) {
        write_state_out();
        g_mock_fd = -1;
    }
    void *sym = dlsym(RTLD_NEXT, "close");
    close_fn_t real_close = NULL;
    memcpy(&real_close, &sym, sizeof(real_close));
    return real_close(fd);
}

static int handle_poll(struct pollfd *fds, nfds_t nfds, int timeout) {
    if (g_mock_fd >= 0 && nfds == 1 && fds[0].fd == g_mock_fd) {
        char tok[128];
        int rep = 0;
        if (current_token(tok, sizeof(tok), &rep) < 0) {
            usleep(5000);
            return 0;
        }
        if (strcmp(tok, "poll_timeout") == 0) {
            usleep(5000);
            return 0;
        }
        if (strcmp(tok, "poll_hup") == 0) {
            fds[0].revents = POLLERR | POLLHUP;
            return 1;
        }
        int delay_us = env_int("V4L2_MOCK_DELAY_US", 4000);
        if (delay_us > 0) usleep((useconds_t)delay_us);
        if (g_q_count == 0) return 0;
        fds[0].revents = POLLIN;
        return 1;
    }
    void *sym = dlsym(RTLD_NEXT, "poll");
    poll_fn_t real_poll = NULL;
    memcpy(&real_poll, &sym, sizeof(real_poll));
    return real_poll(fds, nfds, timeout);
}

int poll(struct pollfd *fds, nfds_t nfds, int timeout) {
    return handle_poll(fds, nfds, timeout);
}

int __poll_chk(struct pollfd *fds, nfds_t nfds, int timeout, size_t fdslen) {
    (void)fdslen;
    return handle_poll(fds, nfds, timeout);
}

static int write_buf_slot(unsigned idx, const uint8_t *data, size_t len) {
    if (len > g_buf_size) len = g_buf_size;
    off_t off = (off_t)idx * (off_t)g_buf_size;
    ssize_t w = pwrite(g_mock_fd, data, len, off);
    return (w == (ssize_t)len) ? 0 : -1;
}

int ioctl(int fd, unsigned long req, ...) {
    va_list ap;
    va_start(ap, req);
    void *arg = va_arg(ap, void *);
    va_end(ap);

    if (fd < 0 || fd != g_mock_fd) {
        void *sym = dlsym(RTLD_NEXT, "ioctl");
        ioctl_fn_t real_ioctl = NULL;
        memcpy(&real_ioctl, &sym, sizeof(real_ioctl));
        return real_ioctl(fd, req, arg);
    }

    if (req == VIDIOC_S_FMT) {
        struct v4l2_format *fmt = (struct v4l2_format *)arg;
        fmt->fmt.pix.width = (unsigned)env_int("V4L2_MOCK_FMT_W", 2560);
        fmt->fmt.pix.height = (unsigned)env_int("V4L2_MOCK_FMT_H", 720);
        const char *fourcc = getenv("V4L2_MOCK_FMT_PIX");
        if (fourcc && strcmp(fourcc, "YUYV") == 0) {
            fmt->fmt.pix.pixelformat = V4L2_PIX_FMT_YUYV;
        } else {
            fmt->fmt.pix.pixelformat = V4L2_PIX_FMT_MJPEG;
        }
        return 0;
    }

    if (req == VIDIOC_S_PARM) {
        return 0;
    }

    if (req == VIDIOC_S_CTRL) {
        struct v4l2_control *c = (struct v4l2_control *)arg;
        if (c->id == V4L2_CID_EXPOSURE_AUTO) ++g_s_ctrl_auto;
        if (c->id == V4L2_CID_EXPOSURE_ABSOLUTE) ++g_s_ctrl_abs;
        int s_err = env_int("V4L2_MOCK_S_CTRL_ERRNO", 0);
        if (s_err != 0) {
            errno = s_err;
            return -1;
        }
        if (c->id == V4L2_CID_EXPOSURE_AUTO) {
            int mask = env_int("V4L2_MOCK_AUTO_MASK", (1 << 0) | (1 << 1) | (1 << 3));
            if (c->value < 0 || c->value > 15 || !(mask & (1 << c->value))) {
                errno = EINVAL;
                return -1;
            }
            if (!env_int("V4L2_MOCK_IGNORE_AUTO_SET", 0)) {
                g_auto_val = c->value;
            }
            return 0;
        }
        if (c->id == V4L2_CID_EXPOSURE_ABSOLUTE) {
            int abs_err = env_int("V4L2_MOCK_S_ABS_ERRNO", 0);
            if (abs_err != 0) {
                errno = abs_err;
                return -1;
            }
            int q_override = env_int("V4L2_MOCK_QUANT_VALUE", -999999);
            if (q_override != -999999) {
                g_abs_val = q_override;
            } else {
                int step = env_int("V4L2_MOCK_QUANT_STEP", 1);
                g_abs_val = step > 1 ? (c->value / step) * step : c->value;
            }
            return 0;
        }
        errno = EINVAL;
        return -1;
    }

    if (req == VIDIOC_G_CTRL) {
        struct v4l2_control *c = (struct v4l2_control *)arg;
        if (c->id == V4L2_CID_EXPOSURE_AUTO) ++g_g_ctrl_auto;
        if (c->id == V4L2_CID_EXPOSURE_ABSOLUTE) ++g_g_ctrl_abs;
        int g_err = env_int("V4L2_MOCK_G_CTRL_ERRNO", 0);
        if (g_err != 0) {
            errno = g_err;
            return -1;
        }
        if (c->id == V4L2_CID_EXPOSURE_AUTO) {
            c->value = g_auto_val;
            return 0;
        }
        if (c->id == V4L2_CID_EXPOSURE_ABSOLUTE) {
            int g_abs_err = env_int("V4L2_MOCK_G_ABS_ERRNO", 0);
            if (g_abs_err != 0) {
                errno = g_abs_err;
                return -1;
            }
            c->value = g_abs_val;
            return 0;
        }
        errno = EINVAL;
        return -1;
    }

    if (req == VIDIOC_REQBUFS) {
        struct v4l2_requestbuffers *r = (struct v4l2_requestbuffers *)arg;
        int cnt = env_int("V4L2_MOCK_REQBUFS_COUNT", (int)r->count);
        r->count = (unsigned)cnt;
        g_buf_count = r->count;
        g_q_head = g_q_tail = g_q_count = 0;
        memset(g_is_queued, 0, sizeof(g_is_queued));
        if (g_buf_count >= 1 && g_buf_count <= 256 && g_buf_size > 0) {
            if (ftruncate(g_mock_fd, (off_t)g_buf_count * (off_t)g_buf_size) < 0) return -1;
        }
        return 0;
    }

    if (req == VIDIOC_QUERYBUF) {
        struct v4l2_buffer *b = (struct v4l2_buffer *)arg;
        if (b->index >= g_buf_count) {
            errno = EINVAL;
            return -1;
        }
        b->length = g_buf_size;
        b->m.offset = b->index * g_buf_size;
        b->bytesused = 0;
        b->flags = 0;
        return 0;
    }

    if (req == VIDIOC_QBUF) {
        struct v4l2_buffer *b = (struct v4l2_buffer *)arg;
        if (b->index >= g_buf_count || b->index >= 512 || g_is_queued[b->index]) {
            errno = EINVAL;
            return -1;
        }
        g_is_queued[b->index] = 1;
        g_q_ring[g_q_tail % 512] = b->index;
        ++g_q_tail;
        ++g_q_count;
        ++g_qbuf_total;
        return 0;
    }

    if (req == VIDIOC_STREAMON) {
        ++g_streamon_calls;
        int rev = env_int("V4L2_MOCK_REVERT_ON_STREAMON", -999999);
        if (rev != -999999) g_auto_val = rev;
        int stream_abs = env_int("V4L2_MOCK_STREAMON_ABS", -999999);
        if (stream_abs != -999999) g_abs_val = stream_abs;
        return 0;
    }

    if (req == VIDIOC_STREAMOFF) {
        ++g_streamoff_calls;
        write_state_out();
        return 0;
    }

    if (req == VIDIOC_DQBUF) {
        char tok[128];
        int rep = 0;
        if (current_token(tok, sizeof(tok), &rep) < 0) {
            errno = EAGAIN;
            return -1;
        }
        if (strcmp(tok, "eagain") == 0) {
            if (!rep) ++g_step_idx;
            errno = EAGAIN;
            return -1;
        }
        if (g_q_count == 0) {
            errno = EAGAIN;
            return -1;
        }
        unsigned idx = g_q_ring[g_q_head % 512];
        ++g_q_head;
        --g_q_count;
        g_is_queued[idx] = 0;
        ++g_dqbuf_total;

        struct v4l2_buffer *b = (struct v4l2_buffer *)arg;
        b->index = idx;
        b->length = g_buf_size;
        b->flags = 0;
        b->sequence = 0;
        b->timestamp.tv_sec = 0;
        b->timestamp.tv_usec = 0;

        unsigned step_delta = rep ? g_repeat_count++ : 0u;
        if (!rep) {
            ++g_step_idx;
            g_repeat_count = 0;
        }

        uint8_t scratch[32768];
        if (strncmp(tok, "ok:", 3) == 0) {
            unsigned seq = 0, mono = 1, pad = 0;
            long long sec = 100, usec = 1000;
            sscanf(tok + 3, "%u:%lld:%lld:%u:%u", &seq, &sec, &usec, &mono, &pad);
            seq += step_delta;
            if (step_delta > 0) {
                long long total_us = usec + (long long)step_delta * 16667LL;
                sec += total_us / 1000000LL;
                usec = total_us % 1000000LL;
            }
            size_t jlen = build_gray_jpeg(scratch, sizeof(scratch), 2560, 720);
            if (pad > 0 && jlen + pad <= sizeof(scratch)) {
                memset(scratch + jlen, 0, pad);
                jlen += pad;
            }
            write_buf_slot(idx, scratch, jlen);
            b->bytesused = (unsigned)jlen;
            b->sequence = seq;
            b->timestamp.tv_sec = (time_t)sec;
            b->timestamp.tv_usec = (suseconds_t)usec;
            b->flags = mono ? V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC : 0;
            return 0;
        }
        if (strncmp(tok, "err_flag:", 9) == 0) {
            unsigned seq = (unsigned)atoi(tok + 9) + step_delta;
            b->sequence = seq;
            b->bytesused = 64;
            b->flags = V4L2_BUF_FLAG_ERROR;
            return 0;
        }
        if (strncmp(tok, "zero_bytes:", 11) == 0) {
            b->sequence = (unsigned)atoi(tok + 11) + step_delta;
            b->bytesused = 0;
            return 0;
        }
        if (strncmp(tok, "over_bytes:", 11) == 0) {
            b->sequence = (unsigned)atoi(tok + 11) + step_delta;
            b->bytesused = g_buf_size + 128u;
            return 0;
        }
        if (strncmp(tok, "trunc_jpeg:", 11) == 0) {
            size_t jlen = build_gray_jpeg(scratch, sizeof(scratch), 2560, 720);
            size_t half = jlen / 2u;
            write_buf_slot(idx, scratch, half);
            b->sequence = (unsigned)atoi(tok + 11) + step_delta;
            b->bytesused = (unsigned)half;
            b->timestamp.tv_sec = 100;
            b->timestamp.tv_usec = 5000;
            b->flags = V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC;
            return 0;
        }
        if (strncmp(tok, "wrong_dim:", 10) == 0) {
            size_t jlen = build_gray_jpeg(scratch, sizeof(scratch), 1280, 720);
            write_buf_slot(idx, scratch, jlen);
            b->sequence = (unsigned)atoi(tok + 10) + step_delta;
            b->bytesused = (unsigned)jlen;
            b->timestamp.tv_sec = 100;
            b->timestamp.tv_usec = 5000;
            b->flags = V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC;
            return 0;
        }
        if (strncmp(tok, "trailing_garbage:", 17) == 0) {
            size_t jlen = build_gray_jpeg(scratch, sizeof(scratch), 2560, 720);
            scratch[jlen++] = 0xFFu;
            scratch[jlen++] = 0xD8u;
            write_buf_slot(idx, scratch, jlen);
            b->sequence = (unsigned)atoi(tok + 17) + step_delta;
            b->bytesused = (unsigned)jlen;
            b->timestamp.tv_sec = 100;
            b->timestamp.tv_usec = 5000;
            b->flags = V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC;
            return 0;
        }
        if (strncmp(tok, "bad_index:", 10) == 0) {
            b->index = (unsigned)atoi(tok + 10);
            b->bytesused = 128;
            return 0;
        }
        errno = EIO;
        return -1;
    }

    errno = ENOTTY;
    return -1;
}
"""


_POSIX_VERIFY_PY = r"""
import csv
import ctypes as ct
import errno
import fcntl
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time

work = Path(sys.argv[1])
repo_v2 = Path(sys.argv[2])
capture_bin = work / "capture_host"
mock_so = work / "libv4l2_mock.so"
fpga_so = work / "libfpga_motion_host.so"

def run_cap(cwd, args, env_extra=None, timeout=10.0):
    env = os.environ.copy()
    env["LD_PRELOAD"] = str(mock_so)
    if env_extra:
        for k, v in env_extra.items():
            env[k] = str(v)
    t0 = time.monotonic()
    p = subprocess.run(
        [str(capture_bin)] + [str(a) for a in args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return p, time.monotonic() - t0

# 1. CLI validation (no device opened)
d_cli = work / "cli"
d_cli.mkdir()
state_cli = d_cli / "state.json"
for bad_args in (
    [],
    ["/dev/mock_video0", "1"],
    ["/dev/mock_video0", "0", "auto"],
    ["/dev/mock_video0", "-2", "auto"],
    ["/dev/mock_video0", "3601", "auto"],
    ["/dev/mock_video0", "nan", "auto"],
    ["/dev/mock_video0", "inf", "auto"],
    ["/dev/mock_video0", "1", ""],
    ["/dev/mock_video0", "1", "0"],
    ["/dev/mock_video0", "1", "-5"],
    ["/dev/mock_video0", "1", "bogus"],
    ["/dev/mock_video0", "1", "2147483648"],
):
    p, _ = run_cap(d_cli, bad_args, {"V4L2_MOCK_STATE_OUT": state_cli})
    assert p.returncode == 2, (bad_args, p.returncode, p.stderr)
    assert not state_cli.exists(), f"device should not open for bad CLI {bad_args}"

# 2. UVC open failures (ENOENT / EBUSY) & format negotiation failure
for err_code in (errno.ENOENT, errno.EBUSY):
    d = work / f"open_err_{err_code}"
    d.mkdir()
    p, _ = run_cap(d, ["/dev/mock_video0", "0.05", "auto"], {"V4L2_MOCK_OPEN_ERRNO": err_code})
    assert p.returncode == 1 and "open UVC" in p.stderr, (err_code, p.returncode, p.stderr)
    assert not (d / "capture.csv").exists()

d_fmt = work / "bad_fmt"
d_fmt.mkdir()
p, _ = run_cap(d_fmt, ["/dev/mock_video0", "0.05", "auto"], {"V4L2_MOCK_FMT_W": 1280})
assert p.returncode == 3 and "1280x720" in p.stderr, (p.returncode, p.stderr)

# 3. Buffer pool boundaries: <2 rejected, >256 rejected, zero QUERYBUF length rejected, 12 buffers (>6) works, bad DQBUF index rejected
for bad_cnt in (1, 300):
    d = work / f"buf_cnt_{bad_cnt}"
    d.mkdir()
    p, _ = run_cap(d, ["/dev/mock_video0", "0.05", "auto"], {"V4L2_MOCK_REQBUFS_COUNT": bad_cnt})
    assert p.returncode == 4, (bad_cnt, p.returncode, p.stderr)

d_zlen = work / "buf_zlen"
d_zlen.mkdir()
p, _ = run_cap(d_zlen, ["/dev/mock_video0", "0.05", "auto"], {"V4L2_MOCK_BUF_SIZE": 0})
assert p.returncode == 4, (p.returncode, p.stderr)

d_12 = work / "buf_12_standalone"
d_12.mkdir()  # Notice: NO images/ dir created beforehand -> also verifies standalone images/ mkdir!
st_12 = d_12 / "state.json"
p, _ = run_cap(
    d_12,
    ["/dev/mock_video0", "0.06", "auto"],
    {
        "V4L2_MOCK_REQBUFS_COUNT": 12,
        "V4L2_MOCK_DELAY_US": 4000,
        "V4L2_MOCK_FRAMES": "ok:0:200:1000:1:0+",
        "V4L2_MOCK_STATE_OUT": st_12,
    },
)
assert p.returncode == 0, (p.returncode, p.stderr)
s12 = json.loads(st_12.read_text())
assert s12["reqbufs_count"] == 12 and s12["queued_at_end"] == 12 and s12["streamoff_calls"] == 1, s12
assert s12["dqbuf_total"] >= 13, s12  # Cycled past all 12 buffers
assert (d_12 / "images" / "00000001.jpg").is_file()

# Existing regular file named 'images' fails cleanly
d_img_file = work / "images_is_file"
d_img_file.mkdir()
(d_img_file / "images").write_text("not a directory")
p, _ = run_cap(d_img_file, ["/dev/mock_video0", "0.03", "auto"])
assert p.returncode == 1 and "mkdir images" in p.stderr, (p.returncode, p.stderr)

# Out-of-bounds DQBUF index
d_bidx = work / "bad_dqbuf_idx"
d_bidx.mkdir()
p, _ = run_cap(d_bidx, ["/dev/mock_video0", "0.05", "auto"], {"V4L2_MOCK_FRAMES": "bad_index:99"})
assert p.returncode == 6 and "out-of-range buffer index 99" in p.stderr, (p.returncode, p.stderr)

# 4. Manual exposure quantized readback succeeds & records actual value (both pre- and post-STREAMON)
d_man = work / "exp_manual_quant"
d_man.mkdir()
p, _ = run_cap(
    d_man,
    ["/dev/mock_video0", "0.02", "100"],
    {"V4L2_MOCK_QUANT_VALUE": 96, "V4L2_MOCK_FRAMES": "ok:5:300:2500:1:0+"},
)
assert p.returncode == 0, (p.returncode, p.stderr)
exp_man = json.loads((d_man / "exposure.json").read_text())
assert exp_man == {
    "mode": "manual",
    "requested": 100,
    "actual": 96,
    "auto_control": 1,
    "quantized": True,
}, exp_man
assert "CAMERA_EXPOSURE" in p.stderr and '"actual":96' in p.stderr, p.stderr

d_man_stream = work / "exp_manual_stream_clamp"
d_man_stream.mkdir()
p, _ = run_cap(
    d_man_stream,
    ["/dev/mock_video0", "0.02", "100"],
    {"V4L2_MOCK_QUANT_VALUE": 96, "V4L2_MOCK_STREAMON_ABS": 92, "V4L2_MOCK_FRAMES": "ok:0:300:2500:1:0+"},
)
assert p.returncode == 0, (p.returncode, p.stderr)
assert json.loads((d_man_stream / "exposure.json").read_text())["actual"] == 92

# Manual failure diagnostics (driver ignores MANUAL mode)
d_man_fail = work / "exp_manual_fail"
d_man_fail.mkdir()
p, _ = run_cap(
    d_man_fail,
    ["/dev/mock_video0", "0.02", "100"],
    {"V4L2_MOCK_INIT_AUTO": 3, "V4L2_MOCK_IGNORE_AUTO_SET": 1},
)
assert p.returncode == 1 and "expected MANUAL" in p.stderr and "Success" not in p.stderr, (p.returncode, p.stderr)

# 5. Explicit 'keep' retains driver state with zero VIDIOC_S_CTRL calls (and tolerates missing G_CTRL)
d_keep = work / "exp_keep"
d_keep.mkdir()
st_keep = d_keep / "state.json"
p, _ = run_cap(
    d_keep,
    ["/dev/mock_video0", "0.02", "keep"],
    {
        "V4L2_MOCK_INIT_AUTO": 1,
        "V4L2_MOCK_INIT_ABS": 77,
        "V4L2_MOCK_S_CTRL_ERRNO": errno.EACCES,
        "V4L2_MOCK_STATE_OUT": st_keep,
    },
)
assert p.returncode == 0, (p.returncode, p.stderr)
sk = json.loads(st_keep.read_text())
assert sk["s_ctrl_auto_calls"] == 0 and sk["s_ctrl_abs_calls"] == 0, sk
assert json.loads((d_keep / "exposure.json").read_text()) == {
    "mode": "keep",
    "requested": "keep",
    "actual": 77,
    "auto_control": 1,
    "quantized": False,
}

d_keep_noctrl = work / "exp_keep_noctrl"
d_keep_noctrl.mkdir()
p, _ = run_cap(
    d_keep_noctrl,
    ["/dev/mock_video0", "0.02", "keep"],
    {"V4L2_MOCK_S_CTRL_ERRNO": errno.ENOTTY, "V4L2_MOCK_G_CTRL_ERRNO": errno.ENOTTY},
)
assert p.returncode == 0, (p.returncode, p.stderr)
assert json.loads((d_keep_noctrl / "exposure.json").read_text()) == {
    "mode": "keep",
    "requested": "keep",
    "actual": None,
    "auto_control": None,
    "quantized": False,
}

# 6. Default 'auto' preserves intent & useful diagnostics
d_auto_fb = work / "exp_auto_mode0"
d_auto_fb.mkdir()
p, _ = run_cap(
    d_auto_fb,
    ["/dev/mock_video0", "0.02", "auto"],
    {"V4L2_MOCK_AUTO_MASK": (1 << 0) | (1 << 1), "V4L2_MOCK_G_ABS_ERRNO": errno.EACCES},
)
assert p.returncode == 0, (p.returncode, p.stderr)
assert json.loads((d_auto_fb / "exposure.json").read_text())["auto_control"] == 0

d_auto_stuck = work / "exp_auto_stuck_manual"
d_auto_stuck.mkdir()
p, _ = run_cap(
    d_auto_stuck,
    ["/dev/mock_video0", "0.02", "auto"],
    {"V4L2_MOCK_INIT_AUTO": 1, "V4L2_MOCK_IGNORE_AUTO_SET": 1},
)
assert p.returncode == 1 and "APERTURE_PRIORITY(3)" in p.stderr and "readback=1" in p.stderr and "keep" in p.stderr, p.stderr
assert "Success" not in p.stderr, p.stderr

d_auto_rev = work / "exp_auto_revert_streamon"
d_auto_rev.mkdir()
p, _ = run_cap(
    d_auto_rev,
    ["/dev/mock_video0", "0.02", "auto"],
    {"V4L2_MOCK_REVERT_ON_STREAMON": 1},
)
assert p.returncode == 1 and "reverted after STREAMON" in p.stderr, (p.returncode, p.stderr)

# 7. Bad frames requeued & never output; authentic timestamps & sequences preserved
d_bad_mix = work / "bad_frame_requeue"
d_bad_mix.mkdir()
st_mix = d_bad_mix / "state.json"
frames_spec = ";".join([
    "err_flag:0",
    "zero_bytes:1",
    "over_bytes:2",
    "trunc_jpeg:3",
    "wrong_dim:4",
    "trailing_garbage:5",
    "ok:6:12345:678901:1:0",
    "err_flag:7",
    "ok:8:12345:695568:1:2",  # 2-byte zero DMA padding after EOI
    "trunc_jpeg:9",
    "ok:10:12345:712235:1:0+",
])
p, _ = run_cap(
    d_bad_mix,
    ["/dev/mock_video0", "0.035", "auto"],
    {"V4L2_MOCK_REQBUFS_COUNT": 4, "V4L2_MOCK_DELAY_US": 3000, "V4L2_MOCK_FRAMES": frames_spec, "V4L2_MOCK_STATE_OUT": st_mix},
)
assert p.returncode == 0, (p.returncode, p.stderr)
smix = json.loads(st_mix.read_text())
assert smix["queued_at_end"] == 4, smix  # Zero buffer leaks across 8 bad frames on a 4-buffer pool!
rows = list(csv.DictReader((d_bad_mix / "capture.csv").open()))
assert len(rows) >= 3, rows
assert rows[0] == {
    "pair_id": "1",
    "sequence": "6",
    "timestamp_ns": "12345678901000",
    "time_source": "v4l2_monotonic",
    "file": "images/00000001.jpg",
}, rows[0]
assert rows[1] == {
    "pair_id": "2",
    "sequence": "8",
    "timestamp_ns": "12345695568000",
    "time_source": "v4l2_monotonic",
    "file": "images/00000002.jpg",
}, rows[1]
jpg_files = sorted(f.name for f in (d_bad_mix / "images").iterdir())
assert len(jpg_files) == len(rows) and jpg_files[0] == "00000001.jpg", jpg_files
# Copy one valid JPEG out so caller can verify OpenCV stereo() decode if desired
(work / "sample_captured.jpg").write_bytes((d_bad_mix / "images" / "00000002.jpg").read_bytes())

# Non-monotonic timestamp source label check
d_drv_ts = work / "driver_ts_source"
d_drv_ts.mkdir()
p, _ = run_cap(d_drv_ts, ["/dev/mock_video0", "0.015", "keep"], {"V4L2_MOCK_FRAMES": "ok:3:55:400:0:0+"})
assert p.returncode == 0, (p.returncode, p.stderr)
r_drv = next(csv.DictReader((d_drv_ts / "capture.csv").open()))
assert r_drv["time_source"] == "v4l2_driver_timestamp" and r_drv["timestamp_ns"] == "55000400000", r_drv

# 8. Bounded exit on continuous bad frames (startup n==0 AND mid-stream n>0) & poll errors
for name, spec in (
    ("cont_bad_startup", "err_flag:0+"),
    ("cont_trunc_startup", "trunc_jpeg:0+"),
    ("cont_bad_midstream", "ok:0:100:1000:1:0;ok:1:100:18000:1:0;trunc_jpeg:2+"),
):
    d = work / name
    d.mkdir()
    p, elapsed = run_cap(d, ["/dev/mock_video0", "10", "auto"], {"V4L2_MOCK_DELAY_US": 1000, "V4L2_MOCK_FRAMES": spec})
    assert p.returncode == 6 and "consecutive bad frames" in p.stderr, (name, p.returncode, p.stderr)
    assert elapsed < 3.0, f"{name} took too long: {elapsed}s"
    if "startup" in name:
        assert list((d / "images").iterdir()) == []

for name, spec in (("poll_hup", "poll_hup"), ("poll_timeout", "poll_timeout"), ("eagain_spin", "eagain+")):
    d = work / name
    d.mkdir()
    p, elapsed = run_cap(d, ["/dev/mock_video0", "10", "auto"], {"V4L2_MOCK_DELAY_US": 500, "V4L2_MOCK_FRAMES": spec})
    assert p.returncode == 5 and elapsed < 3.0, (name, p.returncode, elapsed, p.stderr)

# 9. Bounded exit on abnormal timestamps (never fabricated, never hanging)
for name, spec, expected_written in (
    ("ts_zero", "ok:0:0:0:1:0+", 0),
    ("ts_neg_sec", "ok:0:-1:500:1:0+", 0),
    ("ts_bad_usec", "ok:0:100:1000000:1:0+", 0),
    ("ts_overflow", "ok:0:9500000000:0:1:0+", 0),
    ("ts_duplicate", "ok:0:100:5000:1:0;ok:1:100:5000:1:0;ok:2:100:25000:1:0+", 1),
    ("ts_backward", "ok:0:100:5000:1:0;ok:1:100:4999:1:0;ok:2:100:25000:1:0+", 1),
    ("ts_clock_flip", "ok:0:100:5000:1:0;ok:1:100:25000:0:0+", 1),
    ("ts_giant_jump", "ok:0:100:5000:1:0;ok:1:500:5000:1:0+", 1),
):
    d = work / name
    d.mkdir()
    p, elapsed = run_cap(d, ["/dev/mock_video0", "10", "auto"], {"V4L2_MOCK_DELAY_US": 1000, "V4L2_MOCK_FRAMES": spec})
    assert p.returncode == 6 and elapsed < 2.0, (name, p.returncode, elapsed, p.stderr)
    written = sorted(f.name for f in (d / "images").iterdir())
    assert len(written) == expected_written, (name, written)

# 10. Real POSIX flock + libfpga_motion_host.so pre-capture lock order & busy/missing accuracy
# Import and exercise the REAL open_fpga() from v2/station.py against real C libfpga_motion_host.so!
import types
for _mod in ("numpy", "cv2"):
    try:
        __import__(_mod)
    except ImportError:
        sys.modules[_mod] = types.ModuleType(_mod)
sys.path.insert(0, str(repo_v2))
from station import open_fpga as station_open_fpga_equiv

fpga_dir = work / "fpga_mock"
fpga_dir.mkdir()
prefix = fpga_dir / "ANLOGIC-PCI0"
os.environ["FPGA_MOTION_LIB"] = str(fpga_so)
os.environ["FPGA_MOTION_DEV_PREFIX"] = str(prefix)

# 10a: Missing FPGA node -> FileNotFoundError before camera
try:
    station_open_fpga_equiv()
    raise AssertionError("expected FileNotFoundError")
except FileNotFoundError as exc:
    assert exc.errno == errno.ENOENT and f"{prefix}_user" in str(exc)

# Create mock BAR first without DMA FIFOs -> (-6) missing _h2c_0 FileNotFoundError before camera
bar = bytearray(4096)
struct.pack_into("<I", bar, 0x20, 0)
struct.pack_into("<I", bar, 0x30, 0x37504D41)
struct.pack_into("<I", bar, 0x34, 1)
Path(f"{prefix}_user").write_bytes(bar)
try:
    station_open_fpga_equiv()
    raise AssertionError("expected FileNotFoundError for missing _h2c_0")
except FileNotFoundError as exc:
    assert exc.errno == errno.ENOENT and f"{prefix}_h2c_0" in str(exc), exc

os.mkfifo(f"{prefix}_h2c_0")
os.mkfifo(f"{prefix}_c2h_0")

stop_evt = threading.Event()
def fifo_peer():
    while not stop_evt.is_set():
        try:
            rfd = os.open(f"{prefix}_h2c_0", os.O_RDONLY)
            wfd = os.open(f"{prefix}_c2h_0", os.O_WRONLY)
        except OSError:
            break
        try:
            while not stop_evt.is_set():
                data = os.read(rfd, 4096)
                if not data:
                    break
        finally:
            os.close(rfd)
            os.close(wfd)

peer = threading.Thread(target=fifo_peer, daemon=True)
peer.start()
try:
    # 10b: Occupied FPGA node (another fd holds LOCK_EX) -> BlockingIOError before camera
    holder_fd = os.open(f"{prefix}_user", os.O_RDWR | os.O_CLOEXEC)
    fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            station_open_fpga_equiv()
            raise AssertionError("expected BlockingIOError")
        except BlockingIOError as exc:
            assert exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK) and "busy/locked" in str(exc), exc
    finally:
        os.close(holder_fd)

    # 10c: Acquire FPGA lock FIRST, then run child capture_host, proving lock stays held across fork+exec!
    fpga = station_open_fpga_equiv()
    try:
        d_locked_cap = work / "locked_capture_run"
        d_locked_cap.mkdir()
        # Probe from a separate OS process while capture_host is running
        probe_code = (
            "import errno, fcntl, os, sys; "
            f"fd = os.open({str(prefix) + '_user'!r}, os.O_RDWR); "
            "rc = 0\n"
            "try:\n"
            "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "except BlockingIOError:\n"
            "    rc = 42\n"
            "finally:\n"
            "    os.close(fd)\n"
            "sys.exit(rc)"
        )
        env = os.environ.copy()
        env["LD_PRELOAD"] = str(mock_so)
        env["V4L2_MOCK_ASSERT_LOCKED_FILE"] = f"{prefix}_user"
        env["V4L2_MOCK_DELAY_US"] = "15000"
        env["V4L2_MOCK_FRAMES"] = "ok:0:400:1000:1:0+"
        cap_proc = subprocess.Popen(
            [str(capture_bin), "/dev/mock_video0", "0.08", "100"],
            cwd=str(d_locked_cap),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        probe_res = subprocess.run([sys.executable, "-c", probe_code], timeout=5)
        assert probe_res.returncode == 42, f"FPGA lock was NOT held during capture! rc={probe_res.returncode}"
        _, cap_err = cap_proc.communicate(timeout=10)
        assert cap_proc.returncode == 0, (cap_proc.returncode, cap_err)
    finally:
        fpga.close()

    # After fpga.close(), lock is released and re-acquirable
    probe_after = os.open(f"{prefix}_user", os.O_RDWR | os.O_CLOEXEC)
    try:
        fcntl.flock(probe_after, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(probe_after)
finally:
    stop_evt.set()
    try:
        os.close(os.open(f"{prefix}_h2c_0", os.O_WRONLY | os.O_NONBLOCK))
    except OSError:
        pass
    peer.join(timeout=2)

print("V4L2_AND_FPGA_LOCK_MOCK_ALL_PASSED")
"""


def _to_wsl_path(win_path: Path) -> str:
    resolved = win_path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    tail = resolved.as_posix().split(":/", 1)[1]
    return f"/mnt/{drive}/{tail}"


class PipelineTests(unittest.TestCase):
    def test_publication_never_replaces_existing_recording(self):
        from station import publish
        with TemporaryDirectory() as tmp:
            stage, dest = Path(tmp)/"stage", Path(tmp)/"saved"
            stage.mkdir()
            dest.mkdir()
            with self.assertRaises(OSError):
                publish(stage, dest)
            self.assertTrue(stage.exists())
            dest.rmdir()
            publish(stage, dest)
            self.assertTrue(dest.is_dir())

    def test_frozen_parameters_and_calibration(self):
        profile = json.loads((ROOT/"version.json").read_text())
        self.assertEqual(identity(ROOT/"calibration.json"), profile["calibration_sha256"])
        self.assertEqual(profile["detection"]["nms_iou"], .50)

    def test_stationary_detection_stays_out_of_measurement(self):
        gray = np.zeros((720,1280),np.uint8)
        mask = np.zeros((360,640),np.uint8)
        ball = dict(label="ball",confidence=.95,xyxy=[100,100,120,120])
        hand = dict(label="hand",confidence=.8,xyxy=[110,105,140,145])
        limits = json.loads((ROOT/"version.json").read_text())["ball_roi"]
        self.assertEqual(refine(gray,mask,[ball,hand],limits),[hand])
        mask[53:58,53:58] = 255
        candidate, _ = refine(gray,mask,[ball,hand],limits)
        self.assertEqual(candidate["source"],"motion_supported_yolo")

    def test_timestamp_and_source_identity(self):
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            ok, encoded = cv2.imencode(".jpg",np.zeros((720,2560),np.uint8))
            self.assertTrue(ok)
            raw = encoded.tobytes()
            (folder/"a.jpg").write_bytes(raw)
            row = dict(file="a.jpg", pair_id=78, timestamp_ns=8000, sha256=hashlib.sha256(raw).hexdigest())
            (folder/"manifest.json").write_text(json.dumps(dict(frames=[row])))
            self.assertEqual(next(recorded(folder)), (row,raw))
            self.assertEqual(stereo(raw,[1280,720])[1].shape,(720,1280))
            from station import run
            frames = [row, dict(row, pair_id=79, timestamp_ns=16000)]
            (folder/"manifest.json").write_text(json.dumps(dict(frames=frames)))
            output = folder/"回放 结果"/"第一组"
            with patch("station.Detector") as detector:
                detector.return_value.profile = json.loads((ROOT/"version.json").read_text())
                detector.return_value.model_hash = "unit-test"
                detector.return_value.return_value = []
                run(SimpleNamespace(command="analyze", backend="onnx", input=folder,
                                    output=output, model=None))
            case = json.loads((output/"case.json").read_text("utf-8"))
            for mask in case["pairs"][1]["motion"].values():
                self.assertEqual(identity(output/mask["file"]), mask["sha256"])
            (folder/"a.jpg").write_bytes(raw+b"x")
            with self.assertRaisesRegex(ValueError,"hash mismatch"):
                list(recorded(folder))
            row["file"]="../a.jpg"
            (folder/"manifest.json").write_text(json.dumps(dict(frames=[row])))
            with self.assertRaisesRegex(ValueError,"outside"):
                list(recorded(folder))

    def test_cpu_pipeline_keeps_order_and_rejects_invalid_input(self):
        from concurrent.futures import Future
        from station import run

        with TemporaryDirectory() as folder:
            root = Path(folder)
            ok, image = cv2.imencode(".jpg", np.zeros((720, 2560), np.uint8))
            self.assertTrue(ok)
            source = root / "input.jpg"
            source.write_bytes(image.tobytes())
            manifest = root / "manifest.json"
            frames = [dict(file=source.name, pair_id=i, timestamp_ns=i * 17_000_000,
                           sha256=identity(source)) for i in (1, 4, 7)]
            manifest.write_text(json.dumps(dict(frames=frames)), encoding="utf-8")
            args = dict(command="analyze", backend="rknn", mask_backend="cpu",
                        stereo_mode="dual-core", input=manifest, model=None)
            with patch("station.DualCoreDetector") as detector:
                engine = detector.return_value
                engine.profile = json.loads((ROOT / "version.json").read_text())
                engine.model_hash = "unit-test"
                engine.pair.return_value = ([], [])

                def submit(eyes, planes):
                    self.assertEqual([p.shape for p in planes], [(360, 640)] * 2)
                    futures = [Future() for _ in eyes]
                    for future in reversed(futures):
                        future.set_result(([], 0, 1))
                    return futures

                engine.submit_pair.side_effect = submit
                for pipeline in (False, True):
                    run(SimpleNamespace(**args, pipeline=pipeline, no_pixel_release=True, output=root / str(pipeline)))
                case = (root / "True" / "case.json").read_bytes()
                self.assertEqual(case, (root / "False" / "case.json").read_bytes())
                self.assertEqual([row["reference_id"] for row in json.loads(case)["pairs"]], [None, 1, 4])
                frames[-1]["pair_id"] = 2
                manifest.write_text(json.dumps(dict(frames=frames)), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Out-of-order pair"):
                    run(SimpleNamespace(**args, pipeline=True, output=root / "invalid"))
                self.assertFalse((root / "invalid").exists())
                self.assertEqual(engine.close.call_count, 3)

                def record(_cmd, cwd, **_kwargs):
                    stage = Path(cwd)
                    (stage / "images/one.jpg").write_bytes(source.read_bytes())
                    (stage / "capture.csv").write_text(
                        "pair_id,sequence,timestamp_ns,time_source,file\n"
                        "1,5,17000000,v4l2_monotonic,images/one.jpg\n", encoding="utf-8",
                    )

                dest = root / "captured"
                with patch("station.open_fpga") as fpga, patch("station.subprocess.run", side_effect=record):
                    run(SimpleNamespace(command="capture", output=dest, model=None, device="/dev/video73",
                                        seconds=1, exposure="keep", stereo_mode="dual-core",
                                        mask_backend="cpu", pipeline=True))
                fpga.assert_not_called()
                capture = json.loads((dest / "case.json").read_bytes())
                self.assertEqual(capture["motion_backend"], "cpu_reference")
                self.assertEqual(capture["release_evidence_version"], "mask_gray_distance_changepoint_v1")
                self.assertEqual(capture["pairs"][0]["camera_frame_id"], [5, 5])

                frames[-1]["pair_id"] = 7
                manifest.write_text(json.dumps(dict(frames=frames)), encoding="utf-8")
                with patch("station.open_fpga") as hardware:
                    fpga = hardware.return_value
                    fpga.step.side_effect = lambda gray, *_: np.zeros_like(gray)
                    dest = root / "fpga"
                    run(SimpleNamespace(**dict(args, mask_backend="fpga"), output=dest, pipeline=True))
                expected = [(eye, pid, pid * 17_000_000, ref)
                            for pid, ref in ((1, None), (4, 1), (7, 4)) for eye in (0, 1)]
                self.assertEqual([item.args[1:5] for item in fpga.step.call_args_list], expected)
                fpga.close.assert_called_once()
                case = json.loads((dest / "case.json").read_text("utf-8"))
                self.assertEqual(case["motion_backend"], "fpga")
                self.assertEqual([row["reference_id"] for row in case["pairs"]], [None, 1, 4])

    def test_mask_threshold_and_boundary(self):
        gray = np.zeros((360,640),np.uint8)
        self.assertFalse(cpu_mask(gray, gray+12, 12).any())
        self.assertTrue((cpu_mask(gray, gray+13, 12)==255).all())
        changed = gray.copy()
        changed[:60,:60] = 255
        self.assertEqual(cpu_mask(gray,changed,12)[0,0],255)

    def test_model_identity_gate(self):
        with TemporaryDirectory() as tmp:
            f=Path(tmp)/"other.rknn"
            f.write_bytes(b"other model")
            with self.assertRaisesRegex(ValueError,"Model hash"):
                Detector("rknn",f)

    def test_shared_search_plane_matches_letterbox_and_owns_output(self):
        engine = Detector.__new__(Detector)
        engine.labels = ("ball", "hand")
        engine.ctx = None
        engine.dtype = np.int8
        engine.canvas = np.full((640,640,3), 114, np.uint8)
        rng = np.random.default_rng(11)
        outputs = []
        for index in (1, 2):
            eye = rng.integers(0, 256, (720,1280), dtype=np.uint8)
            plane = reduced(eye)
            plane.setflags(write=False)

            engine.run_heads = lambda ctx, canvas, target: 0
            _, output, shape, affine = engine._infer(eye, plane)
            output.fill(index)
            expected, transform = letterbox(eye)
            np.testing.assert_array_equal(engine.canvas, expected)
            self.assertEqual((shape, affine), (eye.shape, transform))
            outputs.append(output)
        self.assertTrue(np.all(outputs[0] == 1))
        self.assertTrue(np.all(outputs[1] == 2))

    def test_signed_int8_candidates_match_float_decode(self):
        from detection import _quant_tables
        labels = ("ball", "hand")
        config = dict(ball=.1, hand=.25, max_det=100, nms_iou=.5)
        scales = np.array([.125, .0625] * 3, np.float32)
        zeros = np.array([-3, 20] * 3, np.int32)
        tables = _quant_tables(scales, zeros, config, labels)
        rng = np.random.default_rng(4)
        heads = []
        for side in (80, 40, 20):
            reg = rng.integers(-128, 128, (1,64,side,side), dtype=np.int8)
            cls = np.full((1,2,side,side), -128, np.int8)
            # Negative indices, a class tie and both sides of each cutoff.
            cls[0,0,5,0:4] = [-16, -15, 20, 127]
            cls[0,1,5,2:6] = [20, 126, 2, 3]
            heads.extend([reg, cls])
        floats = [(h.astype(np.float32) - float(z)) * s for h,z,s in zip(heads,zeros,scales)]
        args = ((720,1280), (.5,.5,0,140), config, labels)
        expected = decode(floats, *args)
        self.assertTrue(expected)
        self.assertEqual(decode(heads, *args, tables=tables), expected)

    def test_raw_heads_and_letterbox(self):
        frame = np.zeros((720,1280),np.uint8)
        _, affine = letterbox(frame)
        heads=[]
        for s in (80,40,20):
            reg=np.full((1,64,s,s),-80.,np.float32)
            reg[:,1::16]=80
            cls=np.full((1,2,s,s),-80.,np.float32)
            heads.extend((reg,cls))
        heads[1][0,0,32,32]=20
        config = json.loads((ROOT/"version.json").read_text())["detection"]
        result = decode(heads,frame.shape,affine,config,("ball", "hand"))
        self.assertEqual([r["label"] for r in result],["ball"])
        np.testing.assert_allclose(result[0]["xyxy"],[504,224,536,256])

    def test_capture_opens_fpga_before_camera_and_preserves_errors(self):
        from station import normalize_exposure, run

        self.assertEqual(normalize_exposure("auto"), "auto")
        self.assertEqual(normalize_exposure(" KEEP "), "keep")
        self.assertEqual(normalize_exposure("120"), "120")
        for invalid in ("", "0", "-3", "abc", True, "2147483648"):
            with self.assertRaises(ValueError):
                normalize_exposure(invalid)

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            ok, encoded = cv2.imencode(".jpg", np.zeros((720, 2560), np.uint8))
            self.assertTrue(ok)
            raw_jpg = encoded.tobytes()

            # 1) Invalid exposure or duration fails before opening FPGA or camera
            with patch("station.open_fpga") as mock_fpga, patch("station.subprocess.run") as mock_sub:
                for bad_ns in (
                    SimpleNamespace(command="capture", device="/dev/video73", seconds=0, exposure="auto",
                                    output=base / "bad1", model=None),
                    SimpleNamespace(command="capture", device="/dev/video73", seconds=math.nan, exposure="auto",
                                    output=base / "bad2", model=None),
                    SimpleNamespace(command="capture", device="/dev/video73", seconds=1.0, exposure="invalid",
                                    output=base / "bad3", model=None),
                ):
                    with self.assertRaises(ValueError):
                        run(bad_ns)
                mock_fpga.assert_not_called()
                mock_sub.assert_not_called()

            # 2) Missing FPGA device node (-3) -> FileNotFoundError before camera starts
            missing_prefix = str(base / "nonexistent_fpga")
            with patch.dict(os.environ, {"FPGA_MOTION_DEV_PREFIX": missing_prefix}), \
                    patch("fpga.motion.FpgaMotion", side_effect=RuntimeError(
                        "FPGA SGDMA open failed (-3): failed to open PCIe SGDMA BAR user device"
                    )), \
                    patch("station.Detector") as mock_det, \
                    patch("station.subprocess.run") as mock_sub:
                with self.assertRaises(FileNotFoundError) as ctx:
                    run(SimpleNamespace(command="capture", device="/dev/video73", seconds=2.0,
                                        exposure="auto", output=base / "out_missing", model=None))
                self.assertIn("does not exist", str(ctx.exception))
                self.assertIn(f"{missing_prefix}_user", str(ctx.exception))
                mock_det.assert_not_called()
                mock_sub.assert_not_called()
                self.assertEqual(list(base.glob("out_missing-capture-*")), [])

            # 3) Busy/occupied FPGA -> BlockingIOError before camera starts
            with patch("fpga.motion.FpgaMotion", side_effect=BlockingIOError(errno.EAGAIN, "FPGA busy")), \
                    patch("station.Detector") as mock_det, \
                    patch("station.subprocess.run") as mock_sub:
                with self.assertRaises(BlockingIOError) as ctx:
                    run(SimpleNamespace(command="capture", device="/dev/video73", seconds=2.0,
                                        exposure="keep", output=base / "out_busy", model=None))
                self.assertIn("FPGA busy", str(ctx.exception))
                mock_det.assert_not_called()
                mock_sub.assert_not_called()
                self.assertEqual(list(base.glob("out_busy-capture-*")), [])

            # 4) Exact pre-lock sequence: open_fpga -> Detector -> capture subprocess -> fpga.step -> fpga.close
            events = []
            profile = json.loads((ROOT / "version.json").read_text("utf-8"))

            class FakeFpga:
                def __init__(self):
                    events.append("fpga_open")

                def step(self, current, eye, pair_id, timestamp_ns, previous_id, threshold):
                    events.append(f"fpga_step_{pair_id}_{eye}")
                    return np.zeros((360, 640), np.uint8)

                def close(self):
                    events.append("fpga_close")

            class FakeDetector:
                def __init__(self, backend, model):
                    self.backend = backend
                    self.profile = profile
                    self.model_hash = "unit-test-rknn"
                    events.append(f"detector_open_{backend}")

                def __call__(self, gray):
                    return []

                def close(self):
                    events.append("detector_close")

            def fake_capture_run(cmd, cwd, check, timeout):
                self.assertIn("fpga_open", events)
                self.assertNotIn("fpga_close", events)
                self.assertEqual(cmd[-1], "100")
                events.append("capture_subprocess")
                stage_dir = Path(cwd)
                (stage_dir / "images" / "00000001.jpg").write_bytes(raw_jpg)
                (stage_dir / "images" / "00000002.jpg").write_bytes(raw_jpg)
                (stage_dir / "capture.csv").write_text(
                    "pair_id,sequence,timestamp_ns,time_source,file\n"
                    "1,10,1000000000,v4l2_monotonic,images/00000001.jpg\n"
                    "2,12,1033333000,v4l2_monotonic,images/00000002.jpg\n",
                    encoding="utf-8",
                )
                (stage_dir / "exposure.json").write_text(
                    json.dumps({
                        "mode": "manual",
                        "requested": 100,
                        "actual": 96,
                        "auto_control": 1,
                        "quantized": True,
                    }),
                    encoding="utf-8",
                )

            dest = base / "saved_capture"
            with patch("fpga.motion.FpgaMotion", side_effect=FakeFpga), \
                    patch("station.Detector", side_effect=FakeDetector), \
                    patch("station.subprocess.run", side_effect=fake_capture_run):
                run(SimpleNamespace(command="capture", device="/dev/video73", seconds=0.5,
                                    exposure=" 100 ", output=dest, model=None))

            self.assertEqual(events[:3], ["fpga_open", "detector_open_rknn", "capture_subprocess"])
            self.assertEqual(events[-2:], ["fpga_close", "detector_close"])
            case = json.loads((dest / "case.json").read_text("utf-8"))
            self.assertEqual(case["motion_backend"], "fpga")
            self.assertEqual(case["exposure"], {
                "mode": "manual",
                "requested": 100,
                "actual": 96,
                "auto_control": 1,
                "quantized": True,
            })
            self.assertEqual([p["pair_id"] for p in case["pairs"]], [1, 2])
            self.assertEqual([p["timestamp_ns"] for p in case["pairs"]], [1000000000, 1033333000])
            self.assertEqual([p["camera_frame_id"] for p in case["pairs"]], [[10, 10], [12, 12]])
            self.assertEqual(case["pairs"][1]["reference_id"], 1)

    def test_v4l2_capture_mock_and_posix_fpga_lock_order(self):
        capture_c = ROOT / "native" / "capture.c"
        fpga_c = ROOT / "fpga" / "native" / "fpga_motion.c"
        fpga_inc = ROOT / "fpga" / "native"

        if os.name == "posix":
            if not shutil.which("gcc"):
                self.skipTest("gcc unavailable on POSIX host")
            with TemporaryDirectory(prefix="v2-v4l2-mock-") as tmp:
                tdir = Path(tmp)
                (tdir / "v4l2_mock.c").write_text(textwrap.dedent(_V4L2_MOCK_C), encoding="utf-8")
                (tdir / "verify_mock.py").write_text(textwrap.dedent(_POSIX_VERIFY_PY), encoding="utf-8")
                subprocess.run(
                    ["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                     str(capture_c), "-o", str(tdir / "capture_host")],
                    check=True,
                )
                subprocess.run(
                    ["gcc", "-std=c11", "-O2", "-U_FORTIFY_SOURCE", "-D_FORTIFY_SOURCE=0",
                     "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC",
                     str(tdir / "v4l2_mock.c"), "-o", str(tdir / "libv4l2_mock.so"), "-ldl"],
                    check=True,
                )
                subprocess.run(
                    ["gcc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC",
                     "-pthread", f"-I{fpga_inc}", str(fpga_c), "-o", str(tdir / "libfpga_motion_host.so")],
                    check=True,
                )
                res = subprocess.run(
                    [sys.executable, str(tdir / "verify_mock.py"), str(tdir), str(ROOT)],
                    capture_output=True, text=True, check=True, timeout=60,
                )
                self.assertIn("V4L2_AND_FPGA_LOCK_MOCK_ALL_PASSED", res.stdout)
                sample = (tdir / "sample_captured.jpg").read_bytes()
                left, right = stereo(sample, [1280, 720])
                self.assertEqual((left.shape, right.shape), ((720, 1280), (720, 1280)))
            return

        if not shutil.which("wsl"):
            self.skipTest("WSL unavailable on Windows host")
        probe = subprocess.run(["wsl", "-e", "sh", "-c", "command -v gcc && command -v python3"],
                               capture_output=True, text=True, timeout=15)
        if probe.returncode != 0:
            self.skipTest("WSL gcc/python3 unavailable")

        with TemporaryDirectory(prefix="v2-wsl-stage-") as win_tmp:
            stage = Path(win_tmp)
            (stage / "v4l2_mock.c").write_text(textwrap.dedent(_V4L2_MOCK_C), encoding="utf-8")
            (stage / "verify_mock.py").write_text(textwrap.dedent(_POSIX_VERIFY_PY), encoding="utf-8")
            wsl_stage = _to_wsl_path(stage)
            wsl_root = _to_wsl_path(ROOT)
            wsl_cap_c = _to_wsl_path(capture_c)
            wsl_fpga_c = _to_wsl_path(fpga_c)
            wsl_fpga_inc = _to_wsl_path(fpga_inc)
            script = (
                "set -eu; "
                "work=$(mktemp -d /tmp/v2-v4l2-mock.XXXXXX); "
                "trap 'rm -rf \"$work\"' EXIT; "
                f"gcc -std=c11 -O2 -Wall -Wextra -Werror '{wsl_cap_c}' -o \"$work/capture_host\"; "
                f"gcc -std=c11 -O2 -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=0 -Wall -Wextra -Werror -shared -fPIC '{wsl_stage}/v4l2_mock.c' -o \"$work/libv4l2_mock.so\" -ldl; "
                f"gcc -std=c11 -O2 -Wall -Wextra -Werror -shared -fPIC -pthread -I'{wsl_fpga_inc}' '{wsl_fpga_c}' -o \"$work/libfpga_motion_host.so\"; "
                f"python3 '{wsl_stage}/verify_mock.py' \"$work\" '{wsl_root}'; "
                f"cp \"$work/sample_captured.jpg\" '{wsl_stage}/sample_captured.jpg'"
            )
            res = subprocess.run(["wsl", "-e", "sh", "-c", script],
                                 capture_output=True, text=True, timeout=90)
            if res.returncode != 0:
                self.fail(f"WSL V4L2/FPGA mock verification failed ({res.returncode}):\n{res.stdout}\n{res.stderr}")
            self.assertIn("V4L2_AND_FPGA_LOCK_MOCK_ALL_PASSED", res.stdout)
            sample = (stage / "sample_captured.jpg").read_bytes()
            left, right = stereo(sample, [1280, 720])
            self.assertEqual((left.shape, right.shape), ((720, 1280), (720, 1280)))

    @unittest.skipUnless(os.getenv("V2_GOLDEN_CASE"),"local board recording not supplied")
    def test_archived_fpga_masks(self):
        case = Path(os.environ["V2_GOLDEN_CASE"])
        previous = None
        with (case/"fpga-mask-sequence-lsb.bin").open("rb") as archive:
            for _, raw in recorded(case):
                small = [reduced(eye) for eye in stereo(raw,[1280,720])]
                for eye in range(2):
                    expected = archive.read(28800)
                    current = np.zeros_like(small[eye]) if previous is None else cpu_mask(previous[eye],small[eye],12)
                    packed = np.packbits(current!=0,bitorder="little").tobytes()
                    self.assertEqual(hashlib.sha256(expected).digest(), hashlib.sha256(packed).digest())
                previous = small
            self.assertFalse(archive.read(1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
