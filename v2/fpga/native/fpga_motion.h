#ifndef V2_FPGA_MOTION_H
#define V2_FPGA_MOTION_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define FPGA_MOTION_WIDTH          640u
#define FPGA_MOTION_HEIGHT         360u
#define FPGA_MOTION_PIXELS         (FPGA_MOTION_WIDTH * FPGA_MOTION_HEIGHT)
#define FPGA_MOTION_REQ_HDR_BYTES  32u
#define FPGA_MOTION_REQ_BYTES      (FPGA_MOTION_REQ_HDR_BYTES + FPGA_MOTION_PIXELS)
#define FPGA_MOTION_RSP_HDR_BYTES  48u
#define FPGA_MOTION_MASK_BYTES     (FPGA_MOTION_PIXELS / 8u)
#define FPGA_MOTION_RSP_BYTES      (FPGA_MOTION_RSP_HDR_BYTES + FPGA_MOTION_MASK_BYTES)

#define FPGA_MOTION_REQ_MAGIC      0x374D4241u /* "ABM7" */
#define FPGA_MOTION_RSP_MAGIC      0x37524D41u /* "AMR7" */
#define FPGA_MOTION_BAR_MAGIC      0x37504D41u /* "AMP7" */
#define FPGA_MOTION_HW_VERSION     1u
#define FPGA_MOTION_CONFIG_TAG     0xA7010001u
#define FPGA_MOTION_DEFAULT_THRESH 12u

#define FPGA_MOTION_BAR_REG_CTRL    0x20u
#define FPGA_MOTION_BAR_REG_MAGIC   0x30u
#define FPGA_MOTION_BAR_REG_VERSION 0x34u

#define FPGA_MOTION_FLAG_CLEAR_ALL 0x01u
#define FPGA_MOTION_FLAG_SEED_EYE  0x02u

enum fpga_motion_status {
    FPGA_MOTION_OK              =  0,
    FPGA_MOTION_ERR_ARG         = -1,
    FPGA_MOTION_ERR_NOMEM       = -2,
    FPGA_MOTION_ERR_OPEN_BAR    = -3,
    FPGA_MOTION_ERR_MMAP_BAR    = -4,
    FPGA_MOTION_ERR_BAD_HW      = -5,
    FPGA_MOTION_ERR_OPEN_DMA    = -6,
    FPGA_MOTION_ERR_DMA_IO      = -7,
    FPGA_MOTION_ERR_PROTOCOL    = -8
};

typedef struct fpga_motion fpga_motion_t;

typedef struct fpga_motion_info {
    uint32_t bar_magic;
    uint32_t hw_version;
    uint32_t width;
    uint32_t height;
    uint64_t total_transfers;
    uint64_t cache_hits;
    uint64_t cache_misses;
} fpga_motion_info_t;

typedef struct fpga_motion_meta {
    uint64_t pair_id;
    uint64_t timestamp_ns;
    uint64_t reference_id;
    uint32_t config_tag;
    uint32_t hw_version;
    uint16_t width;
    uint16_t height;
    uint8_t  eye;
    uint8_t  reference_valid;
    uint8_t  feature_mode;
    uint8_t  threshold;
} fpga_motion_meta_t;

int fpga_motion_open(const char *dev_prefix, fpga_motion_t **out);
void fpga_motion_close(fpga_motion_t *ctx);
int fpga_motion_reset(fpga_motion_t *ctx);
int fpga_motion_info(fpga_motion_t *ctx, fpga_motion_info_t *info);

/* Low-level single-eye ABM7/AMR7 SGDMA round-trip (640x360 GRAY8 -> 640x360 0/255 mask). */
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
);

/* Stateless pair interface backed by dual-eye ERAM cache on the FPGA. */
int fpga_motion_mask(
    fpga_motion_t *ctx,
    const uint8_t *prev_gray_640x360,
    const uint8_t *curr_gray_640x360,
    uint8_t threshold,
    uint8_t *out_mask_640x360
);

const char *fpga_motion_strerror(int code);

#ifdef __cplusplus
}
#endif

#endif /* V2_FPGA_MOTION_H */
