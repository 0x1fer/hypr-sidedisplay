// sdcap - capture one Wayland output via wlr-screencopy and emit JPEG or H.264 frames.
//
// Usage: sdcap <output-name> <quality 1-100> <subsampling 0-5> [jpeg|h264] [parts 1|4]
//
// Control protocol (stdin, one byte per request):
//   'F'  capture the next frame immediately: whole output (JPEG) or an IDR frame (H.264)
//   'D'  wait until the output changes; JPEG encodes only the changed rectangle
//   'Q'  quit
// A level byte is not a request and is not answered. It limits the size of the H.264 frames
// encoded after it is read, and is ignored with JPEG:
//   '0'        no limit: constant quantiser (the initial level)
//   '1'..'6'   frame budget of 208, 125, 80, 50, 30 or 20 KiB
// A change between two limits makes NVENC emit an IDR frame; any other change reopens the
// encoder, which does the same. While a limit keeps the last frame coarse and no damage
// arrives for 50 ms, 'D' is answered with that frame encoded again, to sharpen it (at most
// 40 times in a row).
// Every request is answered on stdout with a 32-byte little-endian header
// followed by the encoded bytes:
//   u32 magic 'SDCF', u32 data_len, u32 out_w, u32 out_h,
//   u32 rect_x, u32 rect_y, u32 rect_w, u32 rect_h
// data_len == 0 means the capture failed (the caller may retry).
// With parts 4 (default 1) a large JPEG rectangle is answered with exactly 4
// horizontal stripes, top to bottom, each a header and a JPEG of its own rectangle.
// The magic is 'SDCM' (more follows) on all of them but the last, which has 'SDCF'.
// H.264 output is one Annex-B access unit per request with a single slice and no
// frame delay; SPS/PPS precede every IDR frame. SDCAP_ENCODER=<ffmpeg encoder>
// overrides the encoder choice (default: h264_nvenc, then libx264).

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include <libavcodec/avcodec.h>
#include <libavutil/avutil.h>
#include <libavutil/buffer.h>
#include <libavutil/intreadwrite.h>
#include <libavutil/opt.h>
#include <libswscale/swscale.h>
#include <turbojpeg.h>
#include <wayland-client.h>

#include "wlr-screencopy-unstable-v1-client-protocol.h"

#define SDCF_MAGIC 0x46434453u /* "SDCF" */
#define SDCM_MAGIC 0x4D434453u /* "SDCM" */

#define MAX_PARTS 4                    /* a split frame has exactly this many */
#define STRIPE_MIN_PIXELS (128 * 1024) /* smaller rectangles are not split */
#define STRIPE_MIN_ROWS 32

#define DRM_FORMAT_XRGB8888 0x34325258u
#define DRM_FORMAT_ARGB8888 0x34325241u
#define DRM_FORMAT_XBGR8888 0x34324258u
#define DRM_FORMAT_ABGR8888 0x34324241u
#define CAPTURE_IDLE_MS 100
#define CAPTURE_RETRY_MS 50
#define QUIT_GRACE_MS 100

#define H264_FPS 60          /* declared to the encoder: the bitrate is a budget per frame */
#define MAX_LEVEL 6
#define REFINE_DELAY_MS 50   /* without damage before the last frame is encoded again */
#define REFINE_QP_MARGIN 3   /* a frame this close to the target quantiser is sharp */
#define REFINE_MAX 40        /* in a row */

/* H.264 frame budgets in KiB; level 0 has none. */
static const int level_kib[MAX_LEVEL + 1] = {0, 208, 125, 80, 50, 30, 20};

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

struct rect {
	int32_t x0, y0, x1, y1;
};

struct buffer {
	struct wl_buffer *wl;
	uint8_t *data;
	size_t size;
	uint32_t format, width, height, stride;
	bool y_invert;
	struct rect damage; /* union in buffer rows, exclusive bounds */
	/* Guarded by capture_lock. The encoder may still hold a reference to a frame
	 * when the same buffer is encoded again, so those are counted. */
	bool busy;
	int codec_refs;
};

/* One slot each for the compositor, newest frame, encoder and last emission. */
static struct buffer buffers[4];
static pthread_mutex_t capture_lock = PTHREAD_MUTEX_INITIALIZER;
static int capture_wake, main_wake;
static struct {
	struct buffer *latest;
	bool stop, pending, failed;
	uint32_t failed_width, failed_height;
	uint64_t generation; /* a new generation starts with a plain copy */
	double active_until;
} capture;

static struct {
	struct buffer *slot;
	bool have_shm, ready, failed, y_invert, use_damage, have_damage;
	uint32_t format, width, height, stride;
	struct rect damage;
} frame_state;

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
static int jpeg_parts = 1;
static int level; /* H.264 frame size limit asked for on stdin */

struct stripe {
	const uint8_t *src;
	int width, height, pitch, format, flags;
	unsigned char *jpeg;
	unsigned long len;
	bool ok;
};

/* Persistent compressors for the stripes after the first, which the request thread
 * takes itself. The request thread fills and reads stripe[] only while pending == 0;
 * during a job each thread touches only its own stripe. The other job fields are
 * guarded by lock. */
static struct {
	pthread_mutex_t lock;
	pthread_cond_t work, done;
	pthread_t threads[MAX_PARTS - 1];
	tjhandle tj[MAX_PARTS - 1];
	int workers;
	uint64_t job;
	int stripes, pending;
	bool stop;
	struct stripe stripe[MAX_PARTS];
} pool = {
	.lock = PTHREAD_MUTEX_INITIALIZER,
	.work = PTHREAD_COND_INITIALIZER,
	.done = PTHREAD_COND_INITIALIZER,
};

static struct {
	AVCodecContext *ctx;
	AVFrame *frame;
	AVPacket *pkt;
	struct SwsContext *sws;
	int width, height;
	enum AVPixelFormat src_fmt;
	int64_t pts;
	bool nvenc;
	int level; /* the context is set up for this one */
	int qp;    /* average quantiser of the last frame, -1 if unknown */
	uint8_t *out;
	size_t out_cap;
} enc;

static void die(const char *msg)
{
	fprintf(stderr, "sdcap: %s\n", msg);
	exit(1);
}

static void wake(int fd)
{
	int ret;
	do {
		ret = eventfd_write(fd, 1);
	} while (ret < 0 && errno == EINTR);
	if (ret < 0 && errno != EAGAIN)
		die("eventfd write failed");
}

static void clear_wake(int fd)
{
	eventfd_t value;
	int ret;
	do {
		ret = eventfd_read(fd, &value);
	} while (ret < 0 && errno == EINTR);
	if (ret < 0 && errno != EAGAIN)
		die("eventfd read failed");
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

static int pixel_format(uint32_t fmt);

static void destroy_buffer(struct buffer *buffer)
{
	if (!buffer->wl)
		return;
	wl_buffer_destroy(buffer->wl);
	munmap(buffer->data, buffer->size);
	buffer->wl = NULL;
	buffer->data = NULL;
}

static void ensure_buffer(struct buffer *buffer)
{
	if (buffer->wl && buffer->format == frame_state.format && buffer->width == frame_state.width &&
	    buffer->height == frame_state.height && buffer->stride == frame_state.stride)
		return;
	destroy_buffer(buffer);
	buffer->format = frame_state.format;
	buffer->width = frame_state.width;
	buffer->height = frame_state.height;
	buffer->stride = frame_state.stride;
	buffer->size = (size_t)buffer->stride * buffer->height;

	int fd = memfd_create("sdcap", MFD_CLOEXEC);
	if (fd < 0 || ftruncate(fd, buffer->size) < 0)
		die("memfd failed");
	buffer->data = mmap(NULL, buffer->size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (buffer->data == MAP_FAILED)
		die("mmap failed");
	struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, buffer->size);
	buffer->wl = wl_shm_pool_create_buffer(pool, 0, buffer->width, buffer->height, buffer->stride,
					      buffer->format);
	wl_shm_pool_destroy(pool);
	close(fd);
}

static bool same_layout(const struct buffer *a, const struct buffer *b)
{
	return a->format == b->format && a->width == b->width && a->height == b->height &&
	       a->stride == b->stride && a->y_invert == b->y_invert;
}

static struct rect full_rect(const struct buffer *buffer)
{
	return (struct rect){0, 0, buffer->width, buffer->height};
}

static void union_rect(struct rect *a, const struct rect *b)
{
	if (b->x0 < a->x0) a->x0 = b->x0;
	if (b->y0 < a->y0) a->y0 = b->y0;
	if (b->x1 > a->x1) a->x1 = b->x1;
	if (b->y1 > a->y1) a->y1 = b->y1;
}

/* ---- screencopy frame ---- */

static void start_copy(struct zwlr_screencopy_frame_v1 *frame)
{
	if (!frame_state.have_shm) {
		frame_state.failed = true;
		return;
	}
	if (pixel_format(frame_state.format) < 0) {
		fprintf(stderr, "sdcap: unsupported shm format 0x%08x\n", frame_state.format);
		frame_state.failed = true;
		return;
	}
	if (!frame_state.width || !frame_state.height || frame_state.stride % 4 ||
	    (uint64_t)frame_state.width * 4 > frame_state.stride ||
	    (uint64_t)frame_state.stride * frame_state.height > INT32_MAX) {
		frame_state.failed = true;
		return;
	}
	ensure_buffer(frame_state.slot);
	if (frame_state.use_damage && manager_version >= 2)
		zwlr_screencopy_frame_v1_copy_with_damage(frame, frame_state.slot->wl);
	else
		zwlr_screencopy_frame_v1_copy(frame, frame_state.slot->wl);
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
	uint32_t width = frame_state.width, height = frame_state.height;
	if (x >= width || y >= height || !w || !h)
		return;
	struct rect r = {x, y, x + (w > width - x ? width - x : w),
			      y + (h > height - y ? height - y : h)};
	if (frame_state.have_damage)
		union_rect(&frame_state.damage, &r);
	else
		frame_state.damage = r;
	frame_state.have_damage = true;
}

static void frame_linux_dmabuf(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t format,
			       uint32_t w, uint32_t h) {}

static void frame_buffer_done(void *data, struct zwlr_screencopy_frame_v1 *frame)
{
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

/* ---- capture thread ---- */

/* Only this thread dispatches Wayland. The wake fd interrupts a damage wait
 * when the client requests a fresh snapshot or shuts down. */
static void dispatch_wayland(int timeout)
{
	if (wl_display_prepare_read(display) < 0) {
		if (wl_display_dispatch_pending(display) < 0)
			die("wayland connection lost");
		return;
	}
	struct pollfd fds[] = {
		{.fd = wl_display_get_fd(display), .events = POLLIN},
		{.fd = capture_wake, .events = POLLIN},
	};
	if (wl_display_flush(display) < 0) {
		if (errno != EAGAIN)
			die("wayland connection lost");
		fds[0].events |= POLLOUT;
	}
	int ret = poll(fds, 2, timeout);
	if (ret > 0 && (fds[0].revents & POLLIN)) {
		if (wl_display_read_events(display) < 0 || wl_display_dispatch_pending(display) < 0)
			die("wayland connection lost");
	} else {
		wl_display_cancel_read(display);
		if (ret < 0 && errno != EINTR)
			die("capture poll failed");
		if (ret > 0 && (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL)))
			die("wayland connection lost");
	}
	if (ret > 0 && (fds[1].revents & POLLIN))
		clear_wake(capture_wake);
}

static void sync_done(void *data, struct wl_callback *cb, uint32_t serial)
{
	(void)cb;
	(void)serial;
	*(bool *)data = true;
}

static bool sync_wayland(void)
{
	static const struct wl_callback_listener listener = {.done = sync_done};
	struct wl_callback *cb = wl_display_sync(display);
	bool done = false, stop;
	wl_callback_add_listener(cb, &listener, &done);
	for (;;) {
		pthread_mutex_lock(&capture_lock);
		stop = capture.stop;
		pthread_mutex_unlock(&capture_lock);
		if (done || stop)
			break;
		dispatch_wayland(-1);
	}
	wl_callback_destroy(cb);
	return !stop;
}

/* Called with capture_lock held. Zero means idle, minus one means a request
 * is outstanding and may wait indefinitely for a change. */
static int capture_timeout(void)
{
	if (capture.pending)
		return -1;
	double left = capture.active_until - now_ms();
	return left > 0 ? (int)left + 1 : 0;
}

static void drop_latest(void)
{
	if (capture.latest) {
		capture.latest->busy = false;
		capture.latest = NULL;
	}
}

static void publish_frame(struct buffer *slot)
{
	slot->y_invert = frame_state.y_invert;
	slot->damage = frame_state.have_damage ? frame_state.damage : full_rect(slot);
	/* Damage is relative to the compositor's preceding capture. Include
	 * every frame that was replaced before the encoder could take it. */
	if (capture.latest) {
		if (same_layout(slot, capture.latest))
			union_rect(&slot->damage, &capture.latest->damage);
		else
			slot->damage = full_rect(slot);
		drop_latest();
	}
	capture.latest = slot;
}

static void capture_frames(struct wl_output *out)
{
	bool snapshot = true;
	uint64_t last_generation = 0;
	double retry_at = 0;
	for (;;) {
		struct buffer *slot = NULL;
		pthread_mutex_lock(&capture_lock);
		bool stop = capture.stop;
		int timeout = capture_timeout();
		uint64_t generation = capture.generation;
		double retry = retry_at - now_ms();
		if (!timeout) {
			drop_latest();
			timeout = -1;
		} else if (retry > 0) {
			int delay = (int)retry + 1;
			if (timeout < 0 || delay < timeout)
				timeout = delay;
		} else {
			for (size_t i = 0; i < sizeof(buffers) / sizeof(buffers[0]); i++) {
				if (!buffers[i].busy && !buffers[i].codec_refs) {
					slot = &buffers[i];
					slot->busy = true;
					break;
				}
			}
		}
		pthread_mutex_unlock(&capture_lock);
		if (stop)
			return;
		if (!slot) {
			dispatch_wayland(timeout);
			continue;
		}

		memset(&frame_state, 0, sizeof(frame_state));
		frame_state.slot = slot;
		frame_state.use_damage = !snapshot && generation == last_generation;
		struct zwlr_screencopy_frame_v1 *frame =
			zwlr_screencopy_manager_v1_capture_output(manager, 1, out);
		zwlr_screencopy_frame_v1_add_listener(frame, &frame_listener, NULL);
		while (!frame_state.ready && !frame_state.failed) {
			pthread_mutex_lock(&capture_lock);
			timeout = capture_timeout();
			bool cancel = capture.stop || capture.generation != generation || !timeout;
			pthread_mutex_unlock(&capture_lock);
			if (cancel)
				break;
			dispatch_wayland(timeout);
		}
		zwlr_screencopy_frame_v1_destroy(frame);
		snapshot = !frame_state.ready;
		last_generation = generation;
		/* An interrupted copy never signalled that it was safe to read.
		 * Use a different backing store if this slot is needed again. */
		if (snapshot && !frame_state.failed)
			destroy_buffer(slot);

		pthread_mutex_lock(&capture_lock);
		bool current = !capture.stop && capture.generation == generation && capture_timeout();
		bool notify = false;
		if (current && frame_state.ready) {
			notify = capture.pending && !capture.latest;
			publish_frame(slot);
		} else {
			slot->busy = false;
			if (current && frame_state.failed) {
				drop_latest();
				capture.failed = true;
				capture.failed_width = frame_state.width;
				capture.failed_height = frame_state.height;
				retry_at = now_ms() + CAPTURE_RETRY_MS;
				notify = capture.pending;
			}
		}
		pthread_mutex_unlock(&capture_lock);
		if (notify)
			wake(main_wake);
	}
}

static void *capture_thread(void *data)
{
	const char *want = data;
	display = wl_display_connect(NULL);
	if (!display)
		die("cannot connect to Wayland display");
	struct wl_registry *reg = wl_display_get_registry(display);
	wl_registry_add_listener(reg, &registry_listener, NULL);
	if (sync_wayland() && sync_wayland()) { /* collect wl_output names */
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
			exit(1);
		}
		capture_frames(target);
	}

	for (size_t i = 0; i < sizeof(buffers) / sizeof(buffers[0]); i++)
		if (buffers[i].wl)
			wl_buffer_destroy(buffers[i].wl);
	while (outputs) {
		struct output *out = outputs;
		outputs = out->next;
		wl_output_destroy(out->wl);
		free(out->name);
		free(out);
	}
	if (manager)
		zwlr_screencopy_manager_v1_destroy(manager);
	if (shm)
		wl_shm_destroy(shm);
	wl_registry_destroy(reg);
	wl_display_disconnect(display);
	return NULL;
}

/* ---- output ---- */

static bool poll_commands(int fd, short events, bool wait, double until);

static bool write_all(const void *p, size_t n)
{
	const uint8_t *b = p;
	while (n) {
		ssize_t w = write(STDOUT_FILENO, b, n);
		if (w < 0) {
			if (errno == EINTR)
				continue;
			if (errno == EAGAIN && poll_commands(STDOUT_FILENO, POLLOUT, true, 0))
				continue;
			return false;
		}
		b += w;
		n -= w;
	}
	return true;
}

static bool emit_part(uint32_t magic, const uint8_t *data, uint32_t len, uint32_t width,
		      uint32_t height, uint32_t rx, uint32_t ry, uint32_t rw, uint32_t rh)
{
	uint32_t hdr[8] = {magic, len, width, height, rx, ry, rw, rh};
	return write_all(hdr, sizeof(hdr)) && (len == 0 || write_all(data, len));
}

static bool emit(const uint8_t *data, uint32_t len, uint32_t width, uint32_t height,
		 uint32_t rx, uint32_t ry, uint32_t rw, uint32_t rh)
{
	return emit_part(SDCF_MAGIC, data, len, width, height, rx, ry, rw, rh);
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

/* JPEG needs tight bounds. H.264 can stop at the first different row. */
static bool diff_rect(const struct buffer *buffer, const struct buffer *prev, struct rect *r)
{
	int32_t top = -1, bottom = -1, left = r->x1, right = r->x0;
	for (int32_t y = r->y0; y < r->y1; y++) {
		const uint32_t *a = (const uint32_t *)(buffer->data + (size_t)y * buffer->stride);
		const uint32_t *b = (const uint32_t *)(prev->data + (size_t)y * prev->stride);
		if (memcmp(a + r->x0, b + r->x0, (size_t)(r->x1 - r->x0) * 4) == 0)
			continue;
		if (use_h264)
			return true;
		if (top < 0)
			top = y;
		bottom = y;
		int32_t l = r->x0, last = r->x1 - 1;
		while (l < left && a[l] == b[l])
			l++;
		while (last >= right && a[last] == b[last])
			last--;
		if (l < left)
			left = l;
		if (last + 1 > right)
			right = last + 1;
	}
	if (top < 0)
		return false;
	*r = (struct rect){left, top, right, bottom + 1};
	return true;
}

/* ---- JPEG stripes ---- */

/* Split a w x h rectangle into parts (1 or MAX_PARTS) horizontal stripes of about equal
 * height, or leave it whole if it is too small; the viewer stays in step with no other
 * number. Stripe i covers its rows edge[i] to edge[i + 1]. Inner edges are multiples of
 * 16 and every stripe of a split has at least STRIPE_MIN_ROWS rows.
 * Returns the number of stripes, 1 or MAX_PARTS. */
static int split_stripes(int32_t w, int32_t h, int parts, int32_t edge[MAX_PARTS + 1])
{
	int n = parts;
	if (h < n * STRIPE_MIN_ROWS || (int64_t)w * h < STRIPE_MIN_PIXELS)
		n = 1;
	int32_t blocks = (h + 15) / 16;
	for (int i = 0; i < n; i++)
		edge[i] = blocks * i / n * 16;
	edge[n] = h;
	return n;
}

static void compress_stripe(tjhandle handle, struct stripe *s)
{
	s->jpeg = NULL;
	s->len = 0;
	s->ok = tjCompress2(handle, s->src, s->width, s->pitch, s->height, s->format, &s->jpeg,
			    &s->len, subsamp, quality, s->flags) == 0;
	if (!s->ok)
		fprintf(stderr, "sdcap: tjCompress2: %s\n", tjGetErrorStr2(handle));
}

/* Worker number i (from 1) compresses stripe i of every job that has one. */
static void *stripe_worker(void *data)
{
	int i = (int)(intptr_t)data;
	uint64_t seen = 0;
	pthread_mutex_lock(&pool.lock);
	for (;;) {
		while (!pool.stop && pool.job == seen)
			pthread_cond_wait(&pool.work, &pool.lock);
		if (pool.stop)
			break;
		seen = pool.job;
		if (i >= pool.stripes)
			continue;
		pthread_mutex_unlock(&pool.lock);
		compress_stripe(pool.tj[i - 1], &pool.stripe[i]);
		pthread_mutex_lock(&pool.lock);
		if (--pool.pending == 0)
			pthread_cond_signal(&pool.done);
	}
	pthread_mutex_unlock(&pool.lock);
	return NULL;
}

static void start_stripe_workers(int count)
{
	for (int i = 0; i < count; i++) {
		pool.tj[i] = tjInitCompress();
		if (!pool.tj[i])
			die("tjInitCompress failed");
		if (pthread_create(&pool.threads[i], NULL, stripe_worker, (void *)(intptr_t)(i + 1)) != 0)
			die("pthread_create failed");
		pool.workers++;
	}
}

static void stop_stripe_workers(void)
{
	pthread_mutex_lock(&pool.lock);
	pool.stop = true;
	pthread_cond_broadcast(&pool.work);
	pthread_mutex_unlock(&pool.lock);
	for (int i = 0; i < pool.workers; i++) {
		pthread_join(pool.threads[i], NULL);
		tjDestroy(pool.tj[i]);
	}
}

/* Compress the first n of pool.stripe[] in parallel; returns when all are done. */
static void compress_stripes(int n)
{
	if (n > 1) {
		pthread_mutex_lock(&pool.lock);
		pool.stripes = n;
		pool.pending = n - 1;
		pool.job++;
		pthread_cond_broadcast(&pool.work);
		pthread_mutex_unlock(&pool.lock);
	}
	compress_stripe(tj, &pool.stripe[0]);
	if (n > 1) {
		pthread_mutex_lock(&pool.lock);
		while (pool.pending)
			pthread_cond_wait(&pool.done, &pool.lock);
		pthread_mutex_unlock(&pool.lock);
	}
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

/* Map JPEG-style quality (1-100) to a quantiser (40..15). */
static int target_qp(void)
{
	return 40 - quality / 4;
}

/* One frame may take the budget of level (not 0), at H264_FPS frames a second. */
static void h264_set_rate(AVCodecContext *c, bool nvenc, int level)
{
	int frame_bits = level_kib[level] * 1024 * 8;
	c->rc_max_rate = (int64_t)frame_bits * H264_FPS;
	c->rc_buffer_size = frame_bits;
	/* libx264 stays with crf, capped by the two above. */
	if (nvenc)
		c->bit_rate = c->rc_max_rate;
}

static bool h264_try_open(const char *name, int w, int h, enum AVPixelFormat src_fmt)
{
	const AVCodec *codec = avcodec_find_encoder_by_name(name);
	if (!codec)
		return false;
	AVCodecContext *c = avcodec_alloc_context3(codec);
	bool nvenc = strstr(name, "nvenc") != NULL;
	int qp = target_qp();

	c->width = w;
	c->height = h;
	c->time_base = (AVRational){1, 1000};
	c->framerate = (AVRational){H264_FPS, 1};
	c->gop_size = 100000; /* IDR frames only when requested */
	c->max_b_frames = 0;
	c->thread_count = 1;  /* the viewer decodes only the first slice of each frame */
	c->pix_fmt = nvenc ? src_fmt : AV_PIX_FMT_YUV420P;
	if (nvenc) {
		av_opt_set(c->priv_data, "preset", "p1", 0);
		av_opt_set(c->priv_data, "tune", "ull", 0);
		av_opt_set_int(c->priv_data, "zerolatency", 1, 0);
		av_opt_set_int(c->priv_data, "delay", 0, 0);
		if (level) {
			/* Keeps to the budget. CBR pads small frames up to it, and
			 * vbr with cq overshoots it. */
			av_opt_set(c->priv_data, "rc", "vbr", 0);
			av_opt_set_int(c->priv_data, "qmin", qp, 0);
			av_opt_set_int(c->priv_data, "qmax", 51, 0);
		} else {
			av_opt_set(c->priv_data, "rc", "constqp", 0);
			av_opt_set_int(c->priv_data, "qp", qp, 0);
		}
	} else {
		av_opt_set(c->priv_data, "preset", "ultrafast", 0);
		av_opt_set(c->priv_data, "tune", "zerolatency", 0);
		av_opt_set(c->priv_data, "x264-params", "sliced-threads=0:rc-lookahead=0:sync-lookahead=0", 0);
		av_opt_set_double(c->priv_data, "crf", qp, 0);
	}
	av_opt_set_int(c->priv_data, "forced-idr", 1, 0);
	if (level)
		h264_set_rate(c, nvenc, level);

	if (avcodec_open2(c, codec, NULL) < 0) {
		avcodec_free_context(&c);
		return false;
	}
	enc.ctx = c;
	enc.frame = av_frame_alloc();
	enc.pkt = av_packet_alloc();
	if (!enc.frame || !enc.pkt)
		die("out of memory");
	if (!nvenc) {
		enc.frame->format = c->pix_fmt;
		enc.frame->width = w;
		enc.frame->height = h;
		if (av_frame_get_buffer(enc.frame, 0) < 0)
			die("av_frame_get_buffer failed");
		enc.sws = sws_getContext(w, h, src_fmt, w, h, AV_PIX_FMT_YUV420P, SWS_POINT, NULL, NULL,
					 NULL);
		if (!enc.sws)
			die("sws_getContext failed");
	}
	enc.width = w;
	enc.height = h;
	enc.src_fmt = src_fmt;
	enc.nvenc = nvenc;
	enc.level = level;
	enc.qp = -1;
	fprintf(stderr, "sdcap: H.264 encoder %s %dx%d qp %d level %d\n", name, w, h, qp, level);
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

static void release_codec_buffer(void *opaque, uint8_t *data)
{
	(void)data;
	struct buffer *buffer = opaque;
	pthread_mutex_lock(&capture_lock);
	bool free_slot = --buffer->codec_refs == 0 && !buffer->busy;
	pthread_mutex_unlock(&capture_lock);
	if (free_slot)
		wake(capture_wake);
}

/* Encode the current shm buffer; returns the encoded size in enc.out (0 on error). */
static size_t h264_encode(struct buffer *buffer, bool idr)
{
	int W = buffer->width & ~1, H = buffer->height & ~1; /* 4:2:0 needs even sizes */
	enum AVPixelFormat src_fmt =
		pixel_format(buffer->format) == TJPF_RGBX ? AV_PIX_FMT_RGB0 : AV_PIX_FMT_BGR0;
	if (enc.ctx && enc.level != level) {
		if (enc.nvenc && enc.level && level) {
			/* NVENC reconfigures itself on the next frame and makes it an IDR. */
			h264_set_rate(enc.ctx, true, level);
			enc.level = level;
		} else {
			h264_close(); /* opened again below */
		}
	}
	if (!enc.ctx || enc.width != W || enc.height != H || enc.src_fmt != src_fmt) {
		if (!h264_open(W, H, src_fmt))
			return 0;
		idr = true;
	}
	/* Point at the top row; a negative stride walks a bottom-up buffer. */
	uint8_t *top = buffer->data;
	int stride = buffer->stride;
	if (buffer->y_invert) {
		top += (size_t)(buffer->height - 1) * buffer->stride;
		stride = -stride;
	}
	if (enc.sws) {
		if (av_frame_make_writable(enc.frame) < 0)
			return 0;
		const uint8_t *src[1] = {top};
		int src_stride[1] = {stride};
		sws_scale(enc.sws, src, src_stride, 0, H, enc.frame->data, enc.frame->linesize);
	} else {
		/* NVENC copies packed RGB rows into its own input surface. Pin the
		 * SHM slot until libavcodec drops its last reference to the frame.
		 * Its software input copy accepts a signed source stride. */
		enc.frame->format = enc.ctx->pix_fmt;
		enc.frame->width = W;
		enc.frame->height = H;
		enc.frame->buf[0] = av_buffer_create(buffer->data, buffer->size, release_codec_buffer,
						     buffer, AV_BUFFER_FLAG_READONLY);
		if (!enc.frame->buf[0])
			return 0;
		pthread_mutex_lock(&capture_lock);
		buffer->codec_refs++;
		pthread_mutex_unlock(&capture_lock);
		enc.frame->data[0] = top;
		enc.frame->linesize[0] = stride;
	}

	enc.frame->pts = enc.pts++;
	enc.frame->pict_type = idr ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
	if (idr)
		enc.frame->flags |= AV_FRAME_FLAG_KEY;
	else
		enc.frame->flags &= ~AV_FRAME_FLAG_KEY;
	int ret = avcodec_send_frame(enc.ctx, enc.frame);
	if (!enc.sws)
		av_frame_unref(enc.frame);
	if (ret < 0)
		return 0;

	size_t len = 0;
	enc.qp = -1;
	while (avcodec_receive_packet(enc.ctx, enc.pkt) == 0) {
		size_t stats_size;
		const uint8_t *stats =
			av_packet_get_side_data(enc.pkt, AV_PKT_DATA_QUALITY_STATS, &stats_size);
		if (stats && stats_size >= 4) /* starts with the quality as le32 */
			enc.qp = AV_RL32(stats) / FF_QP2LAMBDA;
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

static bool encode_frame(struct buffer *buffer, struct rect r, bool full, double t_start,
			 int skipped, bool *sent)
{
	int32_t W = buffer->width, H = buffer->height;
	if (use_h264) {
		double t_captured = now_ms();
		size_t len = h264_encode(buffer, full);
		if (debug_timing)
			fprintf(stderr, "sdcap: capture+diff %.1f ms (%d identical skipped), h264 %.1f ms, %zu bytes%s\n",
				t_captured - t_start, skipped, now_ms() - t_captured, len,
				full ? " (IDR)" : "");
		if (!len && !enc.ctx)
			die("no usable H.264 encoder");
		if (!len)
			h264_close();
		*sent = len != 0;
		return emit(enc.out, len, W, H, 0, 0, W & ~1, H & ~1);
	}
	int32_t x0 = r.x0, y0 = r.y0, x1 = r.x1, y1 = r.y1;
	/* Damage/diff work in buffer rows; convert to screen rows. */
	if (buffer->y_invert) {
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

	int flags = TJFLAG_FASTDCT;
	if (buffer->y_invert)
		flags |= TJFLAG_BOTTOMUP;

	int32_t edge[MAX_PARTS + 1];
	int n = split_stripes(rw, rh, jpeg_parts, edge);
	for (int i = 0; i < n; i++) {
		/* Locate the first row of the stripe in memory inside the buffer. */
		int32_t row = buffer->y_invert ? H - (y0 + edge[i + 1]) : y0 + edge[i];
		pool.stripe[i] = (struct stripe){
			.src = buffer->data + (size_t)row * buffer->stride + x0 * 4,
			.width = rw,
			.height = edge[i + 1] - edge[i],
			.pitch = buffer->stride,
			.format = pixel_format(buffer->format),
			.flags = flags,
		};
	}

	double t_captured = now_ms();
	compress_stripes(n);
	bool encoded = true;
	unsigned long jpeg_len = 0;
	for (int i = 0; i < n; i++) {
		encoded = encoded && pool.stripe[i].ok;
		jpeg_len += pool.stripe[i].len;
	}

	bool ok = true;
	if (!encoded) {
		ok = emit(NULL, 0, W, H, 0, 0, 0, 0);
	} else {
		if (debug_timing)
			fprintf(stderr, "sdcap: capture+diff %.1f ms (%d identical skipped), encode %.1f ms, %dx%d, %lu bytes, %d parts\n",
				t_captured - t_start, skipped, now_ms() - t_captured, rw, rh, jpeg_len, n);
		*sent = true;
		for (int i = 0; ok && i < n; i++) {
			const struct stripe *s = &pool.stripe[i];
			ok = emit_part(i < n - 1 ? SDCM_MAGIC : SDCF_MAGIC, s->jpeg, s->len, W, H, x0,
				       y0 + edge[i], rw, s->height);
		}
	}
	for (int i = 0; i < n; i++)
		tjFree(pool.stripe[i].jpeg);
	return ok;
}

/* ---- request thread ---- */

static void request_snapshot(void)
{
	capture.generation++;
	drop_latest();
	capture.failed = false;
}

static void begin_request(bool full)
{
	pthread_mutex_lock(&capture_lock);
	double now = now_ms();
	if (full || now >= capture.active_until)
		request_snapshot();
	capture.active_until = now + CAPTURE_IDLE_MS;
	capture.pending = true;
	pthread_mutex_unlock(&capture_lock);
	wake(capture_wake);
}

static struct {
	char *data;
	size_t next, end, capacity, full_pending;
	double quit_at;
} commands;

/* Read ahead while waiting for a frame or a writable output pipe. A wait also ends
 * successfully at the time until, unless that is 0. */
static bool poll_commands(int fd, short events, bool wait, double until)
{
	double deadline = commands.quit_at;
	int unread = 0;
	/* Give each blocked write a full grace period after shutdown starts. */
	if (deadline && fd == STDOUT_FILENO) {
		deadline = now_ms() + QUIT_GRACE_MS;
		if (ioctl(fd, FIONREAD, &unread) < 0)
			unread = 0;
	}
	struct pollfd fds[] = {
		{.fd = commands.quit_at ? -1 : STDIN_FILENO, .events = POLLIN},
		{.fd = fd, .events = events},
	};
	int ret;
	for (;;) {
		int timeout = wait ? -1 : 0;
		if (deadline) {
			double left = deadline - now_ms();
			if (left <= 0)
				return false;
			if (wait)
				timeout = (int)left + 1;
		}
		if (until && wait) {
			double left = until - now_ms();
			int ms = left > 0 ? (int)left + 1 : 0;
			if (timeout < 0 || ms < timeout)
				timeout = ms;
		}
		ret = poll(fds, 2, timeout);
		if (ret < 0 && errno == EINTR)
			continue;
		/* Small reads can drain bytes without freeing a writable pipe slot. */
		int remaining;
		if (ret != 0 || unread == 0 || ioctl(fd, FIONREAD, &remaining) < 0 || remaining >= unread)
			break;
		unread = remaining;
		deadline = now_ms() + QUIT_GRACE_MS;
	}
	if (ret <= 0)
		return ret == 0 && (!wait || until);
	if (fd == main_wake && (fds[1].revents & POLLIN))
		clear_wake(main_wake);
	if (!fds[0].revents)
		return true;
	char input[64];
	ssize_t count = read(STDIN_FILENO, input, sizeof(input));
	if (count < 0)
		return errno == EINTR || errno == EAGAIN;
	if (count == 0)
		commands.quit_at = now_ms() + QUIT_GRACE_MS;
	for (ssize_t i = 0; i < count; i++) {
		if (input[i] == 'Q') {
			commands.quit_at = now_ms() + QUIT_GRACE_MS;
			break;
		}
		if (input[i] >= '0' && input[i] <= '0' + MAX_LEVEL) {
			level = input[i] - '0';
			continue;
		}
		if (input[i] != 'F' && input[i] != 'D')
			continue;
		if (commands.end == commands.capacity) {
			if (commands.next) {
				commands.end -= commands.next;
				memmove(commands.data, commands.data + commands.next, commands.end);
				commands.next = 0;
			} else {
				size_t capacity = commands.capacity ? 2 * commands.capacity : sizeof(input);
				char *data = realloc(commands.data, capacity);
				if (!data)
					die("out of memory");
				commands.data = data;
				commands.capacity = capacity;
			}
		}
		commands.data[commands.end++] = input[i];
		if (input[i] == 'F')
			commands.full_pending++;
	}
	return true;
}

/* Whether the limit left the last frame coarse enough to be worth encoding again. */
static bool wants_refine(int refined)
{
	return use_h264 && level && enc.ctx && enc.qp > target_qp() + REFINE_QP_MARGIN &&
	       refined < REFINE_MAX;
}

static void serve_requests(void)
{
	struct buffer *prev = NULL;
	char cmd = 0;
	double t_start = 0;
	int skipped = 0;
	int refined = 0; /* frames sent again since the last captured one */
	for (;;) {
		if ((!cmd && commands.next < commands.end) || (cmd == 'D' && commands.full_pending)) {
			if (!cmd) {
				cmd = commands.data[commands.next++];
				if (cmd == 'F')
					commands.full_pending--;
				t_start = now_ms();
				skipped = 0;
			}
			/* Answer D with a snapshot so a queued F never waits for damage. */
			if (cmd == 'D' && commands.full_pending)
				cmd = 'F';
			if (cmd == 'F' && commands.quit_at)
				commands.quit_at = now_ms() + QUIT_GRACE_MS;
			begin_request(cmd == 'F');
		}
		if (!cmd) {
			if (commands.quit_at || !poll_commands(main_wake, POLLIN, true, 0))
				break;
			continue;
		}
		pthread_mutex_lock(&capture_lock);
		bool failed = capture.failed;
		uint32_t width = capture.failed_width, height = capture.failed_height;
		struct buffer *buffer = NULL;
		if (failed) {
			capture.failed = false;
		} else {
			buffer = capture.latest;
			capture.latest = NULL;
		}
		pthread_mutex_unlock(&capture_lock);

		/* Without new damage until then, D sends prev again. */
		double refine_at = cmd == 'D' && prev && wants_refine(refined) ?
					   t_start + REFINE_DELAY_MS : 0;
		bool refine = false;
		struct rect r = {0};
		if (buffer) {
			r = full_rect(buffer);
			if (cmd == 'D' && prev && same_layout(buffer, prev)) {
				r = buffer->damage;
				if (!diff_rect(buffer, prev, &r)) {
					pthread_mutex_lock(&capture_lock);
					buffer->busy = false;
					pthread_mutex_unlock(&capture_lock);
					wake(capture_wake);
					skipped++;
					if (!poll_commands(main_wake, POLLIN, false, 0))
						break;
					/* Damage without a change does not postpone refining. */
					if (!refine_at || now_ms() < refine_at || commands.full_pending ||
					    commands.quit_at)
						continue;
					refine = true;
				}
			}
		} else if (!failed) {
			if (cmd == 'D' && prev && commands.quit_at)
				break;
			if (!refine_at || now_ms() < refine_at) {
				if (!poll_commands(main_wake, POLLIN, true, refine_at))
					break;
				continue;
			}
			refine = true;
		}
		if (refine) {
			buffer = prev; /* still busy, so the capture thread leaves it alone */
			r = full_rect(prev);
		}

		bool sent = false;
		bool ok;
		if (failed)
			ok = emit(NULL, 0, width, height, 0, 0, 0, 0);
		else
			ok = encode_frame(buffer, r, cmd == 'F', t_start, skipped, &sent);
		if (sent)
			refined = refine ? refined + 1 : 0;
		pthread_mutex_lock(&capture_lock);
		if (sent) {
			if (prev && prev != buffer)
				prev->busy = false;
			prev = buffer;
		} else if (buffer && buffer != prev) {
			buffer->busy = false;
			/* The client never received this damage. Take a new complete
			 * snapshot so the next D can compare against the last send. */
			request_snapshot();
		}
		capture.pending = false;
		pthread_mutex_unlock(&capture_lock);
		wake(capture_wake);
		if (!ok)
			break;
		cmd = 0;
	}
	free(commands.data);
}

int main(int argc, char **argv)
{
	if (argc < 2) {
		fprintf(stderr, "usage: %s <output-name> [quality] [subsampling] [jpeg|h264] [parts]\n",
			argv[0]);
		return 2;
	}
	if (argc > 5) {
		if ((argv[5][0] != '1' && argv[5][0] != '0' + MAX_PARTS) || argv[5][1]) {
			fprintf(stderr, "sdcap: parts must be 1 or %d, not '%s'\n", MAX_PARTS, argv[5]);
			return 2;
		}
		jpeg_parts = argv[5][0] - '0';
	}
	if (argc > 2)
		quality = atoi(argv[2]);
	if (argc > 3)
		subsamp = atoi(argv[3]);
	if (quality < 1 || quality > 100)
		quality = 70;
	if (subsamp < 0 || subsamp >= TJ_NUMSAMP)
		subsamp = TJSAMP_420;
	use_h264 = argc > 4 && strcmp(argv[4], "h264") == 0;

	debug_timing = getenv("SDCAP_DEBUG") != NULL;
	tj = tjInitCompress();
	if (!tj)
		die("tjInitCompress failed");
	if (!use_h264)
		start_stripe_workers(jpeg_parts - 1);

	capture_wake = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
	main_wake = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
	if (capture_wake < 0 || main_wake < 0)
		die("eventfd failed");
	pthread_t thread;
	if (pthread_create(&thread, NULL, capture_thread, argv[1]) != 0)
		die("pthread_create failed");
	/* Let stdin interrupt writes when the caller stops draining its pipe. */
	struct stat output;
	int output_flags = -1;
	if (fstat(STDOUT_FILENO, &output) == 0 && S_ISFIFO(output.st_mode)) {
		output_flags = fcntl(STDOUT_FILENO, F_GETFL);
		if (output_flags >= 0)
			fcntl(STDOUT_FILENO, F_SETFL, output_flags | O_NONBLOCK);
	}
	serve_requests();
	if (output_flags >= 0)
		fcntl(STDOUT_FILENO, F_SETFL, output_flags);
	pthread_mutex_lock(&capture_lock);
	capture.stop = true;
	pthread_mutex_unlock(&capture_lock);
	wake(capture_wake);
	pthread_join(thread, NULL);

	stop_stripe_workers();
	tjDestroy(tj);
	h264_close();
	free(enc.out);
	for (size_t i = 0; i < sizeof(buffers) / sizeof(buffers[0]); i++)
		if (buffers[i].data)
			munmap(buffers[i].data, buffers[i].size);
	close(main_wake);
	close(capture_wake);
	return 0;
}
