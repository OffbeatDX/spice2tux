CC ?= cc
CXX ?= g++
MINGW_CXX ?= x86_64-w64-mingw32-g++
PYTHON ?= python3

CFLAGS := -std=gnu11 -O2 -Wall -Wextra -Werror
CXXFLAGS := -std=c++20 -O2 -Wall -Wextra -Werror
PW_CFLAGS := $(shell pkg-config --cflags libpipewire-0.3 2>/dev/null)
PW_LIBS := $(shell pkg-config --libs libpipewire-0.3 2>/dev/null)

OUT := out
PLUGIN_CACHE := $(or $(XDG_CACHE_HOME),$(HOME)/.cache)/spice2tux-plugins
PCSC_FILTER := $(OUT)/libspice2tux-pcsc-filter.so

.PHONY: all pipewire pcsc-filter asio-dll dsdmo-dll d3d10warp-dll polaris-chord-dll dancerush-dll subscreen-touch-dll wma-dll play-video-dll encoder plugins install test clean

all: pipewire pcsc-filter

$(OUT):
	mkdir -p $(OUT)

pipewire: $(OUT)/spice2tux-pipewire

$(OUT)/spice2tux-pipewire: audio/pipewire_daemon.c audio/pcm_ring.h | $(OUT)
	$(CC) $(CFLAGS) $(PW_CFLAGS) audio/pipewire_daemon.c $(PW_LIBS) -o $@

pcsc-filter: $(PCSC_FILTER)

$(PCSC_FILTER): pcsc/pcsc_filter.c pcsc/pcsc_filter.h | $(OUT)
	$(CC) $(CFLAGS) -shared -fPIC pcsc/pcsc_filter.c -o $@ -ldl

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

d3d10warp-dll: $(OUT)/plugins/d3d10warp.dll

$(OUT)/plugins/d3d10warp.dll: plugins/d3d10warp/d3d10warp.cpp
	mkdir -p $(OUT)/plugins
	$(MINGW_CXX) -std=c++20 -O2 -Wall -Wextra -Werror -shared -static -s plugins/d3d10warp/d3d10warp.cpp -o $@

polaris-chord-dll: $(OUT)/plugins/SpiceXIF.dll

$(OUT)/plugins/SpiceXIF.dll: plugins/polaris_chord/polaris_chord.cpp
	mkdir -p $(OUT)/plugins
	$(MINGW_CXX) -std=c++20 -O2 -Wall -Wextra -Werror -shared -static -s \
		plugins/polaris_chord/polaris_chord.cpp -o $@ -lole32 -luser32

dancerush-dll: $(OUT)/plugins/SpiceREC.dll

$(OUT)/plugins/SpiceREC.dll: plugins/dancerush/dancerush.cpp
	mkdir -p $(OUT)/plugins
	$(MINGW_CXX) -std=c++20 -O2 -Wall -Wextra -Werror -shared -static -s \
		plugins/dancerush/dancerush.cpp -o $@ -luser32

subscreen-touch-dll: $(OUT)/plugins/SpiceTouch.dll

$(OUT)/plugins/SpiceTouch.dll: plugins/subscreen_touch/subscreen_touch.cpp
	mkdir -p $(OUT)/plugins
	$(MINGW_CXX) -std=c++20 -O2 -Wall -Wextra -Werror -shared -static -s \
		plugins/subscreen_touch/subscreen_touch.cpp -o $@ -luser32

wma-dll:
	bash plugins/wma_keysounds/build.sh

play-video-dll:
	bash plugins/play_video/build.sh

# Optional Wine test of the GPU recording queue, with a pretend graphics card and encoder.
.PHONY: test-gpu-video
test-gpu-video: play-video-dll
	mkdir -p $(OUT)/test-gpu-video
	$(MINGW_CXX:g++=gcc) -std=c11 -O2 -Wall -Wextra -Werror -c tests/fake_d3d9.c -o $(OUT)/test-gpu-video/fake_d3d9.o
	$(MINGW_CXX) $(CXXFLAGS) -static $(addprefix -I,$(wildcard $(PLUGIN_CACHE)/x264-* $(PLUGIN_CACHE)/ffmpeg-rec-*)) \
		tests/test_gpu_video.cpp plugins/play_video/gpu_video.cpp $(OUT)/test-gpu-video/fake_d3d9.o \
		-o $(OUT)/test-gpu-video/test_gpu_video.exe -lws2_32 -luuid
	wine $(OUT)/test-gpu-video/test_gpu_video.exe

encoder:
	bash encoder/build.sh

plugins: asio-dll dsdmo-dll d3d10warp-dll polaris-chord-dll dancerush-dll subscreen-touch-dll wma-dll play-video-dll encoder

install:
	bash install.sh

test: pcsc-filter | $(OUT)
	$(CC) -std=c11 -O2 -Wall -Wextra -Werror -Iaudio audio/test_pcm.c -o $(OUT)/test_pcm
	$(OUT)/test_pcm
	$(CXX) $(CXXFLAGS) -Iaudio tests/test_pcm_clock.cpp -o $(OUT)/test_pcm_clock
	$(OUT)/test_pcm_clock
	$(CC) $(CFLAGS) -shared -fPIC -Wl,-soname,libpcsclite.so.1 pcsc/mock_pcsc.c -o $(OUT)/mock_pcsc.so
	$(CC) $(CFLAGS) pcsc/test_pcsc_filter.c -o $(OUT)/test_pcsc_filter -ldl
	LD_PRELOAD=$(PCSC_FILTER) $(OUT)/test_pcsc_filter $(OUT)/mock_pcsc.so
	LD_PRELOAD=$(PCSC_FILTER):$(OUT)/mock_pcsc.so $(OUT)/test_pcsc_filter $(OUT)/mock_pcsc.so
	PYTHONPATH=launcher $(PYTHON) -B -m unittest discover -s tests -v

# Optional Wine smoke test. Keep the synthetic module out of the plugin directory.
.PHONY: test-play-video
test-play-video: play-video-dll
	mkdir -p $(OUT)/test-play-video
	$(MINGW_CXX) $(CXXFLAGS) -static -Iplugins/play_video/external/nvenc tests/test_play_video.cpp \
		-o $(OUT)/test-play-video/bm2dx.dll -lmfplat -lmf -lmfuuid -lole32 -luuid
	cp $(OUT)/plugins/record/nvEncodeAPI64.dll $(OUT)/test-play-video/
	WINEDLLOVERRIDES=nvencodeapi64=n wine $(OUT)/test-play-video/bm2dx.dll aac
	WINEDLLOVERRIDES=nvencodeapi64=n wine $(OUT)/test-play-video/bm2dx.dll 1

clean:
	rm -rf $(OUT) launcher/spice2tux/__pycache__ tests/__pycache__
