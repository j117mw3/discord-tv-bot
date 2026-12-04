CC ?= cc
PKG_CONFIG ?= pkg-config
CFLAGS ?= -O2
PLUGIN = libgoonflix_loudness_plugin.so

$(PLUGIN): goonflix_loudness.c
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=gnu11 -Wall -Wextra -fPIC -shared \
	  -D_GNU_SOURCE -D__PLUGIN__ -DMODULE_STRING='"goonflix_loudness"' \
	  $$($(PKG_CONFIG) --cflags vlc-plugin libebur128) $< -o $@ \
	  $(LDFLAGS) $$($(PKG_CONFIG) --libs vlc-plugin libebur128) -lm

.PHONY: clean
clean:
	rm -f $(PLUGIN)
