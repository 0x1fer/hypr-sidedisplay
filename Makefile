PROTO   := protocols/wlr-screencopy-unstable-v1.xml
DMABUF_PROTO ?= /usr/share/wayland-protocols/stable/linux-dmabuf/linux-dmabuf-v1.xml
GEN     := build/wlr-screencopy-unstable-v1-client-protocol.h build/wlr-screencopy-unstable-v1-protocol.c \
           build/linux-dmabuf-v1-client-protocol.h build/linux-dmabuf-v1-protocol.c
CFLAGS  ?= -O2 -Wall -Wno-unused-parameter
PKGS    := wayland-client libturbojpeg libavcodec libavutil libswscale gbm egl glesv2 libdrm

all: build/sdcap

build:
	mkdir -p build

build/wlr-screencopy-unstable-v1-client-protocol.h: $(PROTO) | build
	wayland-scanner client-header $< $@

build/wlr-screencopy-unstable-v1-protocol.c: $(PROTO) | build
	wayland-scanner private-code $< $@

build/linux-dmabuf-v1-client-protocol.h: $(DMABUF_PROTO) | build
	wayland-scanner client-header $< $@

build/linux-dmabuf-v1-protocol.c: $(DMABUF_PROTO) | build
	wayland-scanner private-code $< $@

build/sdcap: sdcap/sdcap.c $(GEN)
	$(CC) $(CFLAGS) -pthread -Ibuild -o $@ $(filter %.c,$^) \
		$$(pkg-config --cflags --libs $(PKGS))

clean:
	rm -f build/sdcap $(GEN)

.PHONY: all clean
