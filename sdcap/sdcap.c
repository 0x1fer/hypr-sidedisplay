// sdcap - capture one Wayland output via wlr-screencopy and emit JPEG or H.264 frames.
//
// Usage: sdcap <output-name> <quality 1-100> <subsampling 0-5> [jpeg|h264]
//
// Control protocol (stdin, one byte per request):
//   'F'  encode the latest frame: whole output (JPEG) or an IDR frame (H.264)
//   'D'  wait for a new, changed frame; JPEG encodes only the changed rectangle
//   'Q'  quit
// Each F/D response contains one or more parts. Each part has a 32-byte
// little-endian header followed by its encoded bytes:
//   u32 magic, u32 data_len, u32 out_w, u32 out_h,
//   u32 rect_x, u32 rect_y, u32 rect_w, u32 rect_h
// Magic is 'SDCP' for intermediate parts and 'SDCF' for the final part.
// An error is a single 'SDCF' with data_len == 0. Each JPEG part is an
// independent horizontal band; SDCAP_THREADS sets the maximum bands (default 4).
// H.264 output is one Annex-B access unit per request with a single slice and no
// frame delay; SPS/PPS precede every IDR frame. SDCAP_ENCODER=<ffmpeg encoder>
// overrides the encoder choice (default: h264_nvenc, then libx264).

#define _GNU_SOURCE
#include <endian.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl3.h>
#include <GLES2/gl2ext.h>
#include <drm_fourcc.h>
#include <gbm.h>
#include <libavcodec/avcodec.h>
#include <libavutil/opt.h>
#include <libswscale/swscale.h>
#include <turbojpeg.h>
#include <wayland-client.h>
#include <xf86drm.h>

#include "linux-dmabuf-v1-client-protocol.h"
#include "wlr-screencopy-unstable-v1-client-protocol.h"

#define SDCF_MAGIC 0x46434453u /* "SDCF" */
#define SDCP_MAGIC 0x50434453u /* "SDCP" */
#define CAPTURE_BUFFERS 4 /* latest, held by the encoder, being read back, being captured */
#define MIN_BAND_HEIGHT 128

struct output {
	struct wl_output *wl;
	char *name;
	struct output *next;
};

static struct wl_display *display;
static struct wl_shm *shm;
static struct zwp_linux_dmabuf_v1 *dmabuf;
static bool dmabuf_enabled;
static struct zwlr_screencopy_manager_v1 *manager;
static uint32_t manager_version;
static struct output *outputs;

/* Owned by the capture thread, along with the Wayland connection. */
static struct {
	int fd;
	const char *node;
	char feedback_node[PATH_MAX];
	struct gbm_device *gbm;
	EGLDisplay display;
	EGLContext context;
	PFNGLEGLIMAGETARGETTEXTURE2DOESPROC image_target_texture;
} gpu = {
	.fd = -1,
	.display = EGL_NO_DISPLAY,
	.context = EGL_NO_CONTEXT,
};

struct frame_layout {
	uint32_t format, width, height, stride;
};

struct capture_buffer {
	struct wl_buffer *wl;
	uint8_t *data;
	size_t size;
	struct frame_layout layout;
	bool y_invert;
	struct gbm_bo *bo;
	EGLImage image;
	GLuint texture, fbo, pbo;
	GLenum read_format;
};

struct rect {
	int32_t x0, y0, x1, y1; /* exclusive upper bounds */
};

struct frame_state {
	struct capture_buffer *buffer;
	struct frame_layout layout;
	uint32_t drm_format, dmabuf_width, dmabuf_height;
	struct rect damage;
	bool have_shm, buffers_done, using_dmabuf, reconnect;
	bool ready, failed, y_invert, use_damage;
};

struct captured_frame {
	const struct capture_buffer *buffer; /* NULL on failure */
	struct rect damage;
	uint32_t width, height;
};

/* Only the capture thread writes the ring. The lock protects publication and
 * the reader's pin. Neither the latest slot nor the pinned slot can be reused. */
static struct {
	pthread_mutex_t lock;
	pthread_cond_t ready;
	struct captured_frame latest;
	const struct capture_buffer *held;
	uint64_t sequence;
} capture = {
	.lock = PTHREAD_MUTEX_INITIALIZER,
	.ready = PTHREAD_COND_INITIALIZER,
};

static uint8_t *prev; /* last encoded frame, in shm row order */
static size_t prev_size;
static struct frame_layout prev_layout;
static bool prev_y_invert;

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

static void dmabuf_format(void *data, struct zwp_linux_dmabuf_v1 *obj, uint32_t format) {}
static void dmabuf_modifier(void *data, struct zwp_linux_dmabuf_v1 *obj, uint32_t format,
			    uint32_t hi, uint32_t lo) {}

static const struct zwp_linux_dmabuf_v1_listener dmabuf_listener = {
	.format = dmabuf_format,
	.modifier = dmabuf_modifier,
};

static void registry_global(void *data, struct wl_registry *reg, uint32_t id, const char *iface,
			    uint32_t version)
{
	if (strcmp(iface, wl_shm_interface.name) == 0) {
		shm = wl_registry_bind(reg, id, &wl_shm_interface, 1);
	} else if (strcmp(iface, zwlr_screencopy_manager_v1_interface.name) == 0) {
		manager_version = version < 3 ? version : 3;
		manager = wl_registry_bind(reg, id, &zwlr_screencopy_manager_v1_interface,
					   manager_version);
	} else if (dmabuf_enabled && version >= 3 &&
		   strcmp(iface, zwp_linux_dmabuf_v1_interface.name) == 0) {
		dmabuf = wl_registry_bind(reg, id, &zwp_linux_dmabuf_v1_interface,
					  version >= 4 ? 4 : 3);
		if (dmabuf)
			zwp_linux_dmabuf_v1_add_listener(dmabuf, &dmabuf_listener, NULL);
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

/* ---- dmabuf render device ---- */

static void feedback_done(void *data, struct zwp_linux_dmabuf_feedback_v1 *obj) {}

static void feedback_format_table(void *data, struct zwp_linux_dmabuf_feedback_v1 *obj,
				  int32_t fd, uint32_t size)
{
	close(fd);
}

static void feedback_main_device(void *data, struct zwp_linux_dmabuf_feedback_v1 *obj,
				  struct wl_array *device)
{
	dev_t id;
	drmDevicePtr drm;
	if (device->size != sizeof(id))
		return;
	memcpy(&id, device->data, sizeof(id));
	if (drmGetDeviceFromDevId(id, 0, &drm) != 0)
		return;
	if (drm->available_nodes & (1 << DRM_NODE_RENDER))
		snprintf(gpu.feedback_node, sizeof(gpu.feedback_node), "%s",
			 drm->nodes[DRM_NODE_RENDER]);
	drmFreeDevice(&drm);
}

static void feedback_tranche_array(void *data, struct zwp_linux_dmabuf_feedback_v1 *obj,
				   struct wl_array *value) {}
static void feedback_tranche_flags(void *data, struct zwp_linux_dmabuf_feedback_v1 *obj,
				   uint32_t flags) {}

static const struct zwp_linux_dmabuf_feedback_v1_listener feedback_listener = {
	.done = feedback_done,
	.format_table = feedback_format_table,
	.main_device = feedback_main_device,
	.tranche_done = feedback_done,
	.tranche_target_device = feedback_tranche_array,
	.tranche_formats = feedback_tranche_array,
	.tranche_flags = feedback_tranche_flags,
};

static bool init_dmabuf(void)
{
	if (!dmabuf || manager_version < 3)
		return false;
	if (zwp_linux_dmabuf_v1_get_version(dmabuf) >= 4) {
		struct zwp_linux_dmabuf_feedback_v1 *feedback =
			zwp_linux_dmabuf_v1_get_default_feedback(dmabuf);
		if (feedback) {
			zwp_linux_dmabuf_feedback_v1_add_listener(feedback, &feedback_listener, NULL);
			int result = wl_display_roundtrip(display);
			zwp_linux_dmabuf_feedback_v1_destroy(feedback);
			if (result < 0)
				return false;
		}
	}

	if (gpu.feedback_node[0]) {
		gpu.node = gpu.feedback_node;
		gpu.fd = open(gpu.node, O_RDWR | O_CLOEXEC);
	}
	if (gpu.fd < 0) {
		const char *node = getenv("SDCAP_DRM_NODE");
		gpu.node = node && *node ? node : "/dev/dri/renderD128";
		gpu.fd = open(gpu.node, O_RDWR | O_CLOEXEC);
	}
	if (gpu.fd < 0)
		return false;
	gpu.gbm = gbm_create_device(gpu.fd);
	if (!gpu.gbm)
		return false;

	EGLDisplay egl = eglGetPlatformDisplay(EGL_PLATFORM_GBM_KHR, gpu.gbm, NULL);
	if (egl == EGL_NO_DISPLAY || !eglInitialize(egl, NULL, NULL))
		return false;
	gpu.display = egl;
	if (!eglBindAPI(EGL_OPENGL_ES_API))
		return false;
	const EGLint attributes[] = {EGL_CONTEXT_MAJOR_VERSION, 3, EGL_NONE};
	gpu.context = eglCreateContext(egl, EGL_NO_CONFIG_KHR, EGL_NO_CONTEXT, attributes);
	if (gpu.context == EGL_NO_CONTEXT ||
	    !eglMakeCurrent(egl, EGL_NO_SURFACE, EGL_NO_SURFACE, gpu.context))
		return false;
	gpu.image_target_texture = (PFNGLEGLIMAGETARGETTEXTURE2DOESPROC)
		eglGetProcAddress("glEGLImageTargetTexture2DOES");
	return gpu.image_target_texture != NULL;
}

static void destroy_gpu(void)
{
	if (gpu.display != EGL_NO_DISPLAY) {
		eglMakeCurrent(gpu.display, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
		if (gpu.context != EGL_NO_CONTEXT)
			eglDestroyContext(gpu.display, gpu.context);
		eglTerminate(gpu.display);
		eglReleaseThread();
	}
	if (gpu.gbm)
		gbm_device_destroy(gpu.gbm);
	if (gpu.fd >= 0)
		close(gpu.fd);
}

/* ---- capture buffers ---- */

static bool same_layout(struct frame_layout a, struct frame_layout b)
{
	return a.format == b.format && a.width == b.width && a.height == b.height &&
	       a.stride == b.stride;
}

static void destroy_wl_buffer(struct capture_buffer *buffer)
{
	if (buffer->wl) {
		wl_buffer_destroy(buffer->wl);
		buffer->wl = NULL;
	}
}

static void destroy_buffer(struct capture_buffer *buffer)
{
	destroy_wl_buffer(buffer);
	if (buffer->bo) {
		glDeleteBuffers(1, &buffer->pbo);
		glDeleteFramebuffers(1, &buffer->fbo);
		glDeleteTextures(1, &buffer->texture);
		if (buffer->image != EGL_NO_IMAGE)
			eglDestroyImage(gpu.display, buffer->image);
		gbm_bo_destroy(buffer->bo);
		free(buffer->data);
	} else if (buffer->data) {
		munmap(buffer->data, buffer->size);
	}
	*buffer = (struct capture_buffer){0};
}

static void ensure_buffer(struct capture_buffer *buffer, struct frame_layout layout)
{
	if (buffer->wl && !buffer->bo && same_layout(buffer->layout, layout))
		return;
	destroy_buffer(buffer);
	buffer->layout = layout;
	buffer->size = (size_t)layout.stride * layout.height;

	int fd = memfd_create("sdcap", MFD_CLOEXEC);
	if (fd < 0 || ftruncate(fd, buffer->size) < 0)
		die("memfd failed");
	buffer->data = mmap(NULL, buffer->size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (buffer->data == MAP_FAILED)
		die("mmap failed");
	struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, buffer->size);
	buffer->wl = wl_shm_pool_create_buffer(pool, 0, layout.width, layout.height,
					      layout.stride, layout.format);
	wl_shm_pool_destroy(pool);
	close(fd);
}

static void params_created(void *data, struct zwp_linux_buffer_params_v1 *params,
			   struct wl_buffer *buffer)
{
	/* create_immed supplies the wl_buffer in the request. */
	wl_buffer_destroy(buffer);
}

static void params_failed(void *data, struct zwp_linux_buffer_params_v1 *params)
{
	bool *rejected = data;
	*rejected = true;
}

static const struct zwp_linux_buffer_params_v1_listener params_listener = {
	.created = params_created,
	.failed = params_failed,
};

static bool create_dmabuf_wl_buffer(struct capture_buffer *buffer, uint32_t format, int fd,
				    uint32_t offset, uint32_t stride, uint64_t modifier)
{
	struct zwp_linux_buffer_params_v1 *params = zwp_linux_dmabuf_v1_create_params(dmabuf);
	if (!params)
		return false;
	bool rejected = false;
	zwp_linux_buffer_params_v1_add_listener(params, &params_listener, &rejected);
	zwp_linux_buffer_params_v1_add(params, fd, 0, offset, stride,
				      (uint32_t)(modifier >> 32), (uint32_t)modifier);
	buffer->wl = zwp_linux_buffer_params_v1_create_immed(params, buffer->layout.width,
							    buffer->layout.height, format, 0);
	/* Catch asynchronous rejection before sending a copy with this buffer.
	 * A protocol error here is handled by reconnecting in shm mode. */
	bool imported = buffer->wl && wl_display_roundtrip(display) >= 0 && !rejected;
	zwp_linux_buffer_params_v1_destroy(params);
	return imported;
}

static bool init_dmabuf_buffer(struct capture_buffer *buffer, uint32_t format, int fd)
{
	uint32_t offset = gbm_bo_get_offset(buffer->bo, 0);
	uint32_t stride = gbm_bo_get_stride(buffer->bo);
	uint64_t modifier = gbm_bo_get_modifier(buffer->bo);
	const EGLAttrib attributes[] = {
		EGL_WIDTH, buffer->layout.width,
		EGL_HEIGHT, buffer->layout.height,
		EGL_LINUX_DRM_FOURCC_EXT, format,
		EGL_DMA_BUF_PLANE0_FD_EXT, fd,
		EGL_DMA_BUF_PLANE0_OFFSET_EXT, offset,
		EGL_DMA_BUF_PLANE0_PITCH_EXT, stride,
		modifier == DRM_FORMAT_MOD_INVALID ? EGL_NONE : EGL_DMA_BUF_PLANE0_MODIFIER_LO_EXT,
		(uint32_t)modifier,
		EGL_DMA_BUF_PLANE0_MODIFIER_HI_EXT, (uint32_t)(modifier >> 32),
		EGL_NONE,
	};
	buffer->image = eglCreateImage(gpu.display, EGL_NO_CONTEXT, EGL_LINUX_DMA_BUF_EXT,
				       NULL, attributes);
	if (buffer->image == EGL_NO_IMAGE)
		return false;
	glGenTextures(1, &buffer->texture);
	glBindTexture(GL_TEXTURE_2D, buffer->texture);
	gpu.image_target_texture(GL_TEXTURE_2D, buffer->image);
	glGenFramebuffers(1, &buffer->fbo);
	glBindFramebuffer(GL_FRAMEBUFFER, buffer->fbo);
	glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D,
			       buffer->texture, 0);
	if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE)
		return false;
	glGenBuffers(1, &buffer->pbo);
	glBindBuffer(GL_PIXEL_PACK_BUFFER, buffer->pbo);
	glBufferData(GL_PIXEL_PACK_BUFFER, buffer->size, NULL, GL_STREAM_READ);
	return glGetError() == GL_NO_ERROR &&
	       create_dmabuf_wl_buffer(buffer, format, fd, offset, stride, modifier);
}

static bool ensure_dmabuf_buffer(struct capture_buffer *buffer, uint32_t format,
				  uint32_t width, uint32_t height)
{
	GLenum read_format;
	uint32_t shm_format;
	switch (format) {
	case DRM_FORMAT_XRGB8888:
		shm_format = WL_SHM_FORMAT_XRGB8888;
		read_format = GL_BGRA_EXT;
		break;
	case DRM_FORMAT_ARGB8888:
		shm_format = WL_SHM_FORMAT_ARGB8888;
		read_format = GL_BGRA_EXT;
		break;
	case DRM_FORMAT_XBGR8888:
		shm_format = WL_SHM_FORMAT_XBGR8888;
		read_format = GL_RGBA;
		break;
	case DRM_FORMAT_ABGR8888:
		shm_format = WL_SHM_FORMAT_ABGR8888;
		read_format = GL_RGBA;
		break;
	default:
		return false;
	}
	if (!width || width > INT32_MAX / 4 || !height || height > INT32_MAX ||
	    height > (size_t)PTRDIFF_MAX / (width * 4))
		return false;
	struct frame_layout layout = {shm_format, width, height, width * 4};
	if (buffer->wl && buffer->bo && same_layout(buffer->layout, layout))
		return true;

	destroy_buffer(buffer);
	buffer->bo = gbm_bo_create(gpu.gbm, width, height, format, GBM_BO_USE_RENDERING);
	if (!buffer->bo)
		return false;
	buffer->layout = layout;
	buffer->size = (size_t)layout.stride * height;
	buffer->read_format = read_format;
	if (gbm_bo_get_plane_count(buffer->bo) != 1)
		goto fail;
	buffer->data = malloc(buffer->size);
	if (!buffer->data)
		goto fail;
	int fd = gbm_bo_get_fd(buffer->bo);
	if (fd < 0)
		goto fail;
	bool ok = init_dmabuf_buffer(buffer, format, fd);
	close(fd);
	if (ok)
		return true;

fail:
	destroy_buffer(buffer);
	return false;
}

static bool readback_dmabuf(struct capture_buffer *buffer)
{
	struct frame_layout layout = buffer->layout;
	glBindFramebuffer(GL_FRAMEBUFFER, buffer->fbo);
	glBindBuffer(GL_PIXEL_PACK_BUFFER, buffer->pbo);
	glReadPixels(0, 0, layout.width, layout.height, buffer->read_format, GL_UNSIGNED_BYTE, NULL);
	if (glGetError() != GL_NO_ERROR)
		return false;
	GLsync fence = glFenceSync(GL_SYNC_GPU_COMMANDS_COMPLETE, 0);
	if (!fence)
		return false;
	GLenum result = glClientWaitSync(fence, GL_SYNC_FLUSH_COMMANDS_BIT, 1000000000);
	glDeleteSync(fence);
	if (result != GL_ALREADY_SIGNALED && result != GL_CONDITION_SATISFIED)
		return false;

	const uint8_t *pixels = glMapBufferRange(GL_PIXEL_PACK_BUFFER, 0, buffer->size,
						 GL_MAP_READ_BIT);
	if (!pixels)
		return false;
	/* A texture imported from a dmabuf has the buffer's first row at GL's
	 * y = 0, so glReadPixels already returns the rows in memory order
	 * (verified against the shm path on NVIDIA). */
	memcpy(buffer->data, pixels, (size_t)layout.stride * layout.height);
	return glUnmapBuffer(GL_PIXEL_PACK_BUFFER) && glGetError() == GL_NO_ERROR;
}

/* ---- screencopy frame ---- */

static bool empty_rect(struct rect r)
{
	return r.x0 >= r.x1 || r.y0 >= r.y1;
}

static void union_rect(struct rect *r, struct rect added)
{
	if (empty_rect(added))
		return;
	if (empty_rect(*r)) {
		*r = added;
		return;
	}
	if (added.x0 < r->x0) r->x0 = added.x0;
	if (added.y0 < r->y0) r->y0 = added.y0;
	if (added.x1 > r->x1) r->x1 = added.x1;
	if (added.y1 > r->y1) r->y1 = added.y1;
}

static void start_copy(struct zwlr_screencopy_frame_v1 *frame, struct frame_state *state)
{
	if (dmabuf_enabled) {
		if (state->drm_format &&
		    ensure_dmabuf_buffer(state->buffer, state->drm_format,
					 state->dmabuf_width, state->dmabuf_height)) {
			if (state->failed)
				return;
			state->using_dmabuf = true;
			state->layout = state->buffer->layout;
		} else {
			dmabuf_enabled = false;
			if (wl_display_get_error(display)) {
				state->reconnect = true;
				state->failed = true;
			}
		}
	}
	if (state->failed)
		return;
	if (!state->using_dmabuf) {
		if (!state->have_shm) {
			state->failed = true;
			return;
		}
		static bool reported_shm;
		if (!reported_shm) {
			fprintf(stderr, "sdcap: capture via shm\n");
			reported_shm = true;
		}
		ensure_buffer(state->buffer, state->layout);
	}
	if (state->use_damage)
		zwlr_screencopy_frame_v1_copy_with_damage(frame, state->buffer->wl);
	else
		zwlr_screencopy_frame_v1_copy(frame, state->buffer->wl);
}

static void frame_buffer(void *data, struct zwlr_screencopy_frame_v1 *frame, uint32_t format,
			 uint32_t width, uint32_t height, uint32_t stride)
{
	struct frame_state *state = data;
	state->have_shm = true;
	state->layout = (struct frame_layout){format, width, height, stride};
	if (manager_version < 3)
		start_copy(frame, state);
}

static void frame_flags(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t flags)
{
	struct frame_state *state = data;
	state->y_invert = flags & ZWLR_SCREENCOPY_FRAME_V1_FLAGS_Y_INVERT;
}

static void frame_ready(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t a, uint32_t b,
			uint32_t c)
{
	struct frame_state *state = data;
	state->ready = true;
}

static void frame_failed(void *data, struct zwlr_screencopy_frame_v1 *f)
{
	struct frame_state *state = data;
	state->failed = true;
}

static void frame_damage(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t x, uint32_t y,
			 uint32_t w, uint32_t h)
{
	struct frame_state *state = data;
	union_rect(&state->damage, (struct rect){x, y, x + w, y + h});
}

static void frame_linux_dmabuf(void *data, struct zwlr_screencopy_frame_v1 *f, uint32_t format,
			       uint32_t w, uint32_t h)
{
	struct frame_state *state = data;
	state->drm_format = format;
	state->dmabuf_width = w;
	state->dmabuf_height = h;
}

static void frame_buffer_done(void *data, struct zwlr_screencopy_frame_v1 *frame)
{
	struct frame_state *state = data;
	state->buffers_done = true;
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

static bool emit(const struct captured_frame *frame, uint32_t magic, const uint8_t *data,
		 uint32_t len, uint32_t x, uint32_t y, uint32_t w, uint32_t h)
{
	uint32_t hdr[8] = {
		htole32(magic), htole32(len), htole32(frame->width), htole32(frame->height),
		htole32(x), htole32(y), htole32(w), htole32(h),
	};
	return write_all(hdr, sizeof(hdr)) && (len == 0 || write_all(data, len));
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
static bool diff_rect(const struct capture_buffer *buffer, struct rect *r)
{
	uint32_t stride = buffer->layout.stride;
	int32_t top = -1, bottom = -1, left = r->x1, right = r->x0;
	for (int32_t y = r->y0; y < r->y1; y++) {
		const uint32_t *a = (const uint32_t *)(buffer->data + (size_t)y * stride);
		const uint32_t *b = (const uint32_t *)(prev + (size_t)y * stride);
		if (memcmp(a + r->x0, b + r->x0, (size_t)(r->x1 - r->x0) * 4) == 0)
			continue;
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

static void remember_frame(const struct capture_buffer *buffer)
{
	if (prev_size != buffer->size) {
		free(prev);
		prev = malloc(buffer->size);
		prev_size = prev ? buffer->size : 0;
	}
	if (prev)
		memcpy(prev, buffer->data, buffer->size);
	prev_layout = buffer->layout;
	prev_y_invert = buffer->y_invert;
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
	const char *qp_env = getenv("SDCAP_QP");
	if (qp_env && *qp_env)
		qp = atoi(qp_env);
	/* SDCAP_MAXRATE: bitrate cap in Mbit/s (the USB link of an iPad tops out
	 * around 110 Mbit/s through usbmuxd). */
	const char *rate_env = getenv("SDCAP_MAXRATE");
	double rate_mbit = rate_env && *rate_env ? atof(rate_env) : 0;
	if (!(rate_mbit > 0))
		rate_mbit = 0;
	if (rate_mbit > 1000)
		rate_mbit = 1000;
	int64_t maxrate = (int64_t)(rate_mbit * 1e6);
	if (qp < 0)
		qp = 0;
	if (qp > 51)
		qp = 51;

	c->width = w;
	c->height = h;
	c->time_base = (AVRational){1, 1000};
	c->framerate = (AVRational){60, 1};
	c->gop_size = 100000; /* IDR frames only when requested */
	c->max_b_frames = 0;
	c->thread_count = 1;  /* the viewer decodes only the first slice of each frame */
	c->pix_fmt = nvenc ? src_fmt : AV_PIX_FMT_YUV420P;
	if (nvenc) {
		const char *preset = getenv("SDCAP_PRESET");
		av_opt_set(c->priv_data, "preset", preset && *preset ? preset : "p1", 0);
		av_opt_set(c->priv_data, "tune", "ull", 0);
		av_opt_set_int(c->priv_data, "zerolatency", 1, 0);
		av_opt_set_int(c->priv_data, "delay", 0, 0);
		if (maxrate > 0) {
			/* Constant quality, but never above maxrate: heavy motion lowers
			 * quality instead of the frame rate. */
			av_opt_set(c->priv_data, "rc", "vbr", 0);
			av_opt_set_int(c->priv_data, "cq", qp < 1 ? 1 : qp, 0);
			c->bit_rate = maxrate;
			c->rc_max_rate = maxrate;
			c->rc_buffer_size = (int)(maxrate / 30); /* about two frames */
		} else {
			av_opt_set(c->priv_data, "rc", "constqp", 0);
			av_opt_set_int(c->priv_data, "qp", qp, 0);
		}
	} else {
		if (maxrate > 0) {
			c->rc_max_rate = maxrate;
			c->rc_buffer_size = (int)(maxrate / 30);
		}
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
	fprintf(stderr, "sdcap: H.264 encoder %s %dx%d qp %d maxrate %.0f Mbit/s\n", name, w, h, qp,
		maxrate / 1e6);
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
static void no_free(void *opaque, uint8_t *data) {}

static size_t h264_encode(const struct capture_buffer *buffer, bool idr)
{
	struct frame_layout layout = buffer->layout;
	int W = layout.width & ~1, H = layout.height & ~1; /* 4:2:0 needs even sizes */
	enum AVPixelFormat src_fmt =
		pixel_format(layout.format) == TJPF_RGBX ? AV_PIX_FMT_RGB0 : AV_PIX_FMT_BGR0;
	if (!enc.ctx || enc.width != W || enc.height != H || enc.src_fmt != src_fmt) {
		if (!h264_open(W, H, src_fmt))
			return 0;
		idr = true;
	}
	/* Point at the top row; a negative stride walks a bottom-up buffer. */
	const uint8_t *top = buffer->data;
	int stride = layout.stride;
	if (buffer->y_invert) {
		top += (size_t)(layout.height - 1) * layout.stride;
		stride = -stride;
	}
	AVFrame *in = enc.frame;
	AVFrame *wrapped = NULL;
	if (getenv("SDCAP_ZEROCOPY") && !enc.sws && stride > 0) {
		/* Opt-in only: if NVENC fails to lock its input, FFmpeg can keep this
		 * frame and read the slot after it has been recycled. */
		wrapped = av_frame_alloc();
		if (!wrapped)
			return 0;
		wrapped->format = enc.frame->format;
		wrapped->width = W;
		wrapped->height = H;
		wrapped->buf[0] = av_buffer_create((uint8_t *)top, (size_t)stride * H, no_free, NULL,
						   AV_BUFFER_FLAG_READONLY);
		if (!wrapped->buf[0]) {
			av_frame_free(&wrapped);
			return 0;
		}
		wrapped->data[0] = (uint8_t *)top;
		wrapped->linesize[0] = stride;
		in = wrapped;
	} else if (av_frame_make_writable(enc.frame) < 0) {
		return 0;
	}
	if (wrapped) {
		/* nothing to copy */
	} else if (enc.sws) {
		const uint8_t *src[1] = {top};
		int src_stride[1] = {stride};
		sws_scale(enc.sws, src, src_stride, 0, H, enc.frame->data, enc.frame->linesize);
	} else {
		for (int y = 0; y < H; y++)
			memcpy(enc.frame->data[0] + (size_t)y * enc.frame->linesize[0],
			       top + (ptrdiff_t)y * stride, (size_t)W * 4);
	}

	in->pts = enc.pts++;
	in->pict_type = idr ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
	if (idr)
		in->flags |= AV_FRAME_FLAG_KEY;
	else
		in->flags &= ~AV_FRAME_FLAG_KEY;
	int sent = avcodec_send_frame(enc.ctx, in);
	av_frame_free(&wrapped);
	if (sent < 0)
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

/* ---- capture thread ---- */

static struct wl_output *wayland_init(const char *want)
{
	display = wl_display_connect(NULL);
	if (!display)
		die("cannot connect to Wayland display");
	struct wl_registry *reg = wl_display_get_registry(display);
	wl_registry_add_listener(reg, &registry_listener, NULL);
	/* The second roundtrip collects wl_output names. */
	if (wl_display_roundtrip(display) < 0 || wl_display_roundtrip(display) < 0)
		die("wayland connection lost");
	wl_registry_destroy(reg);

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
	return target;
}

static void wayland_destroy(void)
{
	while (outputs) {
		struct output *out = outputs;
		outputs = out->next;
		wl_output_destroy(out->wl);
		free(out->name);
		free(out);
	}
	if (dmabuf) {
		zwp_linux_dmabuf_v1_destroy(dmabuf);
		dmabuf = NULL;
	}
	zwlr_screencopy_manager_v1_destroy(manager);
	manager = NULL;
	wl_shm_destroy(shm);
	shm = NULL;
	wl_display_disconnect(display);
}

static bool wait_for_capture(struct zwlr_screencopy_frame_v1 *frame,
			     struct frame_state *state, int stop_fd)
{
	while (!state->ready && !state->failed) {
		if (state->buffers_done) {
			state->buffers_done = false;
			start_copy(frame, state);
			continue;
		}
		if (wl_display_prepare_read(display) < 0) {
			if (wl_display_dispatch_pending(display) < 0)
				die("wayland connection lost");
			continue;
		}

		struct pollfd fds[] = {
			{.fd = wl_display_get_fd(display), .events = POLLIN},
			{.fd = stop_fd, .events = POLLIN},
		};
		if (wl_display_flush(display) < 0) {
			if (errno != EAGAIN)
				die("wayland connection lost");
			fds[0].events |= POLLOUT;
		}
		int result;
		do {
			result = poll(fds, 2, -1);
		} while (result < 0 && errno == EINTR);
		if (result < 0)
			die("poll failed");
		if (fds[1].revents) {
			wl_display_cancel_read(display);
			return false;
		}
		if (fds[0].revents & POLLIN) {
			if (wl_display_read_events(display) < 0)
				die("wayland connection lost");
		} else {
			wl_display_cancel_read(display);
			if (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL))
				die("wayland connection lost");
		}
	}
	return true;
}

static void publish_frame(const struct frame_state *state)
{
	const struct capture_buffer *buffer = state->failed ? NULL : state->buffer;
	pthread_mutex_lock(&capture.lock);
	const struct capture_buffer *previous = capture.latest.buffer;
	struct rect damage = capture.latest.damage;
	if (!buffer || !previous || empty_rect(state->damage) ||
	    !same_layout(buffer->layout, previous->layout) || buffer->y_invert != previous->y_invert) {
		damage = (struct rect){0, 0, state->layout.width, state->layout.height};
	} else {
		union_rect(&damage, state->damage);
	}
	capture.latest = (struct captured_frame){
		buffer, damage, state->layout.width, state->layout.height,
	};
	capture.sequence++;
	pthread_cond_signal(&capture.ready);
	pthread_mutex_unlock(&capture.lock);
}

struct capture_args {
	const char *output;
	int stop_fd;
};

static void *capture_loop(void *data)
{
	const struct capture_args *args = data;
	const char *option = getenv("SDCAP_DMABUF");
	dmabuf_enabled = !option || strcmp(option, "0") != 0;
	struct wl_output *target = wayland_init(args->output);
	dmabuf_enabled = dmabuf_enabled && init_dmabuf();
	if (wl_display_get_error(display)) {
		wayland_destroy();
		target = wayland_init(args->output);
	}
	struct capture_buffer ring[CAPTURE_BUFFERS] = {0};
	unsigned next = 0;
	unsigned dmabuf_failures = 0;
	bool reported_dmabuf = false;
	bool use_damage = false; /* Get an initial frame even on a static output. */

	/* One request is always in flight: as soon as a frame is ready the next
	 * capture is requested, and the finished frame is read back while the
	 * compositor works towards its next render. Requesting only after the
	 * readback made about a quarter of the frames miss a refresh. */
	struct frame_state states[2];
	struct zwlr_screencopy_frame_v1 *frames[2] = {NULL, NULL};
	double t_requests[2] = {0, 0};
	unsigned cur = 0;
	const struct capture_buffer *in_readback = NULL;

#define REQUEST(idx) do { \
		pthread_mutex_lock(&capture.lock); \
		struct capture_buffer *slot; \
		do { \
			slot = &ring[next]; \
			next = (next + 1) % CAPTURE_BUFFERS; \
		} while (slot == capture.latest.buffer || slot == capture.held || slot == in_readback); \
		pthread_mutex_unlock(&capture.lock); \
		states[idx] = (struct frame_state){.buffer = slot, .use_damage = use_damage}; \
		t_requests[idx] = now_ms(); \
		frames[idx] = zwlr_screencopy_manager_v1_capture_output(manager, 1, target); \
		zwlr_screencopy_frame_v1_add_listener(frames[idx], &frame_listener, &states[idx]); \
	} while (0)

	REQUEST(cur);
	for (;;) {
		struct frame_state *state = &states[cur];
		struct capture_buffer *buffer = state->buffer;
		bool running = wait_for_capture(frames[cur], state, args->stop_fd);
		double t_ready = now_ms();
		zwlr_screencopy_frame_v1_destroy(frames[cur]);
		frames[cur] = NULL;
		if (!running)
			break;

		if (state->reconnect) {
			/* The encoder may still hold a slot's CPU pixels. */
			for (unsigned i = 0; i < CAPTURE_BUFFERS; i++)
				destroy_wl_buffer(&ring[i]);
			wayland_destroy();
			target = wayland_init(args->output);
		}

		/* Pipeline the next request unless this one failed (then back off
		 * first) or the connection was just rebuilt. */
		unsigned other = cur ^ 1;
		bool pipelined = !state->failed && !state->reconnect;
		if (pipelined) {
			use_damage = manager_version >= 2;
			in_readback = buffer;
			REQUEST(other);
			wl_display_flush(display);
		}

		double readback_ms = 0;
		if (state->using_dmabuf) {
			if (state->failed) {
				if (++dmabuf_failures >= 2)
					dmabuf_enabled = false;
			} else {
				dmabuf_failures = 0;
				double t_readback = now_ms();
				bool readback_ok = readback_dmabuf(buffer);
				readback_ms = now_ms() - t_readback;
				if (!readback_ok) {
					dmabuf_enabled = false;
					state->failed = true;
					if (pipelined) {
						/* The queued request waits for damage; on a static
						 * output shm recovery would stall. Ask for a full
						 * frame instead. */
						zwlr_screencopy_frame_v1_destroy(frames[other]);
						frames[other] = NULL;
						use_damage = false;
						REQUEST(other);
						wl_display_flush(display);
					}
				} else if (!reported_dmabuf) {
					fprintf(stderr, "sdcap: capture via dmabuf (EGL readback) on %s\n",
						gpu.node);
					reported_dmabuf = true;
				}
			}
		}
		if (!state->failed && pixel_format(state->layout.format) < 0) {
			fprintf(stderr, "sdcap: unsupported shm format 0x%08x\n", state->layout.format);
			state->failed = true;
		}
		buffer->y_invert = state->y_invert;
		if (debug_timing) {
			static double t_last;
			fprintf(stderr,
				"sdcap: capture request->ready %.1f ms, since last %.1f ms, readback %.1f ms\n",
				t_ready - t_requests[cur], t_last ? t_ready - t_last : 0, readback_ms);
			t_last = t_ready;
		}
		publish_frame(state);
		in_readback = NULL;
		if (pipelined) {
			cur = other;
			continue;
		}
		use_damage = !state->failed && manager_version >= 2;
		if (state->failed) {
			/* Back off when the compositor keeps rejecting requests. */
			struct pollfd stop = {.fd = args->stop_fd, .events = POLLIN};
			if (poll(&stop, 1, 50) > 0)
				break;
		}
		REQUEST(cur);
	}
#undef REQUEST
	for (unsigned i = 0; i < 2; i++)
		if (frames[i])
			zwlr_screencopy_frame_v1_destroy(frames[i]);

	for (unsigned i = 0; i < CAPTURE_BUFFERS; i++)
		destroy_buffer(&ring[i]);
	destroy_gpu();
	wayland_destroy();
	return NULL;
}

static struct captured_frame take_frame(bool use_damage, uint64_t *consumed)
{
	pthread_mutex_lock(&capture.lock);
	while (!capture.sequence || (use_damage && capture.sequence == *consumed))
		pthread_cond_wait(&capture.ready, &capture.lock);
	struct captured_frame frame = capture.latest;
	capture.held = frame.buffer;
	/* Damage published while this frame is processed belongs to the next request. */
	capture.latest.damage = (struct rect){0};
	*consumed = capture.sequence;
	pthread_mutex_unlock(&capture.lock);
	return frame;
}

static void release_frame(void)
{
	pthread_mutex_lock(&capture.lock);
	capture.held = NULL;
	pthread_mutex_unlock(&capture.lock);
}

/* ---- JPEG workers ---- */

struct jpeg_worker {
	pthread_t thread;
	const struct capture_buffer *buffer;
	struct rect band;
	unsigned char *output;
	unsigned long capacity, length;
	bool pending;
};

/* Job publication and completion use this lock. Workers compress into private buffers. */
static struct {
	pthread_mutex_t lock;
	pthread_cond_t work, done;
	struct jpeg_worker *workers;
	int count, pending;
	bool stopping;
} jpeg = {
	.lock = PTHREAD_MUTEX_INITIALIZER,
	.work = PTHREAD_COND_INITIALIZER,
	.done = PTHREAD_COND_INITIALIZER,
};

static void compress_band(tjhandle tj, struct jpeg_worker *worker)
{
	const struct capture_buffer *buffer = worker->buffer;
	struct frame_layout layout = buffer->layout;
	struct rect band = worker->band;
	int width = band.x1 - band.x0, height = band.y1 - band.y0;
	int flags = TJFLAG_FASTDCT | TJFLAG_NOREALLOC;
	int row = band.y0;
	if (buffer->y_invert) {
		row = layout.height - band.y1;
		flags |= TJFLAG_BOTTOMUP;
	}
	const uint8_t *src = buffer->data + (size_t)row * layout.stride + (size_t)band.x0 * 4;
	worker->length = 0;
	unsigned long capacity = tjBufSize(width, height, subsamp);
	if (capacity > worker->capacity) {
		unsigned char *output = capacity <= INT_MAX ? tjAlloc(capacity) : NULL;
		if (!output) {
			fprintf(stderr, "sdcap: cannot allocate JPEG output buffer\n");
			return;
		}
		tjFree(worker->output);
		worker->output = output;
		worker->capacity = capacity;
	}
	unsigned long length = worker->capacity;
	if (tjCompress2(tj, src, width, layout.stride, height, pixel_format(layout.format),
			&worker->output, &length, subsamp, quality, flags) != 0) {
		fprintf(stderr, "sdcap: tjCompress2: %s\n", tjGetErrorStr2(tj));
		return;
	}
	worker->length = length;
}

static void *jpeg_worker_loop(void *data)
{
	struct jpeg_worker *worker = data;
	tjhandle tj = tjInitCompress();
	if (!tj)
		die("tjInitCompress failed");

	pthread_mutex_lock(&jpeg.lock);
	while (!jpeg.stopping) {
		if (!worker->pending) {
			pthread_cond_wait(&jpeg.work, &jpeg.lock);
			continue;
		}
		pthread_mutex_unlock(&jpeg.lock);
		compress_band(tj, worker);
		pthread_mutex_lock(&jpeg.lock);
		worker->pending = false;
		if (--jpeg.pending == 0)
			pthread_cond_signal(&jpeg.done);
	}
	pthread_mutex_unlock(&jpeg.lock);
	tjFree(worker->output);
	tjDestroy(tj);
	return NULL;
}

static void jpeg_start(void)
{
	jpeg.count = 4;
	const char *setting = getenv("SDCAP_THREADS");
	if (setting) {
		char *end;
		errno = 0;
		long count = strtol(setting, &end, 10);
		if (!errno && *end == '\0' && count > 0 && count <= INT_MAX)
			jpeg.count = count;
	}
	jpeg.workers = calloc(jpeg.count, sizeof(*jpeg.workers));
	if (!jpeg.workers)
		die("cannot allocate JPEG workers");
	for (int i = 0; i < jpeg.count; i++) {
		struct jpeg_worker *worker = &jpeg.workers[i];
		if (pthread_create(&worker->thread, NULL, jpeg_worker_loop, worker) != 0)
			die("cannot start JPEG worker");
	}
}

static void jpeg_stop(void)
{
	pthread_mutex_lock(&jpeg.lock);
	jpeg.stopping = true;
	pthread_cond_broadcast(&jpeg.work);
	pthread_mutex_unlock(&jpeg.lock);
	for (int i = 0; i < jpeg.count; i++)
		pthread_join(jpeg.workers[i].thread, NULL);
	free(jpeg.workers);
}

static int jpeg_encode(const struct capture_buffer *buffer, struct rect r)
{
	int32_t W = buffer->layout.width, H = buffer->layout.height;
	/* Diff uses buffer rows. JPEG band positions use screen rows. */
	if (buffer->y_invert) {
		int32_t y0 = H - r.y1;
		r.y1 = H - r.y0;
		r.y0 = y0;
	}
	/* Align to the 16x16 MCU grid and keep RGB565 uploads even-width at the edge. */
	r.x0 &= ~15;
	r.y0 &= ~15;
	r.x1 = (r.x1 + 15) & ~15;
	r.y1 = (r.y1 + 15) & ~15;
	if (r.x1 > W)
		r.x1 = W;
	if (r.y1 > H)
		r.y1 = H;
	if (((r.x1 - r.x0) & 1) && r.x0 > 0)
		r.x0--;

	int height = r.y1 - r.y0;
	int parts = height / MIN_BAND_HEIGHT;
	if (parts < 1)
		parts = 1;
	if (parts > jpeg.count)
		parts = jpeg.count;

	/* Distribute whole MCU rows across the bands. Only the output's clipped
	 * bottom edge can leave a partial MCU row, which belongs to the last band. */
	int rows = height / 16, y = r.y0;
	pthread_mutex_lock(&jpeg.lock);
	jpeg.pending = parts;
	for (int i = 0; i < parts; i++) {
		struct jpeg_worker *worker = &jpeg.workers[i];
		int end = i == parts - 1 ? r.y1 : y + 16 * (rows / parts + (i < rows % parts));
		worker->buffer = buffer;
		worker->band = (struct rect){r.x0, y, r.x1, end};
		worker->pending = true;
		y = end;
	}
	pthread_cond_broadcast(&jpeg.work);
	while (jpeg.pending)
		pthread_cond_wait(&jpeg.done, &jpeg.lock);
	pthread_mutex_unlock(&jpeg.lock);

	for (int i = 0; i < parts; i++) {
		if (!jpeg.workers[i].length)
			return 0;
	}
	return parts;
}

/* ---- request handling ---- */

static bool serve_request(bool use_damage, uint64_t *consumed)
{
	double wait_ms = 0, diff_ms = 0, encode_ms = 0;
	int skipped = 0, parts = 0;
	size_t h264_len = 0;
	struct captured_frame frame;
	for (;;) {
		double start = now_ms();
		frame = take_frame(use_damage, consumed);
		double taken = now_ms();
		wait_ms += taken - start;
		const struct capture_buffer *buffer = frame.buffer;
		if (!buffer)
			break;

		struct rect r = {0, 0, frame.width, frame.height};
		/* H.264 skips the pixel diff: unchanged areas cost almost nothing to encode,
		 * and the compositor only publishes frames that have damage. */
		if (!use_h264 && use_damage && prev && same_layout(prev_layout, buffer->layout) &&
		    prev_y_invert == buffer->y_invert) {
			struct rect damage = frame.damage;
			if (damage.x0 < 0) damage.x0 = 0;
			if (damage.y0 < 0) damage.y0 = 0;
			if (damage.x1 > r.x1) damage.x1 = r.x1;
			if (damage.y1 > r.y1) damage.y1 = r.y1;
			if (!empty_rect(damage))
				r = damage;
			if (!diff_rect(buffer, &r)) {
				diff_ms += now_ms() - taken;
				skipped++;
				release_frame();
				continue;
			}
		}
		if (!use_h264)
			remember_frame(buffer);
		double encoding = now_ms();
		diff_ms += encoding - taken;
		if (use_h264) {
			h264_len = h264_encode(buffer, !use_damage);
			parts = h264_len != 0;
		} else {
			parts = jpeg_encode(buffer, r);
		}
		encode_ms = now_ms() - encoding;
		release_frame();
		break;
	}

	if (debug_timing)
		fprintf(stderr, "sdcap: wait %.1f ms, diff %.1f ms (%d identical skipped), %s %.1f ms, %d parts\n",
			wait_ms, diff_ms, skipped, use_h264 ? "h264" : "jpeg", encode_ms,
			parts ? parts : 1);
	if (!parts) {
		free(prev);
		prev = NULL;
		prev_size = 0;
		bool emitted = emit(&frame, SDCF_MAGIC, NULL, 0, 0, 0, 0, 0);
		if (frame.buffer && use_h264 && !enc.ctx) {
			fprintf(stderr, "sdcap: no usable H.264 encoder\n");
			return false;
		}
		return emitted;
	}
	if (use_h264)
		return emit(&frame, SDCF_MAGIC, enc.out, h264_len, 0, 0,
			    frame.width & ~1, frame.height & ~1);

	for (int i = 0; i < parts; i++) {
		const struct jpeg_worker *worker = &jpeg.workers[i];
		struct rect band = worker->band;
		uint32_t magic = i == parts - 1 ? SDCF_MAGIC : SDCP_MAGIC;
		if (!emit(&frame, magic, worker->output, worker->length, band.x0, band.y0,
			  band.x1 - band.x0, band.y1 - band.y0))
			return false;
	}
	return true;
}

int main(int argc, char **argv)
{
	if (argc < 2) {
		fprintf(stderr, "usage: %s <output-name> [quality] [subsampling] [jpeg|h264]\n", argv[0]);
		return 2;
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

	const char *debug = getenv("SDCAP_DEBUG");
	debug_timing = debug && strcmp(debug, "1") == 0;
	signal(SIGPIPE, SIG_IGN);
	struct capture_args args = {.output = argv[1], .stop_fd = eventfd(0, EFD_CLOEXEC)};
	if (args.stop_fd < 0)
		die("eventfd failed");
	pthread_t capture_thread;
	if (pthread_create(&capture_thread, NULL, capture_loop, &args) != 0)
		die("cannot start capture thread");
	if (!use_h264)
		jpeg_start();

	uint64_t consumed = 0;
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
		if (!serve_request(cmd == 'D', &consumed))
			break;
	}
	int result;
	do {
		result = eventfd_write(args.stop_fd, 1);
	} while (result < 0 && errno == EINTR);
	if (result < 0)
		die("eventfd write failed");
	pthread_join(capture_thread, NULL);
	close(args.stop_fd);
	if (!use_h264)
		jpeg_stop();
	h264_close();
	free(enc.out);
	free(prev);
	return 0;
}
