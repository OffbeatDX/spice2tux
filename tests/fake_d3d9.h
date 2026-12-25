// Just enough of a Direct3D 9 device to test GpuVideo without a graphics card.
#pragma once
#include <windows.h>
#include <d3d9.h>

#ifdef __cplusplus
extern "C" {
#endif

enum { FAKE_WIDTH = 64, FAKE_HEIGHT = 32 };

extern volatile LONG fake_multithreaded;
extern volatile LONG fake_fail_lock;       // Fail the LockRect with this number, counting from 1.
extern volatile LONG fake_locks;           // LockRect calls so far.
extern volatile LONG fake_early_locks;     // LockRect calls made before the copy was done.
extern volatile LONG fake_other_thread;    // LockRect calls from another thread than the one that made the copy.
extern volatile LONG fake_objects;         // Surfaces and queries not released yet.

IDirect3DDevice9 *fake_device(void);
IDirect3DSurface9 *fake_target(void);
void fake_paint(IDirect3DSurface9 *surface, BYTE value);

#ifdef __cplusplus
}
#endif
