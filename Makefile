CC ?= cc
CXX ?= g++
MINGW_CXX ?= x86_64-w64-mingw32-g++
PYTHON ?= python3

CFLAGS := -std=gnu11 -O2 -Wall -Wextra -Werror
CXXFLAGS := -std=c++20 -O2 -Wall -Wextra -Werror
PW_CFLAGS := $(shell pkg-config --cflags libpipewire-0.3 2>/dev/null)
PW_LIBS := $(shell pkg-config --libs libpipewire-0.3 2>/dev/null)

OUT := out

.PHONY: all pipewire asio-dll dsdmo-dll wma-dll play-video-dll plugins install test clean

all: pipewire

$(OUT):
	mkdir -p $(OUT)

pipewire: $(OUT)/spice2x-pipewire

$(OUT)/spice2x-pipewire: audio/pipewire_daemon.c audio/pcm_ring.h | $(OUT)
	$(CC) $(CFLAGS) $(PW_CFLAGS) audio/pipewire_daemon.c $(PW_LIBS) -o $@

asio-dll: $(OUT)/plugins/SpicePipeWireASIO.dll

$(OUT)/plugins/SpicePipeWireASIO.dll: audio/asio_dll.cpp audio/asio_driver.h audio/pcm_clock.h audio/pcm_ring.h
	mkdir -p $(OUT)/plugins
	$(MINGW_CXX) -std=c++20 -O2 -Wall -Wextra -Werror -shared -static -s -Iaudio \
		audio/asio_dll.cpp -o $@ -luuid -lole32

dsdmo-dll: $(OUT)/plugins/dsdmo.dll

$(OUT)/plugins/dsdmo.dll: plugins/dsdmo/dsdmo.cpp plugins/dsdmo/dsdmo_dsp.h
	mkdir -p $(OUT)/plugins
	$(MINGW_CXX) -std=c++20 -O2 -Wall -Wextra -Werror -shared -static -s -Iplugins/dsdmo \
		plugins/dsdmo/dsdmo.cpp -o $@ -luuid -lole32 -ldmoguids -lstrmiids

wma-dll:
	bash plugins/wma_keysounds/build.sh

play-video-dll:
	bash plugins/play_video/build.sh

plugins: asio-dll dsdmo-dll wma-dll play-video-dll

install:
	bash install.sh

test: | $(OUT)
	$(CC) -std=c11 -O2 -Wall -Wextra -Werror -Iaudio audio/test_pcm.c -o $(OUT)/test_pcm
	$(OUT)/test_pcm
	$(CXX) $(CXXFLAGS) -Iaudio tests/test_pcm_clock.cpp -o $(OUT)/test_pcm_clock
	$(OUT)/test_pcm_clock
	PYTHONPATH=launcher $(PYTHON) -B -m unittest discover -s tests -v

clean:
	rm -rf $(OUT) launcher/spice2x_linux/__pycache__ tests/__pycache__
