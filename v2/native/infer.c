#include <rknn_api.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* Keep output descriptors in logical stride/box/class order. */
struct detector {
    rknn_context ctx;
    uint32_t index[6];
    float scale[6];
    int32_t zp[6];
    unsigned classes;
};
void detector_close(struct detector *d) {
    if (d) {
        rknn_destroy(d->ctx);
        free(d);
    }
}

int detector_open(const void *bytes, uint32_t size, struct detector **out) {
    struct detector *d = calloc(1, sizeof(*d));
    if (!d) return -1;
    if (rknn_init(&d->ctx, (void *)bytes, size, 0, NULL)) { free(d); return -2; }
    rknn_input_output_num counts = {0};
    if (rknn_query(d->ctx, RKNN_QUERY_IN_OUT_NUM, &counts, sizeof(counts)) ||
        counts.n_input != 1 || counts.n_output != 6) goto invalid;
    unsigned seen = 0;
    for (unsigned i = 0; i < 6; ++i) {
        rknn_tensor_attr a = {.index = i};
        if (rknn_query(d->ctx, RKNN_QUERY_OUTPUT_ATTR, &a, sizeof(a)) ||
            a.type != RKNN_TENSOR_INT8 || a.fmt != RKNN_TENSOR_NCHW ||
            a.n_dims != 4 || a.dims[0] != 1 || a.dims[2] != a.dims[3]) goto invalid;
        unsigned side = a.dims[2], channels = a.dims[1];
        if ((channels != 2 && channels != 3 && channels != 64) ||
            (side != 80 && side != 40 && side != 20)) goto invalid;
        unsigned slot = (side == 80 ? 0 : side == 40 ? 2 : 4) + (channels != 64);
        if (channels != 64) {
            if (d->classes && d->classes != channels) goto invalid;
            d->classes = channels;
        }
        if (seen & (1u << slot)) goto invalid;
        seen |= 1u << slot;
        d->index[slot] = i;
        if (a.qnt_type == RKNN_TENSOR_QNT_AFFINE_ASYMMETRIC) {
            d->scale[slot] = a.scale;
            d->zp[slot] = a.zp;
        }
    }
    *out = d;
    return 0;
invalid:
    detector_close(d);
    return -3;
}

unsigned detector_classes(const struct detector *d) { return d->classes; }

int detector_core(struct detector *d, int core_mask) { return rknn_set_core_mask(d->ctx, core_mask); }

int detector_quantization(const struct detector *d, float *scales, int32_t *zps) {
    for (unsigned i = 0; i < 6; ++i) {
        if (!(d->scale[i] > 0)) return -1;
        scales[i] = d->scale[i];
        zps[i] = d->zp[i];
    }
    return 0;
}

static int run(struct detector *d, const uint8_t *rgb, uint8_t *heads, int floats) {
    rknn_input in = {.index = 0, .buf = (void *)rgb, .size = 640*640*3,
                     .type = RKNN_TENSOR_UINT8, .fmt = RKNN_TENSOR_NHWC};
    int rc = rknn_inputs_set(d->ctx, 1, &in);
    if (rc) return rc;
    if ((rc = rknn_run(d->ctx, NULL))) return rc;
    rknn_output out[6] = {0};
    for (unsigned i = 0; i < 6; ++i) {
        unsigned side = 80u >> (i/2), count = side*side*(i%2 ? d->classes : 64u);
        unsigned bytes = count * (floats ? sizeof(float) : 1u);
        out[d->index[i]] = (rknn_output){.index = d->index[i], .want_float = floats,
                             .is_prealloc = 1, .buf = heads, .size = bytes};
        heads += bytes;
    }
    rc = rknn_outputs_get(d->ctx, 6, out, NULL);
    return rc ? rc : rknn_outputs_release(d->ctx, 6, out);
}

int detector_run(struct detector *d, const uint8_t *rgb, float *heads) {
    return run(d, rgb, (uint8_t *)heads, 1);
}

int detector_run_int8(struct detector *d, const uint8_t *rgb, int8_t *heads) {
    return run(d, rgb, (uint8_t *)heads, 0);
}
