PROTO   := protocols/wlr-screencopy-unstable-v1.xml
GEN     := build/wlr-screencopy-unstable-v1-client-protocol.h build/wlr-screencopy-unstable-v1-protocol.c
CFLAGS  ?= -O2 -Wall -Wno-unused-parameter
PKGS    := wayland-client libturbojpeg libavcodec libavutil libswscale

PREFIX  ?= /usr/local
LIBDIR  := $(PREFIX)/lib/hypr-sidedisplay
BINDIR  := $(PREFIX)/bin
UDEVDIR := $(PREFIX)/lib/udev/rules.d
UNITDIR := $(PREFIX)/lib/systemd/user
LICDIR  := $(PREFIX)/share/licenses/hypr-sidedisplay
DOCDIR  := $(PREFIX)/share/doc/hypr-sidedisplay

all: build/sdcap

build:
	mkdir -p build

build/wlr-screencopy-unstable-v1-client-protocol.h: $(PROTO) | build
	wayland-scanner client-header $< $@

build/wlr-screencopy-unstable-v1-protocol.c: $(PROTO) | build
	wayland-scanner private-code $< $@

build/sdcap: sdcap/sdcap.c $(GEN)
	$(CC) $(CPPFLAGS) $(CFLAGS) $(LDFLAGS) -pthread -Ibuild -o $@ sdcap/sdcap.c \
		build/wlr-screencopy-unstable-v1-protocol.c $$(pkg-config --cflags --libs $(PKGS))

# The command is a wrapper, not a symlink: sidedisplay.py looks for build/sdcap next to itself.
install: all
	install -Dm755 sidedisplay.py "$(DESTDIR)$(LIBDIR)/sidedisplay.py"
	install -Dm644 usb_aoa.py "$(DESTDIR)$(LIBDIR)/usb_aoa.py"
	install -Dm755 build/sdcap "$(DESTDIR)$(LIBDIR)/build/sdcap"
	install -d "$(DESTDIR)$(BINDIR)" "$(DESTDIR)$(UNITDIR)"
	rm -f "$(DESTDIR)$(BINDIR)/hypr-sidedisplay" "$(DESTDIR)$(UNITDIR)/hypr-sidedisplay.service"
	printf '#!/bin/sh\nexec python3 -B "%s" "$$@"\n' "$(LIBDIR)/sidedisplay.py" \
		> "$(DESTDIR)$(BINDIR)/hypr-sidedisplay"
	chmod 755 "$(DESTDIR)$(BINDIR)/hypr-sidedisplay"
	sed -e '/^# Replace /d' -e 's|^ExecStart=.*|ExecStart=$(BINDIR)/hypr-sidedisplay|' \
		contrib/hypr-sidedisplay.service > "$(DESTDIR)$(UNITDIR)/hypr-sidedisplay.service"
	chmod 644 "$(DESTDIR)$(UNITDIR)/hypr-sidedisplay.service"
	install -Dm644 udev/70-hypr-sidedisplay.rules "$(DESTDIR)$(UDEVDIR)/70-hypr-sidedisplay.rules"
	install -Dm644 LICENSE "$(DESTDIR)$(LICDIR)/LICENSE"
	install -Dm644 README.md "$(DESTDIR)$(DOCDIR)/README.md"
	install -Dm644 PROTOCOL.md "$(DESTDIR)$(DOCDIR)/PROTOCOL.md"
	install -Dm644 SECURITY.md "$(DESTDIR)$(DOCDIR)/SECURITY.md"
	install -Dm644 contrib/config.toml.example "$(DESTDIR)$(DOCDIR)/config.toml.example"

uninstall:
	rm -f "$(DESTDIR)$(BINDIR)/hypr-sidedisplay" \
		"$(DESTDIR)$(UNITDIR)/hypr-sidedisplay.service" \
		"$(DESTDIR)$(UDEVDIR)/70-hypr-sidedisplay.rules"
	rm -rf "$(DESTDIR)$(LIBDIR)" "$(DESTDIR)$(LICDIR)" "$(DESTDIR)$(DOCDIR)"

clean:
	rm -rf build

.PHONY: all install uninstall clean
