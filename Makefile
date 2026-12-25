PROTO   := protocols/wlr-screencopy-unstable-v1.xml
GEN     := build/wlr-screencopy-unstable-v1-client-protocol.h build/wlr-screencopy-unstable-v1-protocol.c
CFLAGS  ?= -O2 -Wall -Wno-unused-parameter
PKGS    := wayland-client libturbojpeg libavcodec libavutil libswscale

all: build/sdcap

build:
	mkdir -p build

build/wlr-screencopy-unstable-v1-client-protocol.h: $(PROTO) | build
	wayland-scanner client-header $< $@

build/wlr-screencopy-unstable-v1-protocol.c: $(PROTO) | build
	wayland-scanner private-code $< $@

build/sdcap: sdcap/sdcap.c $(GEN)
	$(CC) $(CFLAGS) -pthread -Ibuild -o $@ sdcap/sdcap.c build/wlr-screencopy-unstable-v1-protocol.c \
		$$(pkg-config --cflags --libs $(PKGS))

clean:
	rm -rf build

.PHONY: all clean
