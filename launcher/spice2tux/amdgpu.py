"""Opt-in AMDGPU stable profiling pstate context manager via libdrm."""
from contextlib import ExitStack, contextmanager
from ctypes import CDLL, POINTER, byref, c_int, c_uint32, c_void_p
import os
from pathlib import Path

GET_STABLE_PSTATE = 5
SET_STABLE_PSTATE = 6
PSTATE_NONE = 0
PSTATE_STANDARD = 1
PSTATE_PEAK = 4

PROFILES = {
    "standard": PSTATE_STANDARD,
    "peak": PSTATE_PEAK,
}


def _amdgpu_nodes() -> list[Path]:
    return [
        node for node in Path("/sys/class/drm").glob("renderD*")
        if (node / "device/driver").exists() and (node / "device/driver").resolve().name == "amdgpu"
    ]


def has_amdgpu() -> bool:
    """Check the bound driver without opening a device or changing its power state."""
    try:
        return bool(_amdgpu_nodes())
    except (OSError, RuntimeError):
        return False


def find_render_node() -> Path:
    nodes = _amdgpu_nodes()
    if len(nodes) != 1:
        raise RuntimeError("expected exactly one AMD render device")
    node = nodes[0]
    if (node / "device/power_dpm_force_performance_level").read_text().strip() != "auto":
        raise RuntimeError("leaving existing custom GPU power profile in place")
    return Path("/dev/dri") / node.name


def _load_libdrm():
    lib = CDLL("libdrm_amdgpu.so.1")
    u32p = POINTER(c_uint32)
    lib.amdgpu_device_initialize.argtypes = [c_int, u32p, u32p, POINTER(c_void_p)]
    lib.amdgpu_device_initialize.restype = c_int
    lib.amdgpu_device_deinitialize.argtypes = [c_void_p]
    lib.amdgpu_device_deinitialize.restype = c_int
    lib.amdgpu_cs_ctx_create.argtypes = [c_void_p, POINTER(c_void_p)]
    lib.amdgpu_cs_ctx_create.restype = c_int
    lib.amdgpu_cs_ctx_free.argtypes = [c_void_p]
    lib.amdgpu_cs_ctx_free.restype = c_int
    lib.amdgpu_cs_ctx_stable_pstate.argtypes = [c_void_p, c_uint32, c_uint32, u32p]
    lib.amdgpu_cs_ctx_stable_pstate.restype = c_int
    return lib


def _check(status: int) -> None:
    if status:
        raise OSError(abs(status), os.strerror(abs(status)))


@contextmanager
def hold_pstate(profile: str, log):
    target = PROFILES.get(profile)
    if target is None:
        raise ValueError(f"Unsupported AMDGPU pstate profile: {profile}")
    with ExitStack() as stack:
        node = find_render_node()
        lib = _load_libdrm()
        fd = os.open(node, os.O_RDWR | os.O_CLOEXEC)
        stack.callback(os.close, fd)
        major, minor = c_uint32(), c_uint32()
        device, ctx = c_void_p(), c_void_p()
        _check(lib.amdgpu_device_initialize(fd, byref(major), byref(minor), byref(device)))
        stack.callback(lib.amdgpu_device_deinitialize, device)
        _check(lib.amdgpu_cs_ctx_create(device, byref(ctx)))
        stack.callback(lib.amdgpu_cs_ctx_free, ctx)
        previous = c_uint32()
        _check(lib.amdgpu_cs_ctx_stable_pstate(ctx, GET_STABLE_PSTATE, 0, byref(previous)))
        if previous.value != PSTATE_NONE:
            raise RuntimeError("AMDGPU profiling context is already active")
        _check(lib.amdgpu_cs_ctx_stable_pstate(ctx, SET_STABLE_PSTATE, target, None))
        try:
            print(f"AMDGPU: holding {profile} profiling clocks on {node}", file=log, flush=True)
            yield
        finally:
            rc = lib.amdgpu_cs_ctx_stable_pstate(ctx, SET_STABLE_PSTATE, PSTATE_NONE, None)
            if rc:
                print(f"AMDGPU: profile release returned {rc}", file=log, flush=True)


def hold_standard_pstate(log):
    return hold_pstate("standard", log)
