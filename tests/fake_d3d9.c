// C, because only the C interface names the entries of the Direct3D tables.
#define COBJMACROS
#include "fake_d3d9.h"
#include <stdlib.h>

volatile LONG fake_multithreaded = 1, fake_fail_lock, fake_locks, fake_early_locks, fake_other_thread, fake_objects;

// GetData says a copy is still running this many times.
enum { COPY_POLLS = 3 };

typedef struct { IDirect3DSurface9 base; volatile LONG copying; DWORD thread; BYTE pixels[FAKE_WIDTH * FAKE_HEIGHT * 4]; } Surface;
typedef struct { IDirect3DQuery9 base; volatile LONG polls; Surface *surface; } Query;

static Surface *last_copy;

static ULONG WINAPI surface_release(IDirect3DSurface9 *self) {
    InterlockedDecrement(&fake_objects);
    free(self);
    return 0;
}

static HRESULT WINAPI surface_desc(IDirect3DSurface9 *self, D3DSURFACE_DESC *desc) {
    (void)self;
    ZeroMemory(desc, sizeof(*desc));
    desc->Format = D3DFMT_A8R8G8B8;
    desc->Width = FAKE_WIDTH;
    desc->Height = FAKE_HEIGHT;
    return D3D_OK;
}

static HRESULT WINAPI surface_lock(IDirect3DSurface9 *self, D3DLOCKED_RECT *map, const RECT *rect, DWORD flags) {
    Surface *surface = (Surface *)self;
    (void)rect;
    (void)flags;
    if (surface->thread != GetCurrentThreadId()) InterlockedIncrement(&fake_other_thread);
    if (surface->copying) InterlockedIncrement(&fake_early_locks);
    if (InterlockedIncrement(&fake_locks) == fake_fail_lock) return D3DERR_INVALIDCALL;
    map->Pitch = FAKE_WIDTH * 4;
    map->pBits = surface->pixels;
    return D3D_OK;
}

static HRESULT WINAPI surface_unlock(IDirect3DSurface9 *self) { (void)self; return D3D_OK; }

static IDirect3DSurface9Vtbl surface_table = {
    .Release = surface_release, .GetDesc = surface_desc, .LockRect = surface_lock, .UnlockRect = surface_unlock,
};

static ULONG WINAPI query_release(IDirect3DQuery9 *self) {
    InterlockedDecrement(&fake_objects);
    free(self);
    return 0;
}

static HRESULT WINAPI query_issue(IDirect3DQuery9 *self, DWORD flags) {
    Query *query = (Query *)self;
    if (flags != D3DISSUE_END) return D3DERR_INVALIDCALL;
    query->surface = last_copy;
    query->polls = COPY_POLLS;
    return D3D_OK;
}

static HRESULT WINAPI query_data(IDirect3DQuery9 *self, void *data, DWORD size, DWORD flags) {
    Query *query = (Query *)self;
    (void)data;
    (void)size;
    (void)flags;
    if (InterlockedDecrement(&query->polls) >= 0) return S_FALSE;
    query->surface->copying = 0;
    return S_OK;
}

static IDirect3DQuery9Vtbl query_table = { .Release = query_release, .Issue = query_issue, .GetData = query_data };

static IDirect3DSurface9 *new_surface(void) {
    Surface *surface = calloc(1, sizeof(*surface));
    surface->base.lpVtbl = &surface_table;
    InterlockedIncrement(&fake_objects);
    return &surface->base;
}

static HRESULT WINAPI device_query_interface(IDirect3DDevice9 *self, REFIID iid, void **out) {
    (void)self;
    (void)iid;
    *out = NULL;
    return E_NOINTERFACE;
}

static HRESULT WINAPI device_parameters(IDirect3DDevice9 *self, D3DDEVICE_CREATION_PARAMETERS *out) {
    (void)self;
    ZeroMemory(out, sizeof(*out));
    out->BehaviorFlags = fake_multithreaded ? D3DCREATE_MULTITHREADED : 0;
    return D3D_OK;
}

static HRESULT WINAPI device_direct3d(IDirect3DDevice9 *self, IDirect3D9 **out) {
    (void)self;
    *out = NULL;
    return D3DERR_NOTAVAILABLE;
}

static HRESULT WINAPI device_surface(IDirect3DDevice9 *self, UINT width, UINT height, D3DFORMAT format, D3DPOOL pool,
        IDirect3DSurface9 **out, HANDLE *shared) {
    (void)self; (void)width; (void)height; (void)format; (void)pool; (void)shared;
    *out = new_surface();
    return D3D_OK;
}

static HRESULT WINAPI device_copy(IDirect3DDevice9 *self, IDirect3DSurface9 *source, IDirect3DSurface9 *target) {
    (void)self;
    CopyMemory(((Surface *)target)->pixels, ((Surface *)source)->pixels, sizeof(((Surface *)target)->pixels));
    last_copy = (Surface *)target;
    last_copy->copying = 1;
    last_copy->thread = GetCurrentThreadId();
    return D3D_OK;
}

static HRESULT WINAPI device_query(IDirect3DDevice9 *self, D3DQUERYTYPE type, IDirect3DQuery9 **out) {
    Query *query;
    (void)self;
    if (type != D3DQUERYTYPE_EVENT) return D3DERR_NOTAVAILABLE;
    query = calloc(1, sizeof(*query));
    query->base.lpVtbl = &query_table;
    InterlockedIncrement(&fake_objects);
    *out = &query->base;
    return D3D_OK;
}

static IDirect3DDevice9Vtbl device_table = {
    .QueryInterface = device_query_interface, .GetCreationParameters = device_parameters,
    .GetDirect3D = device_direct3d, .CreateOffscreenPlainSurface = device_surface,
    .GetRenderTargetData = device_copy, .CreateQuery = device_query,
};
static IDirect3DDevice9 device = { &device_table };

IDirect3DDevice9 *fake_device(void) { return &device; }
IDirect3DSurface9 *fake_target(void) { return new_surface(); }
void fake_paint(IDirect3DSurface9 *surface, BYTE value) {
    FillMemory(((Surface *)surface)->pixels, sizeof(((Surface *)surface)->pixels), value);
}
