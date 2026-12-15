// sdcap - capture one Wayland output via wlr-screencopy and emit JPEG or H.264 frames.
//
// Usage: sdcap <output-name> <quality 1-100> <subsampling 0-5> [jpeg|h264]
//
// Control protocol (stdin, one byte per request):
//   'F'  capture the next frame immediately: whole output (JPEG) or an IDR frame (H.264)
//   'D'  wait until the output changes; JPEG encodes only the changed rectangle
//   'Q'  quit
// Every request is answered on stdout with a 32-byte little-endian header
// followed by the encoded bytes:
//   u32 magic 'SDCF', u32 data_len, u32 out_w, u32 out_h,
//   u32 rect_x, u32 rect_y, u32 rect_w, u32 rect_h
// data_len == 0 means the capture failed (the caller may retry).
// H.264 output is one Annex-B access unit per request with a single slice and no
// frame delay; SPS/PPS precede every IDR frame. SDCAP_ENCODER=<ffmpeg encoder>
// overrides the encoder choice (default: h264_nvenc, then libx264).

#define _GNU_SOURCE
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#include <libavcodec/avcodec.h>
#include <libavutil/opt.h>
#include <libswscale/swscale.h>
#include <turbojpeg.h>
#include <wayland-client.h>

#include "wlr-screencopy-unstable-v1-client-protocol.h"

#define SDCF_MAGIC 0x46434453u /* "SDCF" */

#define DRM_FORMAT_XRGB8888 0x34325258u
#define DRM_FORMAT_ARGB8888 0x34325241u
#define DRM_FORMAT_XBGR8888 0x34324258u
#define DRM_FORMAT_ABGR8888 0x34324241u

struct output {
	struct wl_output *wl;
	char *name;
	struct output *next;
};

static struct wl_display *display;
static struct wl_shm *shm;
static struct zwlr_screencopy_manager_v1 *manager;
static uint32_t manager_version;
static struct output *outputs;

static struct {
	struct wl_buffer *wl;
	void *data;
	size_t size;
	uint32_t format, width, height, stride;
} buffer;

static struct {
	bool have_shm, done, ready, failed, y_invert, use_damage;
	uint32_t format, width, height, stride;
	int32_t dx0, dy0, dx1, dy1; /* damage union, exclusive bounds */
	bool have_damage;
} frame_state;

static uint8_t *prev;      /* copy of the last emitted frame, same layout as buffer */
static size_t prev_size;

static tjhandle tj;
static bool debug_timing;

static double now_ms(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec * 1e3 + ts.tv_nsec / 1e6;
}

static int quality = 70;
static int subsamp = TJSAMP_420;
static bool use_h264;

static struct {
	AVCodecContext *ctx;
	AVFrame *frame;
	AVPacket *pkt;
	struct SwsContext *sws;
	int width, height;
	enum AVPixelFormat src_fmt;
	int64_t pts;
	uint8_t *out;
	size_t out_cap;
} enc;

static void die(const char *msg)
{
	fprintf(stderr, "sdcap: %s\n", msg);
	exit(1);
}

/* ---- wl_output (v4 provides the connector name) ---- */

static void output_geometry(void *d, struct wl_output *o, int32_t x, int32_t y, int32_t pw,
			    int32_t ph, int32_t sp, const char *make, const char *model, int32_t t) {}
static void output_mode(void *d, struct wl_output *o, uint32_t f, int32_t w, int32_t h, int32_t r) {}
static void output_done(void *d, struct wl_output *o) {}
static void output_scale(void *d, struct wl_output *o, int32_t f) {}
static void output_name(void *data, struct wl_output *o, const char *name)
{
	struct output *out = data;
	free(out->name);
	out->name = strdup(name);
}
static void output_description(void *d, struct wl_output *o, const char *desc) {}

static const struct wl_output_listener output_listener = {
	.geometry = output_geometry,
	.mode = output_mode,
	.done = output_done,
	.scale = output_scale,
	.name = output_name,
	.description = output_description,
};

/* ---- registry ---- */

static void registry_global(void *data, struct wl_registry *reg, uint32_t id, const char *iface,
			    uint32_t version)
{
	if (strcmp(iface, wl_shm_interface.name) == 0) {
		shm = wl_registry_bind(reg, id, &wl_shm_interface, 1);
	} else if (strcmp(iface, zwlr_screencopy_manager_v1_interface.name) == 0) {
		manager_version = version < 3 ? version : 3;
		manager = wl_registry_bind(reg, id, &zwlr_screencopy_manager_v1_interface,
					   manager_version);
	} else if (strcmp(iface, wl_output_interface.name) == 0) {
		if (version < 4)
			return;
		struct output *out = calloc(1, sizeof(*out));
		out->wl = wl_registry_bind(reg, id, &wl_output_interface, 4);
		wl_output_add_listener(out->wl, &output_listener, out);
		out->next = outputs;
		outputs = out;
	}
}
static void registry_global_remove(void *d, struct wl_registry *r, uint32_t id) {}

static const struct wl_registry_listener registry_listener = {
	.global = registry_global,
	.global_remove = registry_global_remove,
};

/* ---- shm buffer ---- */

static void ensure_buffer(void)
{
	if (buffer.wl && buffer.format == frame_state.format && buffer.width == frame_state.width &&
	    buffer.height == frame_state.height && buffer.stride == frame_state.stride)
		return;
	if (buffer.wl) {
		wl_buffer_destroy(buffer.wl);
		munmap(buffer.data, buffer.size);
		buffer.wl = NULL;
	}
	buffer.format = frame_state.format;
	buffer.width = frame_state.width;
	buffer.height = frame_state.height;
	buffer.stride = frame_state.stride;
	buffer.size = (size_t)buffer.stride * buffer.height;

	int fd = memfd_create("sdcap", MFD_CLOEXEC);
	if (fd < 0 || ftruncate(fd, buffer.size) < 0)
		die("memfd failed");
	buffer.data = mmap(NULL, buffer.size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (buffer.data == MAP_FAILED)
		die("mmap failed");
	struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, buffer.size);
	buffer.wl = wl_shm_pool_create_buffer(pool, 0, buffer.width, buffer.height, buffer.stride,
					      buffer.format);
	wl_shm_pool_destroy(pool);
	close(fd);
}

/* ---- screencopy frame ---- */

static void start_copy(struct zwlr_screencopy_frame_v1 *frame)
{
	if (!frame_state.have_shm) {
		frame_state.failed = true;
		return;
	}
	ensure_buffer();
	if (frame_state.use_damage && manager_version >= 2)
		zwlr_screencopy_frame_v1_copy_with_damage(frame, buffer.wl);
	else
		zwlr_screencopy_frame_v1_copy(frame, buffer.wl);
}

static void frame_buffer(void *data, struct zwlr_screencopy_frame_v1 *frame, uint32_t format,
			 uint32_t width, uint32_t height, uint32_t stride)
{
	frame_state.have_shm = true;
	frame_state.format = format;
	frame_state.width = width;
	frame_state.height = height;
	frame_state.stride = stride;
	if (manager_version < 3)
		start_copy(frame);
}

static void frame_flags(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t flags)
{
	frame_state.y_invert = flags & ZWLR_SCREENCOPY_FRAME_V1_FLAGS_Y_INVERT;
}

static void frame_ready(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t a, uint32_t b,
			uint32_t c)
{
	frame_state.ready = true;
}

static void frame_failed(void *data, struct zwlr_screencopy_frame_v1 *f)
{
	frame_state.failed = true;
}

static void frame_damage(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t x, uint32_t y,
			 uint32_t w, uint32_t h)
{
	int32_t x1 = x + w, y1 = y + h;
	if (!frame_state.have_damage) {
		frame_state.dx0 = x;
		frame_state.dy0 = y;
		frame_state.dx1 = x1;
		frame_state.dy1 = y1;
		frame_state.have_damage = true;
		return;
	}
	if ((int32_t)x < frame_state.dx0) frame_state.dx0 = x;
	if ((int32_t)y < frame_state.dy0) frame_state.dy0 = y;
	if (x1 > frame_state.dx1) frame_state.dx1 = x1;
	if (y1 > frame_state.dy1) frame_state.dy1 = y1;
}

static void frame_linux_dmabuf(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t format,
			       uint32_t w, uint32_t h) {}

static void frame_buffer_done(void *data, struct zwlr_screencopy_frame_v1 *frame)
{
	frame_state.done = true;
	start_copy(frame);
}

static const struct zwlr_screencopy_frame_v1_listener frame_listener = {
	.buffer = frame_buffer,
	.flags = frame_flags,
	.ready = frame_ready,
	.failed = frame_failed,
	.damage = frame_damage,
	.linux_dmabuf = frame_linux_dmabuf,
	.buffer_done = frame_buffer_done,
};

/* ---- output ---- */

static bool write_all(const void *p, size_t n)
{
	const uint8_t *b = p;
	while (n) {
		ssize_t w = write(STDOUT_FILENO, b, n);
		if (w < 0) {
			if (errno == EINTR)
				continue;
			return false;
		}
		b += w;
		n -= w;
	}
	return true;
}

static bool emit(const uint8_t *jpeg, uint32_t len, uint32_t rx, uint32_t ry, uint32_t rw,
		 uint32_t rh)
{
	uint32_t hdr[8] = {SDCF_MAGIC, len, frame_state.width, frame_state.height, rx, ry, rw, rh};
	return write_all(hdr, sizeof(hdr)) && (len == 0 || write_all(jpeg, len));
}

static int pixel_format(uint32_t fmt)
{
	switch (fmt) {
	case WL_SHM_FORMAT_XRGB8888:
	case WL_SHM_FORMAT_ARGB8888:
	case DRM_FORMAT_XRGB8888:
	case DRM_FORMAT_ARGB8888:
		return TJPF_BGRX;
	case DRM_FORMAT_XBGR8888:
	case DRM_FORMAT_ABGR8888:
		return TJPF_RGBX;
	default:
		return -1;
	}
}

/* Shrink [x0,x1)x[y0,y1) (buffer rows) to the pixels that differ from prev.
 * Returns false when nothing changed. */
static bool diff_rect(int32_t *x0, int32_t *y0, int32_t *x1, int32_t *y1)
{
	const uint8_t *cur = buffer.data;
	int32_t top = -1, bottom = -1, left = *x1, right = *x0;
	for (int32_t y = *y0; y < *y1; y++) {
		const uint32_t *a = (const uint32_t *)(cur + (size_t)y * buffer.stride);
		const uint32_t *b = (const uint32_t *)(prev + (size_t)y * buffer.stride);
		if (memcmp(a + *x0, b + *x0, (size_t)(*x1 - *x0) * 4) == 0)
			continue;
		if (top < 0)
			top = y;
		bottom = y;
		int32_t l = *x0, r = *x1 - 1;
		while (l < left && a[l] == b[l])
			l++;
		while (r >= right && a[r] == b[r])
			r--;
		if (l < left)
			left = l;
		if (r + 1 > right)
			right = r + 1;
	}
	if (top < 0)
		return false;
	*x0 = left, *x1 = right, *y0 = top, *y1 = bottom + 1;
	return true;
}

static void remember_frame(void)
{
	if (prev_size != buffer.size) {
		free(prev);
		prev = malloc(buffer.size);
		prev_size = prev ? buffer.size : 0;
	}
	if (prev)
		memcpy(prev, buffer.data, buffer.size);
}

/* ---- H.264 ---- */

static void h264_close(void)
{
	avcodec_free_context(&enc.ctx);
	av_frame_free(&enc.frame);
	av_packet_free(&enc.pkt);
	sws_freeContext(enc.sws);
	enc.sws = NULL;
}

static bool h264_try_open(const char *name, int w, int h, enum AVPixelFormat src_fmt)
{
	const AVCodec *codec = avcodec_find_encoder_by_name(name);
	if (!codec)
		return false;
	AVCodecContext *c = avcodec_alloc_context3(codec);
	bool nvenc = strstr(name, "nvenc") != NULL;
	/* Map JPEG-style quality (1-100) to a constant quantiser (40..15). */
	int qp = 40 - quality / 4;

	c->width = w;
	c->height = h;
	c->time_base = (AVRational){1, 1000};
	c->framerate = (AVRational){60, 1};
	c->gop_size = 100000; /* IDR frames only when requested */
	c->max_b_frames = 0;
	c->thread_count = 1;  /* the viewer decodes only the first slice of each frame */
	c->pix_fmt = nvenc ? src_fmt : AV_PIX_FMT_YUV420P;
	if (nvenc) {
		av_opt_set(c->priv_data, "preset", "p1", 0);
		av_opt_set(c->priv_data, "tune", "ull", 0);
		av_opt_set_int(c->priv_data, "zerolatency", 1, 0);
		av_opt_set_int(c->priv_data, "delay", 0, 0);
		av_opt_set(c->priv_data, "rc", "constqp", 0);
		av_opt_set_int(c->priv_data, "qp", qp, 0);
	} else {
		av_opt_set(c->priv_data, "preset", "ultrafast", 0);
		av_opt_set(c->priv_data, "tune", "zerolatency", 0);
		av_opt_set(c->priv_data, "x264-params", "sliced-threads=0:rc-lookahead=0:sync-lookahead=0", 0);
		av_opt_set_double(c->priv_data, "crf", qp, 0);
	}
	av_opt_set_int(c->priv_data, "forced-idr", 1, 0);

	if (avcodec_open2(c, codec, NULL) < 0) {
		avcodec_free_context(&c);
		return false;
	}
	enc.ctx = c;
	enc.frame = av_frame_alloc();
	enc.frame->format = c->pix_fmt;
	enc.frame->width = w;
	enc.frame->height = h;
	if (av_frame_get_buffer(enc.frame, 0) < 0)
		die("av_frame_get_buffer failed");
	enc.pkt = av_packet_alloc();
	if (!nvenc) {
		enc.sws = sws_getContext(w, h, src_fmt, w, h, AV_PIX_FMT_YUV420P, SWS_POINT, NULL, NULL,
					 NULL);
		if (!enc.sws)
			die("sws_getContext failed");
	}
	enc.width = w;
	enc.height = h;
	enc.src_fmt = src_fmt;
	fprintf(stderr, "sdcap: H.264 encoder %s %dx%d qp %d\n", name, w, h, qp);
	return true;
}

static bool h264_open(int w, int h, enum AVPixelFormat src_fmt)
{
	h264_close();
	const char *forced = getenv("SDCAP_ENCODER");
	if (forced)
		return h264_try_open(forced, w, h, src_fmt);
	return h264_try_open("h264_nvenc", w, h, src_fmt) ||
	       h264_try_open("libx264", w, h, src_fmt);
}

/* Encode the current shm buffer; returns the encoded size in enc.out (0 on error). */
static size_t h264_encode(bool idr)
{
	int W = frame_state.width & ~1, H = frame_state.height & ~1; /* 4:2:0 needs even sizes */
	enum AVPixelFormat src_fmt =
		pixel_format(frame_state.format) == TJPF_RGBX ? AV_PIX_FMT_RGB0 : AV_PIX_FMT_BGR0;
	if (!enc.ctx || enc.width != W || enc.height != H || enc.src_fmt != src_fmt) {
		if (!h264_open(W, H, src_fmt))
			return 0;
		idr = true;
	}
	if (av_frame_make_writable(enc.frame) < 0)
		return 0;

	/* Point at the top row; a negative stride walks a bottom-up buffer. */
	const uint8_t *top = buffer.data;
	int stride = buffer.stride;
	if (frame_state.y_invert) {
		top += (size_t)(frame_state.height - 1) * buffer.stride;
		stride = -stride;
	}
	if (enc.sws) {
		const uint8_t *src[1] = {top};
		int src_stride[1] = {stride};
		sws_scale(enc.sws, src, src_stride, 0, H, enc.frame->data, enc.frame->linesize);
	} else {
		for (int y = 0; y < H; y++)
			memcpy(enc.frame->data[0] + (size_t)y * enc.frame->linesize[0],
			       top + (ptrdiff_t)y * stride, (size_t)W * 4);
	}

	enc.frame->pts = enc.pts++;
	enc.frame->pict_type = idr ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
	if (idr)
		enc.frame->flags |= AV_FRAME_FLAG_KEY;
	else
		enc.frame->flags &= ~AV_FRAME_FLAG_KEY;
	if (avcodec_send_frame(enc.ctx, enc.frame) < 0)
		return 0;

	size_t len = 0;
	while (avcodec_receive_packet(enc.ctx, enc.pkt) == 0) {
		if (len + enc.pkt->size > enc.out_cap) {
			enc.out_cap = (len + enc.pkt->size) * 2;
			enc.out = realloc(enc.out, enc.out_cap);
			if (!enc.out)
				die("out of memory");
		}
		memcpy(enc.out + len, enc.pkt->data, enc.pkt->size);
		len += enc.pkt->size;
		av_packet_unref(enc.pkt);
	}
	return len;
}

static bool capture(struct wl_output *out, bool use_damage)
{
	double t_start = now_ms();
	int skipped = 0;
again:
	memset(&frame_state, 0, sizeof(frame_state));
	frame_state.use_damage = use_damage;

	struct zwlr_screencopy_frame_v1 *frame =
		zwlr_screencopy_manager_v1_capture_output(manager, 1, out);
	zwlr_screencopy_frame_v1_add_listener(frame, &frame_listener, NULL);

	while (!frame_state.ready && !frame_state.failed) {
		if (wl_display_dispatch(display) < 0)
			die("wayland connection lost");
	}
	zwlr_screencopy_frame_v1_destroy(frame);

	if (frame_state.failed)
		return emit(NULL, 0, 0, 0, 0, 0);

	int pf = pixel_format(frame_state.format);
	if (pf < 0) {
		fprintf(stderr, "sdcap: unsupported shm format 0x%08x\n", frame_state.format);
		return emit(NULL, 0, 0, 0, 0, 0);
	}

	int32_t W = frame_state.width, H = frame_state.height;
	/* Rectangle in buffer coordinates (rows as stored in memory). */
	int32_t x0 = 0, y0 = 0, x1 = W, y1 = H;
	bool comparable = prev && prev_size == buffer.size;
	if (use_damage && comparable) {
		if (frame_state.have_damage) {
			x0 = frame_state.dx0 < 0 ? 0 : frame_state.dx0;
			y0 = frame_state.dy0 < 0 ? 0 : frame_state.dy0;
			x1 = frame_state.dx1 > W ? W : frame_state.dx1;
			y1 = frame_state.dy1 > H ? H : frame_state.dy1;
			if (x1 <= x0 || y1 <= y0)
				x0 = 0, y0 = 0, x1 = W, y1 = H;
		}
		/* Compositors often report the whole output as damaged; find what
		 * really changed and skip identical frames entirely. */
		if (!diff_rect(&x0, &y0, &x1, &y1)) {
			skipped++;
			goto again;
		}
	}
	remember_frame();
	if (use_h264) {
		double t_captured = now_ms();
		size_t len = h264_encode(!use_damage);
		if (debug_timing)
			fprintf(stderr, "sdcap: capture+diff %.1f ms (%d identical skipped), h264 %.1f ms, %zu bytes%s\n",
				t_captured - t_start, skipped, now_ms() - t_captured, len,
				use_damage ? "" : " (IDR)");
		if (!len && !enc.ctx)
			die("no usable H.264 encoder");
		return emit(enc.out, len, 0, 0, frame_state.width & ~1, frame_state.height & ~1);
	}
	/* Damage/diff work in buffer rows; convert to screen rows. */
	if (frame_state.y_invert) {
		int32_t t = H - y1;
		y1 = H - y0;
		y0 = t;
	}
	/* The viewer uploads each JPEG into its texture with glTexSubImage2D from an
	 * RGB565 bitmap (2 bytes/pixel) without changing GL_UNPACK_ALIGNMENT (4), so
	 * odd widths shear the picture. Snap to the 16x16 JPEG MCU grid, which keeps
	 * widths even and chroma blocks aligned. */
	x0 &= ~15;
	y0 &= ~15;
	x1 = (x1 + 15) & ~15;
	y1 = (y1 + 15) & ~15;
	if (x1 > W)
		x1 = W;
	if (y1 > H)
		y1 = H;
	if ((x1 - x0) & 1) {
		if (x0 > 0)
			x0--;
		else if (x1 < W)
			x1++;
	}
	int32_t rw = x1 - x0, rh = y1 - y0;

	// Locate the top-left of the rectangle inside the buffer.
	int flags = TJFLAG_FASTDCT;
	const uint8_t *src;
	if (frame_state.y_invert) {
		src = (const uint8_t *)buffer.data + (size_t)(H - y1) * buffer.stride + x0 * 4;
		flags |= TJFLAG_BOTTOMUP;
	} else {
		src = (const uint8_t *)buffer.data + (size_t)y0 * buffer.stride + x0 * 4;
	}

	double t_captured = now_ms();
	unsigned char *jpeg = NULL;
	unsigned long jpeg_len = 0;
	if (tjCompress2(tj, src, rw, buffer.stride, rh, pf, &jpeg, &jpeg_len, subsamp, quality,
			flags) != 0) {
		fprintf(stderr, "sdcap: tjCompress2: %s\n", tjGetErrorStr2(tj));
		return emit(NULL, 0, 0, 0, 0, 0);
	}
	if (debug_timing)
		fprintf(stderr, "sdcap: capture+diff %.1f ms (%d identical skipped), encode %.1f ms, %dx%d, %lu bytes\n",
			t_captured - t_start, skipped, now_ms() - t_captured, rw, rh, jpeg_len);
	bool ok = emit(jpeg, jpeg_len, x0, y0, rw, rh);
	tjFree(jpeg);
	return ok;
}

int main(int argc, char **argv)
{
	if (argc < 2) {
		fprintf(stderr, "usage: %s <output-name> [quality] [subsampling] [jpeg|h264]\n", argv[0]);
		return 2;
	}
	const char *want = argv[1];
	if (argc > 2)
		quality = atoi(argv[2]);
	if (argc > 3)
		subsamp = atoi(argv[3]);
	if (quality < 1 || quality > 100)
		quality = 70;
	if (subsamp < 0 || subsamp >= TJ_NUMSAMP)
		subsamp = TJSAMP_420;
	use_h264 = argc > 4 && strcmp(argv[4], "h264") == 0;

	display = wl_display_connect(NULL);
	if (!display)
		die("cannot connect to Wayland display");
	struct wl_registry *reg = wl_display_get_registry(display);
	wl_registry_add_listener(reg, &registry_listener, NULL);
	wl_display_roundtrip(display);
	wl_display_roundtrip(display); /* collect wl_output names */

	if (!shm)
		die("compositor has no wl_shm");
	if (!manager)
		die("compositor does not support wlr-screencopy");

	struct wl_output *target = NULL;
	for (struct output *o = outputs; o; o = o->next)
		if (o->name && strcmp(o->name, want) == 0)
			target = o->wl;
	if (!target) {
		fprintf(stderr, "sdcap: output '%s' not found; available:", want);
		for (struct output *o = outputs; o; o = o->next)
			fprintf(stderr, " %s", o->name ? o->name : "?");
		fprintf(stderr, "\n");
		return 1;
	}

	debug_timing = getenv("SDCAP_DEBUG") != NULL;
	tj = tjInitCompress();
	if (!tj)
		die("tjInitCompress failed");

	for (;;) {
		char cmd;
		ssize_t r = read(STDIN_FILENO, &cmd, 1);
		if (r == 0 || (r < 0 && errno != EINTR))
			break;
		if (r < 0)
			continue;
		if (cmd == 'Q')
			break;
		if (cmd != 'F' && cmd != 'D')
			continue;
		if (!capture(target, cmd == 'D'))
			break;
	}
	tjDestroy(tj);
	h264_close();
	wl_display_disconnect(display);
	return 0;
}
