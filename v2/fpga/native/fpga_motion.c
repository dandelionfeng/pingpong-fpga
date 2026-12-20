#define _GNU_SOURCE
#include "fpga_motion.h"

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sys/file.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define DEFAULT_DEV_PREFIX "/dev/ANLOGIC-PCI0"
#define BAR_MAP_BYTES      4096u
#define DMA_ALIGN_BYTES    4096u

struct eye_slot {
    int      valid;
    uint64_t hash;
    uint64_t pair_id;
    uint64_t use_seq;
    uint8_t *frame;
};

struct fpga_motion {
    pthread_mutex_t lock;
    int             user_fd;
    int             h2c_fd;
    int             c2h_fd;
    void           *bar;
    uint8_t        *tx_buf;
    uint8_t        *rx_buf;
    uint32_t        bar_magic;
    uint32_t        hw_version;
    uint64_t        next_pair_id;
    uint64_t        use_counter;
    uint64_t        total_transfers;
    uint64_t        cache_hits;
    uint64_t        cache_misses;
    struct eye_slot slots[2];
};

struct rx_job {
    int      fd;
    uint8_t *buf;
    size_t   len;
    int      rc;
};

static inline void put_le(uint8_t *dst, uint64_t val, int nbytes) {
    for (int i = 0; i < nbytes; ++i) {
        dst[i] = (uint8_t)((val >> (8 * i)) & 0xFFu);
    }
}

static inline uint64_t get_le(const uint8_t *src, int nbytes) {
    uint64_t val = 0;
    for (int i = 0; i < nbytes; ++i) {
        val |= ((uint64_t)src[i]) << (8 * i);
    }
    return val;
}

static uint64_t fnv1a_64(const uint8_t *data, size_t len) {
    uint64_t h = 14695981039346656037ULL;
    for (size_t i = 0; i < len; ++i) {
        h ^= (uint64_t)data[i];
        h *= 1099511628211ULL;
    }
    return h;
}

static uint64_t monotonic_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static inline volatile uint32_t *bar_reg(struct fpga_motion *ctx, uint32_t offset) {
    return (volatile uint32_t *)((char *)ctx->bar + offset);
}

static int write_all(int fd, const uint8_t *buf, size_t len) {
    size_t done = 0;
    while (done < len) {
        ssize_t n = write(fd, buf + done, len - done);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        done += (size_t)n;
    }
    return 0;
}

static int read_all(int fd, uint8_t *buf, size_t len) {
    size_t done = 0;
    while (done < len) {
        ssize_t n = read(fd, buf + done, len - done);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        done += (size_t)n;
    }
    return 0;
}

static void *rx_worker(void *arg) {
    struct rx_job *job = (struct rx_job *)arg;
    job->rc = read_all(job->fd, job->buf, job->len);
    return NULL;
}

static void unpack_mask_lsb(const uint8_t *packed, uint8_t *out_gray) {
    for (size_t byte_idx = 0; byte_idx < FPGA_MOTION_MASK_BYTES; ++byte_idx) {
        uint8_t b = packed[byte_idx];
        uint8_t *dst = out_gray + (byte_idx << 3);
        dst[0] = (b & 0x01u) ? 255u : 0u;
        dst[1] = (b & 0x02u) ? 255u : 0u;
        dst[2] = (b & 0x04u) ? 255u : 0u;
        dst[3] = (b & 0x08u) ? 255u : 0u;
        dst[4] = (b & 0x10u) ? 255u : 0u;
        dst[5] = (b & 0x20u) ? 255u : 0u;
        dst[6] = (b & 0x40u) ? 255u : 0u;
        dst[7] = (b & 0x80u) ? 255u : 0u;
    }
}

static void hw_pulse_reset_locked(struct fpga_motion *ctx) {
    *bar_reg(ctx, FPGA_MOTION_BAR_REG_CTRL) = 0u;
    __sync_synchronize();
    usleep(1000);
    *bar_reg(ctx, FPGA_MOTION_BAR_REG_CTRL) = 1u;
    __sync_synchronize();
    ctx->slots[0].valid = 0;
    ctx->slots[1].valid = 0;
}

static int xfer_frame_locked(
    struct fpga_motion *ctx,
    const uint8_t *gray,
    uint8_t eye,
    uint8_t threshold,
    uint8_t flags,
    uint64_t pair_id,
    uint64_t timestamp_ns,
    int check_ref,
    uint8_t expected_ref_valid,
    uint64_t expected_ref_id,
    uint8_t *out_mask,
    fpga_motion_meta_t *out_meta
) {
    eye &= 1u;
    memset(ctx->tx_buf, 0, FPGA_MOTION_REQ_HDR_BYTES);
    put_le(ctx->tx_buf + 0,  FPGA_MOTION_REQ_MAGIC,  4);
    put_le(ctx->tx_buf + 4,  FPGA_MOTION_CONFIG_TAG, 4);
    put_le(ctx->tx_buf + 8,  pair_id,                8);
    put_le(ctx->tx_buf + 16, timestamp_ns,           8);
    ctx->tx_buf[24] = eye;
    ctx->tx_buf[25] = threshold;
    ctx->tx_buf[26] = flags;
    ctx->tx_buf[27] = 0u; /* feature_mode = 0 */
    put_le(ctx->tx_buf + 28, 1024u,                  4);
    memcpy(ctx->tx_buf + FPGA_MOTION_REQ_HDR_BYTES, gray, FPGA_MOTION_PIXELS);

    struct rx_job rx = {
        .fd  = ctx->c2h_fd,
        .buf = ctx->rx_buf,
        .len = FPGA_MOTION_RSP_BYTES,
        .rc  = -1
    };
    pthread_t th;
    if (pthread_create(&th, NULL, rx_worker, &rx) != 0) {
        return FPGA_MOTION_ERR_DMA_IO;
    }

    int tx_rc = write_all(ctx->h2c_fd, ctx->tx_buf, FPGA_MOTION_REQ_BYTES);
    pthread_join(th, NULL);

    if (tx_rc != 0 || rx.rc != 0) {
        hw_pulse_reset_locked(ctx);
        return FPGA_MOTION_ERR_DMA_IO;
    }

    const uint8_t *rsp = ctx->rx_buf;
    uint32_t rsp_magic    = (uint32_t)get_le(rsp + 0,  4);
    uint32_t rsp_cfg      = (uint32_t)get_le(rsp + 4,  4);
    uint64_t rsp_pair_id  = get_le(rsp + 8,  8);
    uint64_t rsp_ts       = get_le(rsp + 16, 8);
    uint64_t rsp_ref_id   = get_le(rsp + 24, 8);
    uint8_t  rsp_eye      = rsp[32];
    uint8_t  rsp_ref_ok   = rsp[33];
    uint8_t  rsp_mode     = rsp[34];
    uint8_t  rsp_thresh   = rsp[35];
    uint16_t rsp_w        = (uint16_t)get_le(rsp + 36, 2);
    uint16_t rsp_h        = (uint16_t)get_le(rsp + 38, 2);
    uint32_t rsp_payload  = (uint32_t)get_le(rsp + 40, 4);
    uint32_t rsp_hw_ver   = (uint32_t)get_le(rsp + 44, 4);

    if (rsp_magic != FPGA_MOTION_RSP_MAGIC ||
        rsp_cfg != FPGA_MOTION_CONFIG_TAG ||
        rsp_pair_id != pair_id ||
        rsp_ts != timestamp_ns ||
        rsp_eye != eye ||
        rsp_mode != 0u ||
        rsp_thresh != threshold ||
        rsp_w != FPGA_MOTION_WIDTH ||
        rsp_h != FPGA_MOTION_HEIGHT ||
        rsp_payload != FPGA_MOTION_MASK_BYTES ||
        rsp_hw_ver != ctx->hw_version) {
        hw_pulse_reset_locked(ctx);
        return FPGA_MOTION_ERR_PROTOCOL;
    }

    if (check_ref) {
        if (rsp_ref_ok != expected_ref_valid ||
            (expected_ref_valid && rsp_ref_id != expected_ref_id) ||
            (!expected_ref_valid && rsp_ref_id != 0u)) {
            hw_pulse_reset_locked(ctx);
            return FPGA_MOTION_ERR_PROTOCOL;
        }
    }

    if (out_mask != NULL) {
        unpack_mask_lsb(rsp + FPGA_MOTION_RSP_HDR_BYTES, out_mask);
    }
    if (out_meta != NULL) {
        out_meta->pair_id         = rsp_pair_id;
        out_meta->timestamp_ns    = rsp_ts;
        out_meta->reference_id    = rsp_ref_id;
        out_meta->config_tag      = rsp_cfg;
        out_meta->hw_version      = rsp_hw_ver;
        out_meta->width           = rsp_w;
        out_meta->height          = rsp_h;
        out_meta->eye             = rsp_eye;
        out_meta->reference_valid = rsp_ref_ok;
        out_meta->feature_mode    = rsp_mode;
        out_meta->threshold       = rsp_thresh;
    }
    ctx->total_transfers++;
    return FPGA_MOTION_OK;
}

int fpga_motion_open(const char *dev_prefix, fpga_motion_t **out) {
    if (out == NULL) return FPGA_MOTION_ERR_ARG;
    *out = NULL;

    const char *prefix = dev_prefix;
    if (prefix == NULL || prefix[0] == '\0') {
        const char *env = getenv("FPGA_MOTION_DEV_PREFIX");
        prefix = (env != NULL && env[0] != '\0') ? env : DEFAULT_DEV_PREFIX;
    }

    struct fpga_motion *ctx = (struct fpga_motion *)calloc(1, sizeof(*ctx));
    if (ctx == NULL) return FPGA_MOTION_ERR_NOMEM;
    ctx->user_fd = -1;
    ctx->h2c_fd  = -1;
    ctx->c2h_fd  = -1;
    ctx->bar     = MAP_FAILED;
    pthread_mutex_init(&ctx->lock, NULL);

    char path_user[512], path_h2c[512], path_c2h[512];
    if (snprintf(path_user, sizeof(path_user), "%s_user", prefix) >= (int)sizeof(path_user) ||
        snprintf(path_h2c,  sizeof(path_h2c),  "%s_h2c_0", prefix) >= (int)sizeof(path_h2c) ||
        snprintf(path_c2h,  sizeof(path_c2h),  "%s_c2h_0", prefix) >= (int)sizeof(path_c2h)) {
        fpga_motion_close(ctx);
        return FPGA_MOTION_ERR_ARG;
    }

    ctx->user_fd = open(path_user, O_RDWR | O_SYNC | O_CLOEXEC);
    if (ctx->user_fd < 0 || flock(ctx->user_fd, LOCK_EX | LOCK_NB) < 0) {
        fpga_motion_close(ctx);
        return FPGA_MOTION_ERR_OPEN_BAR;
    }

    ctx->bar = mmap(NULL, BAR_MAP_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, ctx->user_fd, 0);
    if (ctx->bar == MAP_FAILED) {
        fpga_motion_close(ctx);
        return FPGA_MOTION_ERR_MMAP_BAR;
    }

    ctx->bar_magic  = *bar_reg(ctx, FPGA_MOTION_BAR_REG_MAGIC);
    ctx->hw_version = *bar_reg(ctx, FPGA_MOTION_BAR_REG_VERSION);
    if (ctx->bar_magic != FPGA_MOTION_BAR_MAGIC || ctx->hw_version != FPGA_MOTION_HW_VERSION) {
        fpga_motion_close(ctx);
        return FPGA_MOTION_ERR_BAD_HW;
    }

    hw_pulse_reset_locked(ctx);

    ctx->h2c_fd = open(path_h2c, O_WRONLY | O_CLOEXEC);
    ctx->c2h_fd = open(path_c2h, O_RDONLY | O_CLOEXEC);
    if (ctx->h2c_fd < 0 || ctx->c2h_fd < 0) {
        fpga_motion_close(ctx);
        return FPGA_MOTION_ERR_OPEN_DMA;
    }

    void *tx = NULL, *rx = NULL;
    if (posix_memalign(&tx, DMA_ALIGN_BYTES, FPGA_MOTION_REQ_BYTES) != 0 ||
        posix_memalign(&rx, DMA_ALIGN_BYTES, FPGA_MOTION_RSP_BYTES) != 0) {
        free(tx);
        free(rx);
        fpga_motion_close(ctx);
        return FPGA_MOTION_ERR_NOMEM;
    }
    ctx->tx_buf = (uint8_t *)tx;
    ctx->rx_buf = (uint8_t *)rx;

    ctx->slots[0].frame = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
    ctx->slots[1].frame = (uint8_t *)malloc(FPGA_MOTION_PIXELS);
    if (ctx->slots[0].frame == NULL || ctx->slots[1].frame == NULL) {
        fpga_motion_close(ctx);
        return FPGA_MOTION_ERR_NOMEM;
    }

    *out = ctx;
    return FPGA_MOTION_OK;
}

void fpga_motion_close(fpga_motion_t *ctx) {
    if (ctx == NULL) return;
    if (ctx->h2c_fd >= 0) close(ctx->h2c_fd);
    if (ctx->c2h_fd >= 0) close(ctx->c2h_fd);
    if (ctx->bar != MAP_FAILED && ctx->bar != NULL) munmap(ctx->bar, BAR_MAP_BYTES);
    if (ctx->user_fd >= 0) close(ctx->user_fd);
    free(ctx->tx_buf);
    free(ctx->rx_buf);
    free(ctx->slots[0].frame);
    free(ctx->slots[1].frame);
    pthread_mutex_destroy(&ctx->lock);
    free(ctx);
}

int fpga_motion_reset(fpga_motion_t *ctx) {
    if (ctx == NULL) return FPGA_MOTION_ERR_ARG;
    pthread_mutex_lock(&ctx->lock);
    hw_pulse_reset_locked(ctx);
    pthread_mutex_unlock(&ctx->lock);
    return FPGA_MOTION_OK;
}

int fpga_motion_info(fpga_motion_t *ctx, fpga_motion_info_t *info) {
    if (ctx == NULL || info == NULL) return FPGA_MOTION_ERR_ARG;
    pthread_mutex_lock(&ctx->lock);
    info->bar_magic       = ctx->bar_magic;
    info->hw_version      = ctx->hw_version;
    info->width           = FPGA_MOTION_WIDTH;
    info->height          = FPGA_MOTION_HEIGHT;
    info->total_transfers = ctx->total_transfers;
    info->cache_hits      = ctx->cache_hits;
    info->cache_misses    = ctx->cache_misses;
    pthread_mutex_unlock(&ctx->lock);
    return FPGA_MOTION_OK;
}

int fpga_motion_step(
    fpga_motion_t *ctx,
    const uint8_t *gray_640x360,
    uint8_t eye,
    uint8_t threshold,
    uint8_t flags,
    uint64_t pair_id,
    uint64_t timestamp_ns,
    uint8_t *out_mask_640x360,
    fpga_motion_meta_t *out_meta
) {
    if (ctx == NULL || gray_640x360 == NULL || eye > 1u) {
        return FPGA_MOTION_ERR_ARG;
    }
    pthread_mutex_lock(&ctx->lock);
    if (flags & FPGA_MOTION_FLAG_CLEAR_ALL) {
        ctx->slots[0].valid = 0;
        ctx->slots[1].valid = 0;
    } else {
        ctx->slots[eye].valid = 0;
    }
    int rc = xfer_frame_locked(
        ctx, gray_640x360, eye, threshold, flags,
        pair_id, timestamp_ns, 0, 0, 0, out_mask_640x360, out_meta
    );
    pthread_mutex_unlock(&ctx->lock);
    return rc;
}

int fpga_motion_mask(
    fpga_motion_t *ctx,
    const uint8_t *prev_gray_640x360,
    const uint8_t *curr_gray_640x360,
    uint8_t threshold,
    uint8_t *out_mask_640x360
) {
    if (ctx == NULL || prev_gray_640x360 == NULL ||
        curr_gray_640x360 == NULL || out_mask_640x360 == NULL) {
        return FPGA_MOTION_ERR_ARG;
    }

    uint64_t prev_hash = fnv1a_64(prev_gray_640x360, FPGA_MOTION_PIXELS);
    uint64_t curr_hash = fnv1a_64(curr_gray_640x360, FPGA_MOTION_PIXELS);

    pthread_mutex_lock(&ctx->lock);

    int slot = -1;
    for (int i = 0; i < 2; ++i) {
        if (ctx->slots[i].valid &&
            ctx->slots[i].hash == prev_hash &&
            memcmp(ctx->slots[i].frame, prev_gray_640x360, FPGA_MOTION_PIXELS) == 0) {
            slot = i;
            break;
        }
    }

    int rc = FPGA_MOTION_OK;
    if (slot >= 0) {
        ctx->cache_hits++;
        uint64_t pid = ++ctx->next_pair_id;
        uint64_t ts  = monotonic_ns();
        rc = xfer_frame_locked(
            ctx, curr_gray_640x360, (uint8_t)slot, threshold, 0u,
            pid, ts, 1, 1u, ctx->slots[slot].pair_id, out_mask_640x360, NULL
        );
        if (rc == FPGA_MOTION_OK) {
            memcpy(ctx->slots[slot].frame, curr_gray_640x360, FPGA_MOTION_PIXELS);
            ctx->slots[slot].hash    = curr_hash;
            ctx->slots[slot].pair_id = pid;
            ctx->slots[slot].use_seq = ++ctx->use_counter;
            ctx->slots[slot].valid   = 1;
        }
    } else {
        ctx->cache_misses++;
        if (!ctx->slots[0].valid) {
            slot = 0;
        } else if (!ctx->slots[1].valid) {
            slot = 1;
        } else {
            slot = (ctx->slots[0].use_seq <= ctx->slots[1].use_seq) ? 0 : 1;
        }

        uint64_t seed_pid = ++ctx->next_pair_id;
        uint64_t seed_ts  = monotonic_ns();
        rc = xfer_frame_locked(
            ctx, prev_gray_640x360, (uint8_t)slot, threshold, FPGA_MOTION_FLAG_SEED_EYE,
            seed_pid, seed_ts, 1, 0u, 0u, NULL, NULL
        );
        if (rc == FPGA_MOTION_OK) {
            uint64_t cur_pid = ++ctx->next_pair_id;
            uint64_t cur_ts  = monotonic_ns();
            if (cur_ts <= seed_ts) cur_ts = seed_ts + 1u;
            rc = xfer_frame_locked(
                ctx, curr_gray_640x360, (uint8_t)slot, threshold, 0u,
                cur_pid, cur_ts, 1, 1u, seed_pid, out_mask_640x360, NULL
            );
            if (rc == FPGA_MOTION_OK) {
                memcpy(ctx->slots[slot].frame, curr_gray_640x360, FPGA_MOTION_PIXELS);
                ctx->slots[slot].hash    = curr_hash;
                ctx->slots[slot].pair_id = cur_pid;
                ctx->slots[slot].use_seq = ++ctx->use_counter;
                ctx->slots[slot].valid   = 1;
            }
        }
    }

    pthread_mutex_unlock(&ctx->lock);
    return rc;
}

const char *fpga_motion_strerror(int code) {
    switch (code) {
        case FPGA_MOTION_OK:           return "ok";
        case FPGA_MOTION_ERR_ARG:      return "invalid argument";
        case FPGA_MOTION_ERR_NOMEM:    return "out of memory";
        case FPGA_MOTION_ERR_OPEN_BAR: return "failed to open PCIe SGDMA BAR user device";
        case FPGA_MOTION_ERR_MMAP_BAR: return "failed to mmap PCIe SGDMA BAR";
        case FPGA_MOTION_ERR_BAD_HW:   return "unexpected FPGA BAR magic or hardware version";
        case FPGA_MOTION_ERR_OPEN_DMA: return "failed to open PCIe SGDMA H2C/C2H device";
        case FPGA_MOTION_ERR_DMA_IO:   return "PCIe SGDMA H2C/C2H transfer error or short I/O";
        case FPGA_MOTION_ERR_PROTOCOL: return "AMR7 response header, reference, or geometry mismatch";
        default:                       return "unknown FPGA motion error";
    }
}
