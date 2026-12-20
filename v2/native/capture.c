#define _GNU_SOURCE
#include <linux/videodev2.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum exposure_mode {
    EXP_AUTO = 0,
    EXP_KEEP = 1,
    EXP_MANUAL = 2,
};

enum {
    REQUESTED_BUFFERS = 6,
    MIN_BUFFERS = 2,
    MAX_BUFFERS = 256,
    MAX_CONSECUTIVE_BAD = 32,
    POLL_TIMEOUT_MS = 2500,
    MAX_EAGAIN_SPIN = 64,
};

static const double STARTUP_TIMEOUT_S = 5.0;

static int xio(int fd, unsigned long op, void *arg) {
    int ret;
    do {
        ret = ioctl(fd, op, arg);
    } while (ret < 0 && errno == EINTR);
    return ret;
}

static int now_sec(double *out) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t) < 0) {
        perror("clock_gettime");
        return -1;
    }
    *out = (double)t.tv_sec + 1e-9 * (double)t.tv_nsec;
    return 0;
}

static int parse_exposure_arg(const char *arg, enum exposure_mode *mode, int *manual_value) {
    if (!arg || !arg[0]) return -1;
    if (!strcmp(arg, "auto")) {
        *mode = EXP_AUTO;
        *manual_value = 0;
        return 0;
    }
    if (!strcmp(arg, "keep")) {
        *mode = EXP_KEEP;
        *manual_value = 0;
        return 0;
    }
    for (const unsigned char *p = (const unsigned char *)arg; *p; ++p) {
        if (*p < '0' || *p > '9') return -1;
    }
    errno = 0;
    char *end = NULL;
    long v = strtol(arg, &end, 10);
    if (errno != 0 || !end || *end != '\0' || v < 1 || v > INT32_MAX) return -1;
    *mode = EXP_MANUAL;
    *manual_value = (int)v;
    return 0;
}

static int ensure_images_dir(void) {
    if (mkdir("images", 0777) == 0) return 0;
    struct stat st;
    if (errno == EEXIST && stat("images", &st) == 0 && S_ISDIR(st.st_mode)) return 0;
    if (errno == EEXIST) errno = ENOTDIR;
    perror("mkdir images");
    return -1;
}

static int valid_mjpeg_frame(const uint8_t *buf, size_t len, unsigned expected_w, unsigned expected_h) {
    if (!buf || len < 4 || len > 32u * 1024u * 1024u) return 0;
    if (buf[0] != 0xFFu || buf[1] != 0xD8u) return 0;

    size_t pos = 2;
    int have_sof = 0;
    int have_sos = 0;
    while (pos + 1 < len) {
        if (buf[pos++] != 0xFFu) return 0;
        while (pos < len && buf[pos] == 0xFFu) ++pos;
        if (pos >= len) return 0;
        uint8_t marker = buf[pos++];
        if (marker == 0x00u || marker == 0xD8u || marker == 0xD9u ||
            marker == 0x01u || (marker >= 0xD0u && marker <= 0xD7u)) {
            return 0;
        }
        if (pos + 2 > len) return 0;
        size_t seg_len = ((size_t)buf[pos] << 8) | (size_t)buf[pos + 1];
        if (seg_len < 2 || seg_len > len - pos) return 0;
        if (marker == 0xC0u || marker == 0xC1u || marker == 0xC2u) {
            if (have_sof || seg_len < 8) return 0;
            uint8_t precision = buf[pos + 2];
            unsigned h = ((unsigned)buf[pos + 3] << 8) | (unsigned)buf[pos + 4];
            unsigned w = ((unsigned)buf[pos + 5] << 8) | (unsigned)buf[pos + 6];
            uint8_t comps = buf[pos + 7];
            if (precision != 8u || w != expected_w || h != expected_h) return 0;
            if ((comps != 1u && comps != 3u) || seg_len != (size_t)(8u + (unsigned)comps * 3u)) return 0;
            have_sof = 1;
        } else if (marker == 0xDAu) {
            if (!have_sof) return 0;
            have_sos = 1;
            pos += seg_len;
            break;
        }
        pos += seg_len;
    }
    if (!have_sof || !have_sos) return 0;

    int have_eoi = 0;
    while (pos < len) {
        if (buf[pos++] != 0xFFu) continue;
        while (pos < len && buf[pos] == 0xFFu) ++pos;
        if (pos >= len) return 0;
        uint8_t marker = buf[pos++];
        if (marker == 0x00u || (marker >= 0xD0u && marker <= 0xD7u)) continue;
        if (marker == 0xD9u) {
            if (len - pos <= 64u) {
                while (pos < len && buf[pos] == 0x00u) ++pos;
                have_eoi = (pos == len);
            }
            break;
        }
        if (marker == 0xD8u || pos + 2 > len) return 0;
        size_t seg_len = ((size_t)buf[pos] << 8) | (size_t)buf[pos + 1];
        if (seg_len < 2 || seg_len > len - pos) return 0;
        pos += seg_len;
    }
    return have_eoi;
}

static int configure_exposure(
    int fd,
    const char *dev_name,
    enum exposure_mode mode,
    int requested_manual,
    int *has_auto_ctrl,
    int *actual_auto_ctrl,
    int *has_abs_ctrl,
    int *actual_abs_ctrl
) {
    *has_auto_ctrl = 0;
    *actual_auto_ctrl = 0;
    *has_abs_ctrl = 0;
    *actual_abs_ctrl = 0;

    if (mode == EXP_KEEP) {
        struct v4l2_control ga = {.id = V4L2_CID_EXPOSURE_AUTO};
        if (xio(fd, VIDIOC_G_CTRL, &ga) == 0) {
            *has_auto_ctrl = 1;
            *actual_auto_ctrl = ga.value;
        }
        struct v4l2_control ge = {.id = V4L2_CID_EXPOSURE_ABSOLUTE};
        if (xio(fd, VIDIOC_G_CTRL, &ge) == 0) {
            *has_abs_ctrl = 1;
            *actual_abs_ctrl = ge.value;
        }
        return 0;
    }

    if (mode == EXP_AUTO) {
        const int candidates[2] = {V4L2_EXPOSURE_APERTURE_PRIORITY, V4L2_EXPOSURE_AUTO};
        const char *names[2] = {"APERTURE_PRIORITY(3)", "AUTO(0)"};
        int set_err[2] = {0, 0};
        int get_err[2] = {0, 0};
        int readback[2] = {-1, -1};
        int ok = 0;
        for (int i = 0; i < 2; ++i) {
            struct v4l2_control c = {.id = V4L2_CID_EXPOSURE_AUTO, .value = candidates[i]};
            if (xio(fd, VIDIOC_S_CTRL, &c) < 0) {
                set_err[i] = errno;
                continue;
            }
            struct v4l2_control g = {.id = V4L2_CID_EXPOSURE_AUTO};
            if (xio(fd, VIDIOC_G_CTRL, &g) < 0) {
                get_err[i] = errno;
                continue;
            }
            readback[i] = g.value;
            if (g.value == V4L2_EXPOSURE_APERTURE_PRIORITY || g.value == V4L2_EXPOSURE_AUTO) {
                *has_auto_ctrl = 1;
                *actual_auto_ctrl = g.value;
                ok = 1;
                break;
            }
        }
        if (!ok) {
            fprintf(
                stderr,
                "auto exposure failed on %s: %s S_CTRL=%s G_CTRL=%s readback=%d; "
                "%s S_CTRL=%s G_CTRL=%s readback=%d "
                "(use 'keep' to retain current driver state or a positive integer for manual exposure)\n",
                dev_name,
                names[0], set_err[0] ? strerror(set_err[0]) : "ok", get_err[0] ? strerror(get_err[0]) : "ok", readback[0],
                names[1], set_err[1] ? strerror(set_err[1]) : "ok", get_err[1] ? strerror(get_err[1]) : "ok", readback[1]
            );
            return -1;
        }
        struct v4l2_control ge = {.id = V4L2_CID_EXPOSURE_ABSOLUTE};
        if (xio(fd, VIDIOC_G_CTRL, &ge) == 0) {
            *has_abs_ctrl = 1;
            *actual_abs_ctrl = ge.value;
        }
        return 0;
    }

    struct v4l2_control cm = {.id = V4L2_CID_EXPOSURE_AUTO, .value = V4L2_EXPOSURE_MANUAL};
    if (xio(fd, VIDIOC_S_CTRL, &cm) < 0) {
        fprintf(
            stderr,
            "manual exposure failed on %s: VIDIOC_S_CTRL(V4L2_CID_EXPOSURE_AUTO=MANUAL) failed: %s\n",
            dev_name, strerror(errno)
        );
        return -1;
    }
    struct v4l2_control gm = {.id = V4L2_CID_EXPOSURE_AUTO};
    if (xio(fd, VIDIOC_G_CTRL, &gm) < 0) {
        fprintf(
            stderr,
            "manual exposure failed on %s: VIDIOC_G_CTRL(V4L2_CID_EXPOSURE_AUTO) failed: %s\n",
            dev_name, strerror(errno)
        );
        return -1;
    }
    if (gm.value != V4L2_EXPOSURE_MANUAL) {
        fprintf(
            stderr,
            "manual exposure failed on %s: V4L2_CID_EXPOSURE_AUTO readback=%d (expected MANUAL=%d)\n",
            dev_name, gm.value, V4L2_EXPOSURE_MANUAL
        );
        return -1;
    }
    *has_auto_ctrl = 1;
    *actual_auto_ctrl = gm.value;

    struct v4l2_control ce = {.id = V4L2_CID_EXPOSURE_ABSOLUTE, .value = requested_manual};
    if (xio(fd, VIDIOC_S_CTRL, &ce) < 0) {
        fprintf(
            stderr,
            "manual exposure failed on %s: VIDIOC_S_CTRL(V4L2_CID_EXPOSURE_ABSOLUTE=%d) failed: %s\n",
            dev_name, requested_manual, strerror(errno)
        );
        return -1;
    }
    struct v4l2_control ge = {.id = V4L2_CID_EXPOSURE_ABSOLUTE};
    if (xio(fd, VIDIOC_G_CTRL, &ge) < 0) {
        fprintf(
            stderr,
            "manual exposure failed on %s: VIDIOC_G_CTRL(V4L2_CID_EXPOSURE_ABSOLUTE) failed: %s\n",
            dev_name, strerror(errno)
        );
        return -1;
    }
    if (ge.value < 1) {
        fprintf(
            stderr,
            "manual exposure failed on %s: invalid V4L2_CID_EXPOSURE_ABSOLUTE readback=%d for requested=%d\n",
            dev_name, ge.value, requested_manual
        );
        return -1;
    }
    *has_abs_ctrl = 1;
    *actual_abs_ctrl = ge.value;
    return 0;
}

static int verify_streaming_exposure(
    int fd,
    const char *dev_name,
    enum exposure_mode mode,
    int requested_manual,
    int *has_auto_ctrl,
    int *actual_auto_ctrl,
    int *has_abs_ctrl,
    int *actual_abs_ctrl
) {
    if (mode == EXP_KEEP) {
        struct v4l2_control ga = {.id = V4L2_CID_EXPOSURE_AUTO};
        if (xio(fd, VIDIOC_G_CTRL, &ga) == 0) {
            *has_auto_ctrl = 1;
            *actual_auto_ctrl = ga.value;
        }
        struct v4l2_control ge = {.id = V4L2_CID_EXPOSURE_ABSOLUTE};
        if (xio(fd, VIDIOC_G_CTRL, &ge) == 0) {
            *has_abs_ctrl = 1;
            *actual_abs_ctrl = ge.value;
        }
        return 0;
    }
    if (mode == EXP_AUTO) {
        struct v4l2_control ga = {.id = V4L2_CID_EXPOSURE_AUTO};
        if (xio(fd, VIDIOC_G_CTRL, &ga) < 0) {
            fprintf(
                stderr,
                "auto exposure verification after STREAMON failed on %s: %s\n",
                dev_name, strerror(errno)
            );
            return -1;
        }
        if (ga.value != V4L2_EXPOSURE_APERTURE_PRIORITY && ga.value != V4L2_EXPOSURE_AUTO) {
            fprintf(
                stderr,
                "auto exposure reverted after STREAMON on %s: V4L2_CID_EXPOSURE_AUTO readback=%d\n",
                dev_name, ga.value
            );
            return -1;
        }
        *has_auto_ctrl = 1;
        *actual_auto_ctrl = ga.value;
        struct v4l2_control ge = {.id = V4L2_CID_EXPOSURE_ABSOLUTE};
        if (xio(fd, VIDIOC_G_CTRL, &ge) == 0) {
            *has_abs_ctrl = 1;
            *actual_abs_ctrl = ge.value;
        }
        return 0;
    }

    struct v4l2_control gm = {.id = V4L2_CID_EXPOSURE_AUTO};
    if (xio(fd, VIDIOC_G_CTRL, &gm) < 0) {
        fprintf(
            stderr,
            "manual exposure verification after STREAMON failed on %s: %s\n",
            dev_name, strerror(errno)
        );
        return -1;
    }
    if (gm.value != V4L2_EXPOSURE_MANUAL) {
        fprintf(
            stderr,
            "manual exposure reverted after STREAMON on %s: V4L2_CID_EXPOSURE_AUTO readback=%d\n",
            dev_name, gm.value
        );
        return -1;
    }
    *has_auto_ctrl = 1;
    *actual_auto_ctrl = gm.value;

    struct v4l2_control ge = {.id = V4L2_CID_EXPOSURE_ABSOLUTE};
    if (xio(fd, VIDIOC_G_CTRL, &ge) < 0) {
        fprintf(
            stderr,
            "manual exposure readback after STREAMON failed on %s: %s\n",
            dev_name, strerror(errno)
        );
        return -1;
    }
    if (ge.value < 1) {
        fprintf(
            stderr,
            "manual exposure invalid readback=%d after STREAMON on %s (requested=%d)\n",
            ge.value, dev_name, requested_manual
        );
        return -1;
    }
    *has_abs_ctrl = 1;
    *actual_abs_ctrl = ge.value;
    return 0;
}

static int write_exposure_record(
    enum exposure_mode mode,
    int requested_manual,
    int has_auto_ctrl,
    int actual_auto_ctrl,
    int has_abs_ctrl,
    int actual_abs_ctrl
) {
    const char *mode_str = (mode == EXP_AUTO) ? "auto" : (mode == EXP_KEEP ? "keep" : "manual");
    int quantized = (mode == EXP_MANUAL && has_abs_ctrl && actual_abs_ctrl != requested_manual) ? 1 : 0;

    char req_buf[32];
    if (mode == EXP_MANUAL) {
        snprintf(req_buf, sizeof(req_buf), "%d", requested_manual);
    } else {
        snprintf(req_buf, sizeof(req_buf), "\"%s\"", mode_str);
    }

    char auto_buf[32];
    if (has_auto_ctrl) {
        snprintf(auto_buf, sizeof(auto_buf), "%d", actual_auto_ctrl);
    } else {
        snprintf(auto_buf, sizeof(auto_buf), "null");
    }

    char actual_buf[32];
    if (has_abs_ctrl) {
        snprintf(actual_buf, sizeof(actual_buf), "%d", actual_abs_ctrl);
    } else {
        snprintf(actual_buf, sizeof(actual_buf), "null");
    }

    char line[256];
    int len = snprintf(
        line, sizeof(line),
        "{\"mode\":\"%s\",\"requested\":%s,\"actual\":%s,\"auto_control\":%s,\"quantized\":%s}",
        mode_str, req_buf, actual_buf, auto_buf, quantized ? "true" : "false"
    );
    if (len < 0 || (size_t)len >= sizeof(line)) {
        fputs("exposure.json formatting overflow\n", stderr);
        return -1;
    }

    FILE *f = fopen("exposure.json", "wx");
    if (!f) {
        perror("exposure.json");
        return -1;
    }
    int write_err = (fprintf(f, "%s\n", line) < 0);
    int close_err = fclose(f);
    if (write_err || close_err != 0) {
        perror("exposure.json");
        return -1;
    }
    fprintf(stderr, "CAMERA_EXPOSURE %s\n", line);
    fflush(stderr);
    return 0;
}

/* Run with the new recording directory as cwd. A failed run is never published. */
int main(int argc, char **argv) {
    if (argc != 4) {
        fputs("usage: capture <device> <seconds> <auto|keep|exposure>\n", stderr);
        return 2;
    }
    if (!argv[2][0]) {
        fputs("invalid duration\n", stderr);
        return 2;
    }
    errno = 0;
    char *end = NULL;
    double duration = strtod(argv[2], &end);
    if (errno != 0 || !end || *end != '\0' || !(duration > 0.0 && duration <= 3600.0)) {
        fprintf(stderr, "invalid duration '%s' (expected (0, 3600] seconds)\n", argv[2]);
        return 2;
    }

    enum exposure_mode exp_mode = EXP_AUTO;
    int requested_manual = 0;
    if (parse_exposure_arg(argv[3], &exp_mode, &requested_manual) < 0) {
        fprintf(stderr, "invalid exposure '%s' (expected 'auto', 'keep', or 1..2147483647)\n", argv[3]);
        return 2;
    }

    int rc = 0;
    int fd = -1;
    int streaming = 0;
    unsigned mapped_count = 0;
    void **addr = NULL;
    unsigned *sizes = NULL;
    FILE *meta = NULL;

    fd = open(argv[1], O_RDWR | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        perror("open UVC");
        return 1;
    }

    struct v4l2_format fmt = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE};
    fmt.fmt.pix = (struct v4l2_pix_format){
        .width = 2560,
        .height = 720,
        .pixelformat = V4L2_PIX_FMT_MJPEG,
        .field = V4L2_FIELD_ANY,
    };
    if (xio(fd, VIDIOC_S_FMT, &fmt) < 0) {
        perror("VIDIOC_S_FMT");
        rc = 1;
        goto cleanup;
    }
    if (fmt.fmt.pix.width != 2560 || fmt.fmt.pix.height != 720 ||
        fmt.fmt.pix.pixelformat != V4L2_PIX_FMT_MJPEG) {
        fprintf(
            stderr,
            "negotiated V4L2 format %ux%u fourcc=0x%08x (expected 2560x720 MJPG)\n",
            fmt.fmt.pix.width, fmt.fmt.pix.height, fmt.fmt.pix.pixelformat
        );
        rc = 3;
        goto cleanup;
    }

    struct v4l2_streamparm rate = {.type = fmt.type};
    rate.parm.capture.timeperframe = (struct v4l2_fract){1, 60};
    if (xio(fd, VIDIOC_S_PARM, &rate) < 0) {
        perror("VIDIOC_S_PARM");
        rc = 1;
        goto cleanup;
    }

    int has_auto_ctrl = 0, actual_auto_ctrl = 0;
    int has_abs_ctrl = 0, actual_abs_ctrl = 0;
    if (configure_exposure(
            fd, argv[1], exp_mode, requested_manual,
            &has_auto_ctrl, &actual_auto_ctrl, &has_abs_ctrl, &actual_abs_ctrl) < 0) {
        rc = 1;
        goto cleanup;
    }

    struct v4l2_requestbuffers req = {
        .count = REQUESTED_BUFFERS,
        .type = fmt.type,
        .memory = V4L2_MEMORY_MMAP,
    };
    if (xio(fd, VIDIOC_REQBUFS, &req) < 0) {
        perror("VIDIOC_REQBUFS");
        rc = 1;
        goto cleanup;
    }
    if (req.count < MIN_BUFFERS || req.count > MAX_BUFFERS) {
        fprintf(stderr, "invalid V4L2 buffer count %u (expected %u..%u)\n",
                req.count, (unsigned)MIN_BUFFERS, (unsigned)MAX_BUFFERS);
        rc = 4;
        goto cleanup;
    }

    addr = calloc(req.count, sizeof(*addr));
    sizes = calloc(req.count, sizeof(*sizes));
    if (!addr || !sizes) {
        perror("calloc buffers");
        rc = 1;
        goto cleanup;
    }
    for (unsigned i = 0; i < req.count; ++i) {
        addr[i] = MAP_FAILED;
    }
    for (unsigned i = 0; i < req.count; ++i) {
        struct v4l2_buffer b = {.type = fmt.type, .memory = req.memory, .index = i};
        if (xio(fd, VIDIOC_QUERYBUF, &b) < 0) {
            perror("VIDIOC_QUERYBUF");
            rc = 1;
            goto cleanup;
        }
        if (b.length == 0) {
            fprintf(stderr, "VIDIOC_QUERYBUF returned zero length for buffer %u\n", i);
            rc = 4;
            goto cleanup;
        }
        sizes[i] = b.length;
        addr[i] = mmap(NULL, b.length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, b.m.offset);
        if (addr[i] == MAP_FAILED) {
            perror("mmap V4L2 buffer");
            rc = 1;
            goto cleanup;
        }
        mapped_count = i + 1;
        struct v4l2_buffer q = {.type = fmt.type, .memory = req.memory, .index = i};
        if (xio(fd, VIDIOC_QBUF, &q) < 0) {
            perror("VIDIOC_QBUF");
            rc = 1;
            goto cleanup;
        }
    }

    if (ensure_images_dir() < 0) {
        rc = 1;
        goto cleanup;
    }

    meta = fopen("capture.csv", "wx");
    if (!meta) {
        perror("capture.csv");
        rc = 1;
        goto cleanup;
    }
    if (fputs("pair_id,sequence,timestamp_ns,time_source,file\n", meta) == EOF || fflush(meta) != 0) {
        perror("capture.csv header");
        rc = 1;
        goto cleanup;
    }

    if (xio(fd, VIDIOC_STREAMON, &fmt.type) < 0) {
        perror("VIDIOC_STREAMON");
        rc = 1;
        goto cleanup;
    }
    streaming = 1;

    if (verify_streaming_exposure(
            fd, argv[1], exp_mode, requested_manual,
            &has_auto_ctrl, &actual_auto_ctrl, &has_abs_ctrl, &actual_abs_ctrl) < 0) {
        rc = 1;
        goto cleanup;
    }

    if (write_exposure_record(
            exp_mode, requested_manual,
            has_auto_ctrl, actual_auto_ctrl, has_abs_ctrl, actual_abs_ctrl) < 0) {
        rc = 1;
        goto cleanup;
    }

    double start = 0.0;
    if (now_sec(&start) < 0) {
        rc = 1;
        goto cleanup;
    }
    const double startup_limit = duration > STARTUP_TIMEOUT_S ? duration : STARTUP_TIMEOUT_S;
    const long long max_frame_gap_ns = (long long)((duration + 60.0) * 1000000000.0);

    unsigned n = 0;
    unsigned consecutive_bad = 0;
    unsigned total_bad = 0;
    unsigned eagain_spin = 0;
    long long last_ns = 0;
    unsigned first_ts_src = 0;

    for (;;) {
        double cur = 0.0;
        if (now_sec(&cur) < 0) {
            rc = 1;
            goto cleanup;
        }
        double elapsed = cur - start;
        if (n > 0 && elapsed >= duration) break;

        double hard_limit = (n == 0) ? startup_limit : (duration + STARTUP_TIMEOUT_S);
        if (elapsed >= hard_limit) {
            fprintf(
                stderr,
                "UVC capture timed out before completing valid stream (captured=%u, bad=%u, elapsed=%.3fs)\n",
                n, total_bad, elapsed
            );
            rc = (total_bad > 0) ? 6 : 5;
            goto cleanup;
        }

        double rem_ms = (hard_limit - elapsed) * 1000.0;
        int timeout_ms = POLL_TIMEOUT_MS;
        if (rem_ms < (double)POLL_TIMEOUT_MS) {
            timeout_ms = rem_ms <= 1.0 ? 1 : (int)rem_ms + 1;
        }

        struct pollfd p = {.fd = fd, .events = POLLIN, .revents = 0};
        int ready = poll(&p, 1, timeout_ms);
        if (ready < 0) {
            if (errno == EINTR) continue;
            perror("poll UVC");
            rc = 5;
            goto cleanup;
        }
        if (ready == 0) {
            fprintf(
                stderr,
                "UVC capture timed out after %d ms waiting for frame (captured=%u, bad=%u)\n",
                timeout_ms, n, total_bad
            );
            rc = 5;
            goto cleanup;
        }
        if ((p.revents & (POLLERR | POLLHUP | POLLNVAL)) && !(p.revents & POLLIN)) {
            fprintf(
                stderr,
                "UVC device poll error or disconnect (revents=0x%x, captured=%u)\n",
                (unsigned)p.revents, n
            );
            rc = 5;
            goto cleanup;
        }

        struct v4l2_buffer b = {.type = fmt.type, .memory = req.memory};
        if (xio(fd, VIDIOC_DQBUF, &b) < 0) {
            if (errno == EAGAIN) {
                if (++eagain_spin >= MAX_EAGAIN_SPIN) {
                    fputs("UVC VIDIOC_DQBUF repeated EAGAIN without frame progress\n", stderr);
                    rc = 5;
                    goto cleanup;
                }
                continue;
            }
            perror("VIDIOC_DQBUF");
            rc = 1;
            goto cleanup;
        }
        eagain_spin = 0;

        if (b.index >= req.count) {
            fprintf(
                stderr,
                "UVC VIDIOC_DQBUF returned out-of-range buffer index %u (count=%u)\n",
                b.index, req.count
            );
            rc = 6;
            goto cleanup;
        }

        const char *bad_reason = NULL;
        if (b.flags & V4L2_BUF_FLAG_ERROR) {
            bad_reason = "V4L2_BUF_FLAG_ERROR";
        } else if (b.bytesused == 0 || b.bytesused > sizes[b.index]) {
            bad_reason = "invalid bytesused";
        } else if (!valid_mjpeg_frame((const uint8_t *)addr[b.index], b.bytesused, 2560u, 720u)) {
            bad_reason = "corrupt or wrong-dimension MJPEG payload";
        }

        if (bad_reason != NULL) {
            ++total_bad;
            ++consecutive_bad;
            struct v4l2_buffer q = {.type = fmt.type, .memory = req.memory, .index = b.index};
            if (xio(fd, VIDIOC_QBUF, &q) < 0) {
                perror("VIDIOC_QBUF (requeue bad frame)");
                rc = 1;
                goto cleanup;
            }
            if (consecutive_bad >= MAX_CONSECUTIVE_BAD) {
                fprintf(
                    stderr,
                    "UVC capture aborted after %u consecutive bad frames (last=%s, total_bad=%u, captured=%u)\n",
                    consecutive_bad, bad_reason, total_bad, n
                );
                rc = 6;
                goto cleanup;
            }
            continue;
        }

        long long sec = (long long)b.timestamp.tv_sec;
        long long usec = (long long)b.timestamp.tv_usec;
        unsigned ts_src = b.flags & V4L2_BUF_FLAG_TIMESTAMP_MASK;
        if (sec < 0 || usec < 0 || usec >= 1000000LL ||
            (unsigned long long)sec > (unsigned long long)((LLONG_MAX - 999999000LL) / 1000000000LL)) {
            fprintf(
                stderr,
                "UVC capture aborted on invalid V4L2 timeval (tv_sec=%lld, tv_usec=%lld)\n",
                sec, usec
            );
            rc = 6;
            goto cleanup;
        }
        long long ns = sec * 1000000000LL + usec * 1000LL;
        if (ns <= 0) {
            fprintf(stderr, "UVC capture aborted on non-positive V4L2 timestamp (%lld ns)\n", ns);
            rc = 6;
            goto cleanup;
        }
        if (n > 0) {
            if (ts_src != first_ts_src) {
                fprintf(
                    stderr,
                    "UVC capture aborted on V4L2 timestamp clock change (0x%x -> 0x%x)\n",
                    first_ts_src, ts_src
                );
                rc = 6;
                goto cleanup;
            }
            if (ns <= last_ns || (ns - last_ns) > max_frame_gap_ns) {
                fprintf(
                    stderr,
                    "UVC capture aborted on abnormal V4L2 timestamp progression (%lld -> %lld ns)\n",
                    last_ns, ns
                );
                rc = 6;
                goto cleanup;
            }
        } else {
            first_ts_src = ts_src;
        }

        consecutive_bad = 0;
        last_ns = ns;
        unsigned pair_id = ++n;
        char name[64];
        snprintf(name, sizeof(name), "images/%08u.jpg", pair_id);
        FILE *image = fopen(name, "wbx");
        if (!image) {
            perror(name);
            rc = 1;
            goto cleanup;
        }
        size_t written = fwrite(addr[b.index], 1, b.bytesused, image);
        int img_close_err = fclose(image);
        if (written != b.bytesused || img_close_err != 0) {
            perror(name);
            rc = 1;
            goto cleanup;
        }

        const char *source = (ts_src == V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC)
                           ? "v4l2_monotonic"
                           : "v4l2_driver_timestamp";
        if (fprintf(meta, "%u,%u,%lld,%s,%s\n", pair_id, b.sequence, ns, source, name) < 0) {
            perror("capture.csv metadata");
            rc = 1;
            goto cleanup;
        }

        struct v4l2_buffer q = {.type = fmt.type, .memory = req.memory, .index = b.index};
        if (xio(fd, VIDIOC_QBUF, &q) < 0) {
            perror("VIDIOC_QBUF");
            rc = 1;
            goto cleanup;
        }
    }

    if (n == 0) {
        fputs("UVC capture produced zero valid frames\n", stderr);
        rc = 6;
        goto cleanup;
    }

    streaming = 0;
    if (xio(fd, VIDIOC_STREAMOFF, &fmt.type) < 0) {
        perror("VIDIOC_STREAMOFF");
        rc = 1;
        goto cleanup;
    }
    int flush_err = fflush(meta);
    int meta_close_err = fclose(meta);
    meta = NULL;
    if (flush_err != 0 || meta_close_err != 0) {
        perror("finish capture.csv");
        rc = 1;
        goto cleanup;
    }

cleanup:
    if (streaming && fd >= 0) {
        xio(fd, VIDIOC_STREAMOFF, &fmt.type);
    }
    if (meta) {
        fclose(meta);
    }
    if (addr && sizes) {
        for (unsigned i = 0; i < mapped_count; ++i) {
            if (addr[i] != MAP_FAILED && addr[i] != NULL) {
                munmap(addr[i], sizes[i]);
            }
        }
    }
    free(addr);
    free(sizes);
    if (fd >= 0) {
        close(fd);
    }
    return rc;
}
