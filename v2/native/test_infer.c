/* Host-side binding contract test, linked without a device or vendor runtime. */
#include <assert.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "infer.c"

static unsigned classes;
static int invalid_type;
int rknn_set_core_mask(rknn_context c, rknn_core_mask mask) { (void)c; (void)mask; return 0; }
static int released;
static int destroyed;
int rknn_init(rknn_context *c, void *m, uint32_t n, uint32_t flags, rknn_init_extend *e) {
    (void)m;(void)n;(void)flags;(void)e; *c=1; return 0;
}
int rknn_destroy(rknn_context c) { assert(c==1); ++destroyed; return 0; }
int rknn_query(rknn_context c,rknn_query_cmd q,void *info,uint32_t bytes) {
    (void)c;(void)bytes;
    if (q==RKNN_QUERY_IN_OUT_NUM) {
        *(rknn_input_output_num*)info=(rknn_input_output_num){1,6};
    } else {
        assert(q==RKNN_QUERY_OUTPUT_ATTR);
        rknn_tensor_attr *a=info;
        unsigned slot=5-a->index, side=80>>(slot/2);
        a->type=invalid_type ? RKNN_TENSOR_FLOAT32 : RKNN_TENSOR_INT8;
        a->qnt_type=RKNN_TENSOR_QNT_AFFINE_ASYMMETRIC;
        a->scale=(slot+1)*0.125f;
        a->zp=(int)slot-3;
        a->fmt=RKNN_TENSOR_NCHW; a->n_dims=4;
        a->dims[0]=1; a->dims[1]=slot%2 ? classes : 64; a->dims[2]=a->dims[3]=side;
    }
    return 0;
}
int rknn_inputs_set(rknn_context c,uint32_t n,rknn_input in[]) {
    (void)c; assert(n==1 && in[0].type==RKNN_TENSOR_UINT8 && in[0].fmt==RKNN_TENSOR_NHWC);
    assert(in[0].size==640*640*3 && !in[0].pass_through);
    return 0;
}
int rknn_run(rknn_context c,rknn_run_extend *ext) { (void)c;(void)ext;return 0; }
int rknn_outputs_get(rknn_context c,uint32_t n,rknn_output out[],rknn_output_extend *e) {
    (void)c;(void)e;assert(n==6);
    for (unsigned i=0;i<n;++i) {
        unsigned slot=5-i, side=80>>(slot/2);
        assert(out[i].index==i && out[i].is_prealloc);
        if (!out[i].want_float) {
            assert(out[i].size==side*side*(slot%2 ? classes : 64));
            memset(out[i].buf, slot, out[i].size);
            continue;
        }
        assert(out[i].size==sizeof(float)*side*side*(slot%2 ? classes : 64));
        float *p=out[i].buf;
        for(unsigned j=0;j<out[i].size/sizeof(float);++j) p[j]=(float)slot;
    }
    return 0;
}
int rknn_outputs_release(rknn_context c,uint32_t n,rknn_output out[]) {
    (void)c;(void)out;assert(n==6);++released;return 0;
}
static void check_layout(void) {
    struct detector *d=NULL;
    assert(!detector_open("x",1,&d));
    float *heads=calloc((64+classes)*8400,sizeof(float));
    assert(heads);
    uint8_t input=0;
    assert(!detector_run(d,&input,heads));
    size_t offset=0;
    for(unsigned slot=0;slot<6;++slot) {
        unsigned side=80>>(slot/2);
        assert(heads[offset]==(float)slot);
        offset+=side*side*(slot%2 ? classes : 64);
        assert(heads[offset-1]==(float)slot);
    }
    assert(offset==(64+classes)*8400);
    float scales[6];
    int32_t zeros[6];
    assert(!detector_quantization(d,scales,zeros));
    int8_t *raw=(int8_t *)heads;
    assert(!detector_run_int8(d,&input,raw));
    offset=0;
    for (unsigned slot=0;slot<6;++slot) {
        unsigned side=80>>(slot/2);
        assert(scales[slot]==(slot+1)*0.125f && zeros[slot]==(int)slot-3);
        assert(raw[offset]==(int)slot);
        offset+=side*side*(slot%2 ? classes : 64);
        assert(raw[offset-1]==(int)slot);
    }
    free(heads);detector_close(d);
}
int main(void) {
    classes=3; check_layout();
    classes=2; check_layout();
    invalid_type=1; struct detector *d=NULL;
    assert(detector_open("x",1,&d)!=0 && !d);
    assert(released==4 && destroyed==3);
    return 0;
}
