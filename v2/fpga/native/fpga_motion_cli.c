#define _GNU_SOURCE
#include "fpga_motion.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1e3 + (double)ts.tv_nsec * 1e-6;
}

static void ref_gaussian(const uint8_t *in, uint8_t *out) {
    const int W = (int)FPGA_MOTION_WIDTH;
    const int H = (int)FPGA_MOTION_HEIGHT;
    uint16_t *hor = (uint16_t *)malloc((size_t)W * (size_t)H * sizeof(uint16_t));
    if (!hor) return;
    for (int y = 0; y < H; ++y) {
        const uint8_t *s = in + y * W;
        uint16_t *d = hor + y * W;
        d[0] = (uint16_t)(3 * s[0] + s[1]);
        for (int x = 1; x < W - 1; ++x) {
            d[x] = (uint16_t)(s[x - 1] + 2 * s[x] + s[x + 1]);
        }
        d[W - 1] = (uint16_t)(s[W - 2] + 3 * s[W - 1]);
    }
    for (int y = 0; y < H; ++y) {
        const uint16_t *a = hor + (y > 0 ? y - 1 : 0) * W;
        const uint16_t *b = hor + y * W;
        const uint16_t *c = hor + (y + 1 < H ? y + 1 : H - 1) * W;
        uint8_t *d = out + y * W;
        for (int x = 0; x < W; ++x) {
            d[x] = (uint8_t)((a[x] + 2 * b[x] + c[x] + 8) >> 4);
        }
    }
    free(hor);
}

static void ref_morph(const uint8_t *in, uint8_t *out, int dilate) {
    const int W = (int)FPGA_MOTION_WIDTH;
    const int H = (int)FPGA_MOTION_HEIGHT;
    uint8_t *hor = (uint8_t *)malloc((size_t)W * (size_t)H);
    if (!hor) return;
    for (int y = 0; y < H; ++y) {
        const uint8_t *s = in + y * W;
        uint8_t *d = hor + y * W;
        for (int x = 0; x < W; ++x) {
            uint8_t l = s[x > 0 ? x - 1 : 0];
            uint8_t m = s[x];
            uint8_t r = s[x + 1 < W ? x + 1 : W - 1];
            d[x] = dilate ? (uint8_t)(l | m | r) : (uint8_t)(l & m & r);
        }
    }
    for (int y = 0; y < H; ++y) {
        const uint8_t *a = hor + (y > 0 ? y - 1 : 0) * W;
        const uint8_t *b = hor + y * W;
        const uint8_t *c = hor + (y + 1 < H ? y + 1 : H - 1) * W;
        uint8_t *d = out + y * W;
        for (int x = 0; x < W; ++x) {
            d[x] = dilate ? (uint8_t)(a[x] | b[x] | c[x]) : (uint8_t)(a[x] & b[x] & c[x]);
        }
    }
    free(hor);
}

static void ref_mask(const uint8_t *prev, const uint8_t *curr, uint8_t thresh, uint8_t *out) {
    uint8_t *g0 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
    uint8_t *g1 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
    uint8_t *t0 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
    uint8_t *t1 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
    ref_gaussian(prev, g0);
    ref_gaussian(curr, g1);
    for (size_t i = 0; i < FPGA_MOTION_PIXELS; ++i) {
        int d = (int)g1[i] - (int)g0[i];
        if (d < 0) d = -d;
        t0[i] = (d > (int)thresh) ? 255u : 0u;
    }
    ref_morph(t0, t1, 0);
    ref_morph(t1, t0, 1);
    ref_morph(t0, t1, 1);
    ref_morph(t1, out, 0);
    free(g0);
    free(g1);
    free(t0);
    free(t1);
}

static void synth_frame(uint8_t *buf, int bx, int by) {
    const int W = (int)FPGA_MOTION_WIDTH;
    const int H = (int)FPGA_MOTION_HEIGHT;
    for (int y = 0; y < H; ++y) {
        for (int x = 0; x < W; ++x) {
            uint8_t v = (uint8_t)(((x * 3 + y * 5) % 96) + 32);
            int dx = x - bx;
            int dy = y - by;
            if (dx * dx + dy * dy <= 64) v = 240u;
            buf[y * W + x] = v;
        }
    }
}

static void usage(const char *prog) {
    fprintf(stderr,
            "Usage:\n"
            "  %s probe [dev_prefix]\n"
            "  %s selftest [dev_prefix]\n"
            "  %s mask <prev_640x360.raw> <curr_640x360.raw> <out_640x360.raw> [threshold] [dev_prefix]\n",
            prog, prog, prog);
}

int main(int argc, char **argv) {
    if (argc < 2) {
        usage(argv[0]);
        return 2;
    }
    const char *cmd = argv[1];
    if (strcmp(cmd, "probe") == 0) {
        const char *dev = (argc >= 3) ? argv[2] : NULL;
        fpga_motion_t *ctx = NULL;
        int rc = fpga_motion_open(dev, &ctx);
        if (rc != FPGA_MOTION_OK) {
            fprintf(stderr, "probe failed (%d): %s\n", rc, fpga_motion_strerror(rc));
            return 1;
        }
        fpga_motion_info_t info;
        fpga_motion_info(ctx, &info);
        printf("BAR_MAGIC=0x%08x HW_VERSION=%u GEOMETRY=%ux%u\n",
               info.bar_magic, info.hw_version, info.width, info.height);
        fpga_motion_close(ctx);
        return 0;
    }

    if (strcmp(cmd, "selftest") == 0) {
        const char *dev = (argc >= 3) ? argv[2] : NULL;
        fpga_motion_t *ctx = NULL;
        int rc = fpga_motion_open(dev, &ctx);
        if (rc != FPGA_MOTION_OK) {
            fprintf(stderr, "open failed (%d): %s\n", rc, fpga_motion_strerror(rc));
            return 1;
        }
        uint8_t *l0 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *l1 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *l2 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *r0 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *r1 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *r2 = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *got = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *exp = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        synth_frame(l0, 120, 150);
        synth_frame(l1, 160, 140);
        synth_frame(l2, 200, 130);
        synth_frame(r0, 500, 200);
        synth_frame(r1, 460, 190);
        synth_frame(r2, 420, 180);

        const uint8_t *pairs[4][2] = {{l0, l1}, {r0, r1}, {l1, l2}, {r1, r2}};
        double t0 = now_ms();
        for (int i = 0; i < 4; ++i) {
            rc = fpga_motion_mask(ctx, pairs[i][0], pairs[i][1], FPGA_MOTION_DEFAULT_THRESH, got);
            if (rc != FPGA_MOTION_OK) {
                fprintf(stderr, "step %d failed (%d): %s\n", i, rc, fpga_motion_strerror(rc));
                fpga_motion_close(ctx);
                return 1;
            }
            ref_mask(pairs[i][0], pairs[i][1], FPGA_MOTION_DEFAULT_THRESH, exp);
            if (memcmp(got, exp, FPGA_MOTION_PIXELS) != 0) {
                fprintf(stderr, "step %d bit-exact mismatch against CPU reference\n", i);
                fpga_motion_close(ctx);
                return 1;
            }
        }
        double elapsed = now_ms() - t0;
        fpga_motion_info_t info;
        fpga_motion_info(ctx, &info);
        printf("SELFTEST_PASS pairs=4 transfers=%llu hits=%llu misses=%llu elapsed_ms=%.3f\n",
               (unsigned long long)info.total_transfers,
               (unsigned long long)info.cache_hits,
               (unsigned long long)info.cache_misses,
               elapsed);
        free(l0); free(l1); free(l2); free(r0); free(r1); free(r2); free(got); free(exp);
        fpga_motion_close(ctx);
        return (info.cache_hits == 2 && info.cache_misses == 2 && info.total_transfers == 6) ? 0 : 1;
    }

    if (strcmp(cmd, "mask") == 0 && argc >= 5) {
        uint8_t thr = (argc >= 6) ? (uint8_t)atoi(argv[5]) : FPGA_MOTION_DEFAULT_THRESH;
        const char *dev = (argc >= 7) ? argv[6] : NULL;
        uint8_t *prev = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *curr = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        uint8_t *out  = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
        FILE *f0 = fopen(argv[2], "rb");
        FILE *f1 = fopen(argv[3], "rb");
        if (!f0 || !f1 ||
            fread(prev, 1, FPGA_MOTION_PIXELS, f0) != FPGA_MOTION_PIXELS ||
            fread(curr, 1, FPGA_MOTION_PIXELS, f1) != FPGA_MOTION_PIXELS) {
            fprintf(stderr, "failed to read 640x360 raw input frames\n");
            return 1;
        }
        fclose(f0);
        fclose(f1);

        fpga_motion_t *ctx = NULL;
        int rc = fpga_motion_open(dev, &ctx);
        if (rc != FPGA_MOTION_OK) {
            fprintf(stderr, "open failed (%d): %s\n", rc, fpga_motion_strerror(rc));
            return 1;
        }
        rc = fpga_motion_mask(ctx, prev, curr, thr, out);
        fpga_motion_close(ctx);
        if (rc != FPGA_MOTION_OK) {
            fprintf(stderr, "mask failed (%d): %s\n", rc, fpga_motion_strerror(rc));
            return 1;
        }
        FILE *fo = fopen(argv[4], "wb");
        if (!fo || fwrite(out, 1, FPGA_MOTION_PIXELS, fo) != FPGA_MOTION_PIXELS || fclose(fo) != 0) {
            fprintf(stderr, "failed to write output mask\n");
            return 1;
        }
        free(prev); free(curr); free(out);
        return 0;
    }

    usage(argv[0]);
    return 2;
}
