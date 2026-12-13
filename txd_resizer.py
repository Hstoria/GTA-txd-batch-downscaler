#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import csv
import fnmatch
import io
import json
import math
import multiprocessing
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

try:
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk
except ImportError:
    tk = None

__version__ = "1.6.0"

RW_STRUCT = 0x01
RW_NATIVE = 0x15
RW_DICT = 0x16
AUTOMIP, PAL8, PAL4, MIPMAP = 0x1000, 0x2000, 0x4000, 0x8000

HDR = struct.Struct("<III")
NATIVE_HDR = struct.Struct("<I4s32s32sIIHHBBBB")
FOURCC = {0x31545844: "dxt1", 0x33545844: "dxt3", 0x35545844: "dxt5"}
DXT_BY_COMP = {1: "dxt1", 3: "dxt3", 5: "dxt5"}
PIX16 = {1: "a1r5g5b5", 2: "r5g6b5", 3: "a4r4g4b4", 0xA: "x1r5g5b5"}
BYTES_PP = {"bgra8888": 4, "bgrx8888": 4, "pal8": 1, "lum8": 1}

RES = getattr(Image, "Resampling", Image)
FILTERS = {"lanczos": RES.LANCZOS, "bicubic": RES.BICUBIC, "bilinear": RES.BILINEAR,
           "box": RES.BOX, "nearest": RES.NEAREST}


class TxdError(Exception):
    pass


class Unsupported(Exception):
    pass


@dataclass
class Options:
    scale: float = 2.0
    max_size: int = 0
    size: tuple | None = None
    pot: str = "nearest"
    min_size: int = 16
    allow_upscale: bool = False
    mipmaps: str = "keep"
    filter: str = "lanczos"
    set_mip_filter: bool = False
    skip_files: tuple = ()
    skip_textures: tuple = ()
    skip_below: int = 0
    quality: str = "balanced"
    sharpen: str = "off"
    rules: tuple = ()
    mip_floor: int = 1
    mip_gamma: bool = False
    fix_npot: bool = False
    reference: str = ""
    ref_unmatched: str = "resize"
    ref_sizes: dict | None = None


@dataclass
class TexReport:
    name: str
    fmt: str
    old: tuple
    new: tuple
    old_mips: int
    new_mips: int
    status: str
    note: str = ""


@dataclass
class Summary:
    files: int = 0
    ok: int = 0
    failed: int = 0
    changed: int = 0
    skipped: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    seconds: float = 0.0
    output_dir: Path | None = None
    excluded: int = 0
    archive_in: int = 0
    archive_out: int = 0
    entries: int = 0
    rows: list = field(default_factory=list)
    reasons: dict = field(default_factory=dict)
    untouched: list = field(default_factory=list)


@dataclass
class Tex:
    platform: int
    filt: bytes
    name: bytes
    mask: bytes
    rfmt: int
    d3dfmt: int
    width: int
    height: int
    depth: int
    rtype: int
    comp: int
    palette: bytes | None
    levels: list
    tail: bytes

    @property
    def nmip(self):
        return len(self.levels)

    @property
    def tname(self):
        return self.name.split(b"\0")[0].decode("latin-1")


def read_chunks(buf, end):
    chunks, pos = [], 0
    while pos + 12 <= end:
        ctype, size, ver = HDR.unpack_from(buf, pos)
        if pos + 12 + size > end:
            raise TxdError("chunk exceeds the file size (file is corrupt or truncated)")
        chunks.append((ctype, ver, buf[pos + 12:pos + 12 + size]))
        pos += 12 + size
    return chunks, pos


def pack_chunk(ctype, ver, payload):
    return HDR.pack(ctype, len(payload), ver) + payload


def parse_native(p):
    if len(p) < NATIVE_HDR.size:
        raise TxdError("texture struct is too short")
    platform, filt, name, mask, rfmt, d3dfmt, w, h, depth, nmip, rtype, comp = NATIVE_HDR.unpack_from(p)
    pos = NATIVE_HDR.size
    pal_len = 1024 if rfmt & PAL8 else 128 if rfmt & PAL4 else 0
    palette = p[pos:pos + pal_len] if pal_len else None
    pos += pal_len
    levels = []
    for _ in range(nmip):
        if pos + 4 > len(p):
            raise TxdError("mipmap data is truncated")
        (n,) = struct.unpack_from("<I", p, pos)
        pos += 4
        if pos + n > len(p):
            raise TxdError("mipmap data is truncated")
        levels.append(p[pos:pos + n])
        pos += n
    return Tex(platform, filt, name, mask, rfmt, d3dfmt, w, h, depth, rtype, comp, palette, levels, p[pos:])


def pack_native(t):
    parts = [NATIVE_HDR.pack(t.platform, t.filt, t.name, t.mask, t.rfmt, t.d3dfmt,
                             t.width, t.height, t.depth, len(t.levels), t.rtype, t.comp)]
    if t.palette is not None:
        parts.append(t.palette)
    for lv in t.levels:
        parts += [struct.pack("<I", len(lv)), lv]
    parts.append(t.tail)
    return b"".join(parts)


def classify(t):
    if t.platform not in (8, 9):
        raise Unsupported(f"unsupported platform {t.platform} (only D3D8/D3D9 are supported)")
    if t.platform == 8:
        if t.comp in DXT_BY_COMP:
            return DXT_BY_COMP[t.comp]
        if t.comp:
            raise Unsupported(f"unsupported compression type {t.comp}")
    else:
        if t.comp & 0x02:
            raise Unsupported("cube maps are not supported")
        if t.d3dfmt in FOURCC:
            return FOURCC[t.d3dfmt]
        if t.comp & 0x08:
            raise Unsupported("unknown D3D9 compression format")
    if t.rfmt & PAL4:
        raise Unsupported("4-bit palettes are not supported")
    if t.rfmt & PAL8 and t.depth == 8 and t.palette and len(t.palette) == 1024:
        return "pal8"
    pf = (t.rfmt >> 8) & 0xF
    if t.depth == 8 and pf == 4 and not t.palette:
        return "lum8"
    if t.depth == 32:
        return "bgrx8888" if pf == 6 else "bgra8888"
    if t.depth == 16 and pf in PIX16:
        return PIX16[pf]
    raise Unsupported(f"unsupported pixel format (depth={t.depth}, format=0x{pf:X})")


def level_size(kind, w, h):
    if kind.startswith("dxt"):
        return max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * (8 if kind == "dxt1" else 16)
    return w * h * BYTES_PP.get(kind, 2)


def c565(c):
    r, g, b = (c >> 11) & 31, (c >> 5) & 63, c & 31
    return np.stack([(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], -1).astype(np.int32)


def alpha_palette(a0, a1):
    a0, a1 = a0.astype(np.int32), a1.astype(np.int32)
    p = np.zeros((a0.shape[0], 8), np.int32)
    p[:, 0], p[:, 1] = a0, a1
    m8 = a0 > a1
    for k in range(1, 7):
        p[:, 1 + k] = np.where(m8, ((7 - k) * a0 + k * a1) // 7, 0)
    for k in range(1, 5):
        p[:, 1 + k] = np.where(m8, p[:, 1 + k], ((5 - k) * a0 + k * a1) // 5)
    p[:, 6] = np.where(m8, p[:, 6], 0)
    p[:, 7] = np.where(m8, p[:, 7], 255)
    return p


def decode_dxt(data, w, h, kind):
    bw, bh = max(1, (w + 3) // 4), max(1, (h + 3) // 4)
    n = bw * bh
    bs = 8 if kind == "dxt1" else 16
    buf = np.zeros(n * bs, np.uint8)
    src = np.frombuffer(data, np.uint8, count=min(len(data), n * bs))
    buf[:len(src)] = src
    blk = buf.reshape(n, bs)
    cb = np.ascontiguousarray(blk[:, 0 if kind == "dxt1" else 8:][:, :8])
    c = cb[:, :4].copy().view("<u2")
    bits = cb[:, 4:8].copy().view("<u4")[:, 0]
    c0, c1 = c[:, 0].astype(np.int32), c[:, 1].astype(np.int32)
    p0, p1 = c565(c0), c565(c1)
    four = (c0 > c1) | (kind != "dxt1")
    pal = np.stack([p0, p1,
                    np.where(four[:, None], (2 * p0 + p1) // 3, (p0 + p1) // 2),
                    np.where(four[:, None], (p0 + 2 * p1) // 3, 0)], 1)
    idx = ((bits[:, None] >> (2 * np.arange(16)).astype(np.uint32)[None, :]) & 3).astype(np.intp)
    rgb = np.take_along_axis(pal, idx[:, :, None], axis=1)
    if kind == "dxt1":
        a = np.where((~four)[:, None] & (idx == 3), 0, 255)
    elif kind == "dxt3":
        ab = blk[:, :8]
        a = np.stack([ab & 15, ab >> 4], -1).reshape(n, 16).astype(np.int32) * 17
    else:
        bits6 = np.zeros(n, np.uint64)
        for k in range(6):
            bits6 |= blk[:, 2 + k].astype(np.uint64) << np.uint64(8 * k)
        ai = ((bits6[:, None] >> (3 * np.arange(16, dtype=np.uint64))[None, :]) & np.uint64(7)).astype(np.intp)
        a = np.take_along_axis(alpha_palette(blk[:, 0], blk[:, 1]), ai, axis=1)
    px = np.concatenate([rgb, a[:, :, None]], 2).astype(np.uint8)
    img = px.reshape(bh, bw, 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(bh * 4, bw * 4, 4)
    return np.ascontiguousarray(img[:h, :w])


def expand5(x):
    return (x << 3) | (x >> 2)


def decode_texture(t, kind):
    w, h, data = t.width, t.height, t.levels[0]
    if kind.startswith("dxt"):
        return decode_dxt(data, w, h, kind)
    if kind in ("bgra8888", "bgrx8888"):
        out = np.frombuffer(data, np.uint8, count=w * h * 4).reshape(h, w, 4)[..., [2, 1, 0, 3]].copy()
        if kind == "bgrx8888":
            out[..., 3] = 255
        return out
    if kind == "pal8":
        pal = np.frombuffer(t.palette, np.uint8).reshape(256, 4)
        return pal[np.frombuffer(data, np.uint8, count=w * h).reshape(h, w)]
    if kind == "lum8":
        lum = np.frombuffer(data, np.uint8, count=w * h).reshape(h, w)
        return np.dstack([lum, lum, lum, np.full_like(lum, 255)])
    v = np.frombuffer(data, "<u2", count=w * h).reshape(h, w).astype(np.int32)
    if kind == "r5g6b5":
        g = (v >> 5) & 63
        r, g, b, a = expand5((v >> 11) & 31), (g << 2) | (g >> 4), expand5(v & 31), np.full_like(v, 255)
    elif kind == "a4r4g4b4":
        a, r, g, b = (((v >> s) & 15) * 17 for s in (12, 8, 4, 0))
    else:
        r, g, b = expand5((v >> 10) & 31), expand5((v >> 5) & 31), expand5(v & 31)
        a = ((v >> 15) & 1) * 255 if kind == "a1r5g5b5" else np.full_like(v, 255)
    return np.stack([r, g, b, a], -1).astype(np.uint8)


def quant565(e):
    r5 = np.clip(np.rint(e[:, 0] * (31 / 255)), 0, 31).astype(np.int32)
    g6 = np.clip(np.rint(e[:, 1] * (63 / 255)), 0, 63).astype(np.int32)
    b5 = np.clip(np.rint(e[:, 2] * (31 / 255)), 0, 31).astype(np.int32)
    dec = np.stack([expand5(r5), (g6 << 2) | (g6 >> 4), expand5(b5)], -1).astype(np.float32)
    return (r5 << 11) | (g6 << 5) | b5, dec


def select_indices(rgb, w, e0, e1, mode3):
    c0, d0 = quant565(e0)
    c1, d1 = quant565(e1)
    swap = np.where(mode3, c0 > c1, c0 < c1)
    c0, c1 = np.where(swap, c1, c0), np.where(swap, c0, c1)
    s = swap[:, None]
    d0, d1 = np.where(s, d1, d0), np.where(s, d0, d1)
    m3 = mode3[:, None]
    pal = np.stack([d0, d1, np.where(m3, (d0 + d1) * 0.5, (2 * d0 + d1) / 3), (d0 + 2 * d1) / 3], 1)
    pn = (pal * pal).sum(-1)
    pn[:, 3] += np.where(mode3, np.float32(1e12), np.float32(0))
    score = pn[:, None, :] - 2 * np.matmul(rgb, pal.transpose(0, 2, 1))
    idx = score.argmin(2)
    best = np.take_along_axis(score, idx[:, :, None], 2)[:, :, 0] + (rgb * rgb).sum(-1)
    idx = np.where((c0 == c1)[:, None] & ~m3, 0, idx)
    idx = np.where(m3 & (w == 0), 3, idx)
    return c0, c1, idx, (np.maximum(best, 0) * w).sum(1), d0, d1


def refine_endpoints(rgb, w, idx, mode3, d0, d1):
    t4 = np.array([1, 0, 2 / 3, 1 / 3], np.float32)
    t3 = np.array([1, 0, 0.5, 0], np.float32)
    a = np.where(mode3[:, None], t3[idx], t4[idx])
    b = 1 - a
    a11, a22, a12 = (w * a * a).sum(1), (w * b * b).sum(1), (w * a * b).sum(1)
    b1 = (w[..., None] * a[..., None] * rgb).sum(1)
    b2 = (w[..., None] * b[..., None] * rgb).sum(1)
    det = a11 * a22 - a12 * a12
    ok = det > 1e-4
    sd = np.where(ok, det, 1.0)[:, None]
    x0 = (b1 * a22[:, None] - b2 * a12[:, None]) / sd
    x1 = (b2 * a11[:, None] - b1 * a12[:, None]) / sd
    ok = ok[:, None]
    return (np.clip(np.where(ok, x0, d0), 0, 255).astype(np.float32),
            np.clip(np.where(ok, x1, d1), 0, 255).astype(np.float32))


def encode_flat_blocks(color, weight, mode3):
    n = len(color)
    code = np.where(weight > 0, quant565(color.astype(np.float32))[0], 0)
    bits = np.where(mode3 & (weight == 0), np.uint32(0xFFFFFFFF), np.uint32(0))
    out = np.empty((n, 8), np.uint8)
    out[:, 0:2] = out[:, 2:4] = np.ascontiguousarray(code.astype("<u2")).view(np.uint8).reshape(n, 2)
    out[:, 4:8] = np.ascontiguousarray(bits.astype("<u4")).view(np.uint8).reshape(n, 4)
    return out


def encode_color_blocks(rgb, w, mode3, rounds=2):
    flat = (w > 0).all(1) & (rgb == rgb[:, :1]).all((1, 2)) | (w == 0).all(1)
    if flat.any():
        out = np.empty((rgb.shape[0], 8), np.uint8)
        if not flat.all():
            out[~flat] = encode_color_blocks(rgb[~flat], w[~flat], mode3[~flat], rounds)
        out[flat] = encode_flat_blocks(rgb[flat, 0], w[flat, 0], mode3[flat])
        return out
    n = rgb.shape[0]
    wsum = w.sum(1)
    mean = (rgb * w[..., None]).sum(1) / np.maximum(wsum, 1)[:, None]
    d = (rgb - mean[:, None, :]) * w[..., None]
    cov = np.einsum("npi,npj->nij", d, d)
    live = w[..., None] > 0
    v = (np.where(live, rgb, 0).max(1) - np.where(live, rgb, 255).min(1)).astype(np.float32)
    v[(v * v).sum(1) < 1e-6] = 1.0
    for _ in range(4):
        v = np.einsum("nij,nj->ni", cov, v)
        m = np.abs(v).max(1, keepdims=True)
        v = np.where(m > 1e-9, v / np.maximum(m, 1e-9), 1.0)
    v /= np.maximum(np.sqrt((v * v).sum(1, keepdims=True)), 1e-9)
    t = np.einsum("npc,nc->np", rgb - mean[:, None, :], v)
    has = wsum > 0
    tmax = np.where(has, np.where(w > 0, t, -1e9).max(1), 0)
    tmin = np.where(has, np.where(w > 0, t, 1e9).min(1), 0)
    e0 = np.clip(mean + v * tmax[:, None], 0, 255).astype(np.float32)
    e1 = np.clip(mean + v * tmin[:, None], 0, 255).astype(np.float32)
    c0, c1, idx, err, d0, d1 = select_indices(rgb, w, e0, e1, mode3)
    for _ in range(rounds):
        x0, x1 = refine_endpoints(rgb, w, idx, mode3, d0, d1)
        r = select_indices(rgb, w, x0, x1, mode3)
        better = r[3] < err
        if not better.any():
            break
        c0, c1 = np.where(better, r[0], c0), np.where(better, r[1], c1)
        idx = np.where(better[:, None], r[2], idx)
        err = np.where(better, r[3], err)
        d0, d1 = np.where(better[:, None], r[4], d0), np.where(better[:, None], r[5], d1)
    out = np.empty((n, 8), np.uint8)
    out[:, 0:2] = np.ascontiguousarray(c0.astype("<u2")).view(np.uint8).reshape(n, 2)
    out[:, 2:4] = np.ascontiguousarray(c1.astype("<u2")).view(np.uint8).reshape(n, 2)
    bits = (idx.astype(np.uint32) << (2 * np.arange(16)).astype(np.uint32)[None, :]).sum(1, dtype=np.uint32)
    out[:, 4:8] = np.ascontiguousarray(bits.astype("<u4")).view(np.uint8).reshape(n, 4)
    return out


def encode_alpha4(al):
    a4 = np.rint(al.astype(np.float32) * (15 / 255)).astype(np.uint8).reshape(-1, 8, 2)
    return a4[:, :, 0] | (a4[:, :, 1] << 4)


def encode_alpha5(al):
    a = al.astype(np.int32)
    af = a.astype(np.float32)
    mid = (a > 0) & (a < 255)
    has = mid.any(1)
    lo_mid = np.where(has, np.where(mid, a, 255).min(1), 0)
    hi_mid = np.where(has, np.where(mid, a, 0).max(1), 0)
    best = None
    for a0, a1 in ((a.max(1), a.min(1)), (lo_mid, hi_mid)):
        pal = alpha_palette(a0, a1).astype(np.float32)
        dd = np.abs(af[:, :, None] - pal[:, None, :])
        idx = dd.argmin(2)
        err = (np.take_along_axis(dd, idx[:, :, None], 2)[:, :, 0] ** 2).sum(1)
        cur = (a0, a1, idx, err)
        if best is None:
            best = cur
        else:
            sel = cur[3] < best[3]
            best = tuple(np.where(sel[:, None] if x.ndim == 2 else sel, x, y) for x, y in zip(cur, best))
    a0, a1, idx, _ = best
    out = np.empty((len(a0), 8), np.uint8)
    out[:, 0], out[:, 1] = a0, a1
    bits = (idx.astype(np.uint64) << (3 * np.arange(16, dtype=np.uint64))[None, :]).sum(1, dtype=np.uint64)
    for k in range(6):
        out[:, 2 + k] = ((bits >> np.uint64(8 * k)) & np.uint64(0xFF)).astype(np.uint8)
    return out


def encode_dxt(arr, kind, rounds=2):
    h, w = arr.shape[:2]
    bw, bh = max(1, (w + 3) // 4), max(1, (h + 3) // 4)
    if (bh * 4, bw * 4) != (h, w):
        arr = np.pad(arr, ((0, bh * 4 - h), (0, bw * 4 - w), (0, 0)), mode="edge")
    blocks = arr.reshape(bh, 4, bw, 4, 4).transpose(0, 2, 1, 3, 4).reshape(-1, 16, 4)
    out = np.empty((len(blocks), 8 if kind == "dxt1" else 16), np.uint8)
    step = 16384
    for s in range(0, len(blocks), step):
        b = blocks[s:s + step]
        rgb, al = b[:, :, :3].astype(np.float32), b[:, :, 3]
        if kind == "dxt1":
            trans = al < 128
            out[s:s + step] = encode_color_blocks(rgb, (~trans).astype(np.float32), trans.any(1), rounds)
        else:
            out[s:s + step, 8:] = encode_color_blocks(rgb, (al > 0).astype(np.float32), np.zeros(len(b), bool), rounds)
            out[s:s + step, :8] = encode_alpha4(al) if kind == "dxt3" else encode_alpha5(al)
    return out.tobytes()


def quantize_palette(rgba):
    quant = getattr(Image, "Quantize", Image)
    dither = getattr(Image, "Dither", Image)
    im = Image.fromarray(rgba)
    if rgba[..., 3].min() == 255:
        q = im.convert("RGB").quantize(colors=256, method=quant.MEDIANCUT, dither=dither.NONE)
    else:
        q = im.quantize(colors=256, method=quant.FASTOCTREE, dither=dither.NONE)
    idx = np.asarray(q).reshape(-1)
    flat = rgba.reshape(-1, 4).astype(np.float64)
    cnt = np.bincount(idx, minlength=256).astype(np.float64)
    pal = np.stack([np.bincount(idx, weights=flat[:, c], minlength=256) for c in range(4)], 1)
    used = cnt > 0
    pal[used] /= cnt[used, None]
    return np.clip(np.rint(pal), 0, 255).astype(np.uint8)


def map_to_palette(arr, pal):
    flat = arr.reshape(-1, 4).astype(np.float32)
    palf = pal.astype(np.float32)
    pn = (palf ** 2).sum(1)
    out = np.empty(len(flat), np.uint8)
    step = 8192
    for s in range(0, len(flat), step):
        out[s:s + step] = (pn[None, :] - 2 * (flat[s:s + step] @ palf.T)).argmin(1)
    return out.tobytes()


def encode_level(kind, arr, pal=None, rounds=2):
    if kind.startswith("dxt"):
        return encode_dxt(arr, kind, rounds)
    if kind == "pal8":
        return map_to_palette(arr, pal)
    if kind == "lum8":
        return np.rint(arr[..., :3].astype(np.float32) @ np.array([0.299, 0.587, 0.114], np.float32)).astype(np.uint8).tobytes()
    if kind in ("bgra8888", "bgrx8888"):
        out = arr[..., [2, 1, 0, 3]].copy()
        if kind == "bgrx8888":
            out[..., 3] = 255
        return out.tobytes()
    r, g, b, a = (arr[..., i].astype(np.float32) for i in range(4))
    q5 = lambda x: np.rint(x * (31 / 255)).astype(np.int32)
    q4 = lambda x: np.rint(x * (15 / 255)).astype(np.int32)
    if kind == "r5g6b5":
        v = (q5(r) << 11) | (np.rint(g * (63 / 255)).astype(np.int32) << 5) | q5(b)
    elif kind == "a4r4g4b4":
        v = (q4(a) << 12) | (q4(r) << 8) | (q4(g) << 4) | q4(b)
    else:
        alpha = (a >= 128).astype(np.int32) if kind == "a1r5g5b5" else 1
        v = (alpha << 15) | (q5(r) << 10) | (q5(g) << 5) | q5(b)
    return v.astype("<u2").tobytes()


def snap(v, mode):
    v = max(1.0, v)
    if mode == "off":
        return int(round(v))
    lg = math.log2(v)
    return 2 ** int({"nearest": round(lg), "down": math.floor(lg + 1e-9), "up": math.ceil(lg - 1e-9)}[mode])


def pot_floor(v):
    return 2 ** int(math.floor(math.log2(max(1, v))))


def target_size(w, h, kind, o):
    if o.size:
        tw, th = o.size
    else:
        f = o.max_size / max(w, h) if o.max_size else 1.0 / o.scale
        if f >= 1.0 and not o.allow_upscale:
            return w, h
        if f < 1.0:
            f = max(f, min(1.0, o.min_size / min(w, h)))
        if abs(f - 1.0) < 1e-9:
            return w, h
        tw, th = w * f, h * f
    tw, th = snap(tw, o.pot), snap(th, o.pot)
    if o.pot == "off" and kind.startswith("dxt"):
        tw, th = (max(4, round(v / 4) * 4) for v in (tw, th))
    if not o.allow_upscale:
        tw, th = (v if v <= lim else (lim if o.pot == "off" else pot_floor(lim)) for v, lim in ((tw, w), (th, h)))
    return int(tw), int(th)


def full_levels(w, h):
    return 1 + int(math.floor(math.log2(max(1, w, h))))


def level_dims(w, h, n):
    return [(max(1, w >> i), max(1, h >> i)) for i in range(n)]


def mip_count(w, h, floor):
    n = 1
    while max(w, h) > max(1, floor):
        w, h = max(1, w // 2), max(1, h // 2)
        n += 1
    return n


def apply_mip_flags(t, n, o, had_mips=False):
    cleared = o.mipmaps == "remove" or had_mips
    if n > 1:
        t.rfmt = (t.rfmt | MIPMAP) & ~AUTOMIP
        if o.set_mip_filter and t.filt[0] in (0, 2):
            t.filt = bytes([6]) + t.filt[1:]
    elif cleared:
        t.rfmt &= ~(MIPMAP | AUTOMIP)
    else:
        return
    if t.platform == 9 and (n > 1 or cleared):
        t.comp &= ~0x04


QUALITY_ROUNDS = {"fast": 0, "balanced": 2, "high": 4}
SHARPEN = {"off": None, "light": (0.6, 40), "medium": (0.8, 80), "strong": (1.0, 130)}
RULE_RE = re.compile(r"^\s*(?P<pat>[^=]+?)\s*=\s*(?P<val>.+?)\s*$")


def matches(name, patterns):
    name = name.lower()
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def parse_patterns(text):
    return tuple(p.strip().lower() for p in re.split(r"[,;\n]", text) if p.strip())


def parse_rules(text):
    rules = []
    for part in re.split(r"[;\n]", text):
        if not part.strip():
            continue
        m = RULE_RE.match(part)
        value = m["val"].lower().replace(" ", "") if m else ""
        if not m:
            raise ValueError(f"Invalid rule '{part.strip()}'. Use pattern=value, for example vehicle*.txd=2x")
        if value in ("keep", "skip"):
            rules.append((m["pat"].lower(), "keep", 0.0))
        elif re.fullmatch(r"\d+(\.\d+)?x", value) and float(value[:-1]) > 0:
            rules.append((m["pat"].lower(), "scale", float(value[:-1])))
        elif re.fullmatch(r"\d+(px)?", value) and int(value.removesuffix("px")) > 0:
            rules.append((m["pat"].lower(), "max", float(value.removesuffix("px"))))
        else:
            raise ValueError(f"Invalid value '{m['val']}' in rule '{part.strip()}'. Use 2x, 1.5x, 512px or keep")
    return tuple(rules)


REF_INDEX = None
REF_KEY = None


def texture_dims(data):
    dims = {}
    if len(data) < 12 or HDR.unpack_from(data, 0)[0] != RW_DICT:
        return dims
    size = min(HDR.unpack_from(data, 0)[1], len(data) - 12)
    body = data[12:12 + size]
    try:
        chunks = read_chunks(body, len(body))[0]
    except (TxdError, struct.error):
        return dims
    for ctype, _, payload in chunks:
        if ctype == RW_NATIVE and len(payload) >= 12 + NATIVE_HDR.size and HDR.unpack_from(payload, 0)[0] == RW_STRUCT:
            fields = NATIVE_HDR.unpack_from(payload, 12)
            dims[fields[2].split(b"\0")[0].decode("latin-1").lower()] = (fields[6], fields[7])
    return dims


def build_reference_index(path):
    path = Path(path)
    index = {}

    def add(name, data):
        if name.lower().endswith(".txd"):
            dims = texture_dims(data)
            if dims:
                index[name.lower()] = dims

    sources = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.suffix.lower() in (".txd", ".img"))
    for source in sources:
        if source.suffix.lower() == ".img":
            for entry in read_img_directory(source):
                add(entry.name, trim_txd(read_img_entry(source, entry)))
        elif source.suffix.lower() == ".txd":
            add(source.name, source.read_bytes())
    if not index:
        raise TxdError("no textures were found in the reference (use a folder of .txd files or an .img archive)")
    return index


def ensure_reference(path):
    global REF_INDEX, REF_KEY
    if not path:
        REF_INDEX = REF_KEY = None
        return None
    p = Path(path)
    if not p.exists():
        raise TxdError(f"reference not found: {p}")
    key = (str(p.resolve()), p.stat().st_mtime_ns)
    if REF_INDEX is None or REF_KEY != key:
        index = build_reference_index(p)
        REF_INDEX, REF_KEY = index, key
    return REF_INDEX


def options_for(o, name):
    eff = rules_for(o, name)
    if eff is None or not eff.reference or REF_INDEX is None:
        return eff
    entry = REF_INDEX.get(name.lower())
    if entry is None:
        return None if eff.ref_unmatched == "keep" else eff
    return replace(eff, ref_sizes=entry)


def rules_for(o, name):
    lowered = name.lower()
    if any(":" in p for p in o.skip_textures):
        plain = tuple(p for p in o.skip_textures if ":" not in p)
        scoped = tuple(p.split(":", 1)[1] for p in o.skip_textures
                       if ":" in p and fnmatch.fnmatchcase(lowered, p.split(":", 1)[0]))
        o = replace(o, skip_textures=plain + scoped)
    for pattern, kind, value in o.rules:
        if fnmatch.fnmatchcase(lowered, pattern):
            if kind == "keep":
                return None
            if kind == "scale":
                return replace(o, scale=value, max_size=0, size=None, rules=())
            return replace(o, max_size=int(value), size=None, rules=())
    return o


LINEAR = ((np.arange(256, dtype=np.float32) / 255.0) ** 2.2).astype(np.float32)


def has_alpha(arr):
    return bool(arr[..., 3].min() < 255)


def resize_rgba(arr, size, resample):
    img = Image.fromarray(arr)
    if has_alpha(arr):
        return np.asarray(img.convert("RGBa").resize(size, resample).convert("RGBA"))
    return np.asarray(img.resize(size, resample))


def next_mip(arr, gamma):
    h, w = arr.shape[:2]
    nh, nw = max(1, h // 2), max(1, w // 2)
    sy, sx = (2 if h > 1 else 1), (2 if w > 1 else 1)
    translucent = has_alpha(arr)
    if h % sy or w % sx or not (gamma or translucent):
        return resize_rgba(arr, (nw, nh), RES.BOX)
    rgb = (LINEAR[arr[..., :3]] if gamma else arr[..., :3].astype(np.float32)).reshape(nh, sy, nw, sx, 3)
    a = arr[..., 3].astype(np.float32).reshape(nh, sy, nw, sx)
    alpha = a.sum((1, 3))
    color = rgb.sum((1, 3)) / (sy * sx)
    if translucent:
        weighted = (rgb * a[..., None]).sum((1, 3)) / np.maximum(alpha, 1e-6)[..., None]
        color = np.where(alpha[..., None] > 0, weighted, color)
    if gamma:
        color = 255.0 * np.power(color, 1 / 2.2)
    out = np.empty((nh, nw, 4), np.uint8)
    out[..., :3] = np.clip(color + 0.5, 0, 255)
    out[..., 3] = np.clip(alpha / (sy * sx) + 0.5, 0, 255)
    return out


def fix_npot_size(w, h, ow, oh, o):
    def one(v, limit):
        if v & (v - 1) == 0:
            return v
        r = snap(v, o.pot)
        return r if r <= limit or o.allow_upscale else pot_floor(limit)
    return one(w, ow), one(h, oh)


def sharpen_rgba(arr, level):
    params = SHARPEN[level]
    if not params:
        return arr
    rgb = Image.fromarray(arr).convert("RGB").filter(
        ImageFilter.UnsharpMask(radius=params[0], percent=params[1], threshold=1))
    return np.dstack([np.asarray(rgb), arr[..., 3]])


def trim_txd(raw):
    if len(raw) >= 12:
        ctype, size, _ = HDR.unpack_from(raw, 0)
        if ctype == RW_DICT and 12 + size <= len(raw):
            return raw[:12 + size]
    return raw


def list_textures(data):
    if len(data) < 12 or HDR.unpack_from(data, 0)[0] != RW_DICT:
        raise TxdError("not a TXD file (dictionary chunk 0x16 not found)")
    size = min(HDR.unpack_from(data, 0)[1], len(data) - 12)
    body = data[12:12 + size]
    textures = []
    for ctype, _, payload in read_chunks(body, len(body))[0]:
        if ctype != RW_NATIVE:
            continue
        sub = read_chunks(payload, len(payload))[0]
        if sub and sub[0][0] == RW_STRUCT:
            try:
                textures.append(parse_native(sub[0][2]))
            except (TxdError, struct.error):
                pass
    return textures


def check_texture(t, kind):
    if not 1 <= len(t.levels) <= full_levels(t.width, t.height):
        raise TxdError("invalid mip count")
    for level, (w, h) in zip(t.levels, level_dims(t.width, t.height, len(t.levels))):
        if len(level) != level_size(kind, w, h):
            raise TxdError("mip level size mismatch")
    if kind == "pal8" and len(t.palette or b"") != 1024:
        raise TxdError("invalid palette")


@dataclass
class Plan:
    kind: str | None
    size: tuple
    mips: int
    state: str
    note: str = ""
    resized: bool = False
    noop: bool = False


def plan_texture(t, o):
    w, h = t.width, t.height
    if matches(t.tname, o.skip_textures):
        return Plan(None, (w, h), t.nmip, "excluded", "excluded by pattern", noop=True)
    try:
        kind = classify(t)
    except Unsupported as e:
        return Plan(None, (w, h), t.nmip, "skipped", str(e), noop=True)
    if not t.levels or w < 1 or h < 1 or len(t.levels[0]) < level_size(kind, w, h):
        return Plan(None, (w, h), t.nmip, "skipped", "base level data is incomplete", noop=True)
    keep_size = bool(o.skip_below) and max(w, h) < o.skip_below
    ref = o.ref_sizes.get(t.tname.lower()) if o.ref_sizes is not None and not keep_size else None
    why = ""
    if keep_size:
        tw, th = w, h
    elif ref:
        tw, th = ref
        if (tw > w or th > h) and not o.allow_upscale:
            tw, th, why = w, h, "kept: the reference size is larger"
    elif o.ref_sizes is not None and o.ref_unmatched == "keep":
        tw, th, why = w, h, "kept: not in the reference"
    else:
        tw, th = target_size(w, h, kind, o)
    if o.fix_npot and o.pot != "off" and not keep_size and not ref and not why:
        tw, th = fix_npot_size(tw, th, w, h, o)
    resized = (tw, th) != (w, h)
    full_n = mip_count(tw, th, o.mip_floor)
    if o.mipmaps == "remove":
        n_new = 1
    elif o.mipmaps == "add":
        n_new = full_n
    elif t.nmip > 1:
        n_new = full_n if resized else min(t.nmip, full_n)
    else:
        n_new = 1
    noop = not resized and n_new == t.nmip
    note = ""
    if not resized:
        if why:
            note = why
        elif ref:
            note = "kept: already matches the reference size"
        elif keep_size:
            note = f"kept: smaller than {o.skip_below} px"
        elif min(w, h) <= o.min_size:
            note = f"kept: already at the minimum size ({o.min_size} px)"
        else:
            note = "kept: already at or below the target size"
    return Plan(kind, (tw, th), n_new, "ok", note, resized, noop)


def convert_texture(t, o):
    plan = plan_texture(t, o)
    w, h = t.width, t.height
    rep = TexReport(t.tname, plan.kind or "?", (w, h), (w, h), t.nmip, t.nmip,
                    "skipped" if plan.state == "skipped" else "unchanged", plan.note)
    if plan.noop:
        return None, rep
    kind, (tw, th), n_new = plan.kind, plan.size, plan.mips
    if not plan.resized and n_new <= t.nmip:
        new = replace(t, levels=t.levels[:n_new])
        apply_mip_flags(new, n_new, o, t.nmip > 1)
        return new, replace(rep, new_mips=n_new, status="modified")

    rounds = QUALITY_ROUNDS[o.quality]
    rgba = decode_texture(t, kind)
    if plan.resized:
        base = sharpen_rgba(resize_rgba(rgba, (tw, th), FILTERS[o.filter]), o.sharpen)
    else:
        base = rgba
    pal = None
    if kind == "pal8":
        pal = quantize_palette(base) if plan.resized else np.frombuffer(t.palette, np.uint8).reshape(256, 4)
    current = base
    levels = []
    for i in range(n_new):
        if i == 0:
            levels.append(encode_level(kind, base, pal, rounds) if plan.resized else t.levels[0])
        else:
            current = next_mip(current, o.mip_gamma)
            levels.append(encode_level(kind, current, pal, rounds))
    new = replace(t, width=tw, height=th, levels=levels,
                  palette=pal.tobytes() if kind == "pal8" and plan.resized else t.palette)
    try:
        check_texture(new, kind)
    except TxdError as e:
        return None, replace(rep, status="skipped", note=f"verification failed: {e}")
    apply_mip_flags(new, n_new, o, t.nmip > 1)
    return new, replace(rep, new=(tw, th), new_mips=n_new, status="modified")


def convert_native(payload, o):
    kids, used = read_chunks(payload, len(payload))
    if not kids or kids[0][0] != RW_STRUCT:
        raise TxdError("texture struct not found")
    try:
        tex = parse_native(kids[0][2])
    except (TxdError, struct.error) as e:
        raw = kids[0][2][8:40].split(b"\0")[0].decode("latin-1") if len(kids[0][2]) >= 40 else "?"
        return payload, TexReport(raw or "?", "?", (0, 0), (0, 0), 0, 0, "skipped", str(e))
    new, rep = convert_texture(tex, o)
    if new is None:
        return payload, rep
    out = pack_chunk(RW_STRUCT, kids[0][1], pack_native(new))
    out += b"".join(pack_chunk(*k) for k in kids[1:])
    return out + payload[used:], rep


def convert_txd(data, o):
    if len(data) < 12:
        raise TxdError("file is too small")
    ctype, size, ver = HDR.unpack_from(data, 0)
    if ctype != RW_DICT:
        raise TxdError("not a TXD file (dictionary chunk 0x16 not found)")
    size = min(size, len(data) - 12)
    body, trailing = data[12:12 + size], data[12 + size:]
    kids, used = read_chunks(body, len(body))
    out, reports = [], []
    for ctype_k, ver_k, payload in kids:
        if ABORT is not None and ABORT.is_set():
            raise Cancelled
        if ctype_k == RW_NATIVE:
            try:
                payload, rep = convert_native(payload, o)
            except (TxdError, struct.error) as e:
                rep = TexReport("?", "?", (0, 0), (0, 0), 0, 0, "skipped", str(e))
            reports.append(rep)
        out.append(pack_chunk(ctype_k, ver_k, payload))
    if not any(r.status == "modified" for r in reports):
        return data, reports
    out.append(body[used:])
    result = pack_chunk(RW_DICT, ver, b"".join(out)) + trailing
    before, after = list_textures(data), list_textures(result)
    if [t.tname for t in before] != [t.tname for t in after]:
        raise TxdError("verification failed: the rebuilt dictionary does not match the original")
    return result, reports


IMG_SECTOR = 2048
IMG_ENTRY = struct.Struct("<IHH24s")
IMG_ENTRY_V1 = struct.Struct("<II24s")
REPORT_HEADER = ("source", "texture", "format", "old_width", "old_height", "new_width", "new_height",
                 "old_mips", "new_mips", "status", "note")


class Cancelled(Exception):
    pass


@dataclass
class ImgEntry:
    name: str
    raw: bytes
    offset: int
    size: int


def fmt_size(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} GB"


def entries_text(n):
    return f"{n} {'entry' if n == 1 else 'entries'}"


def plural(n, word, suffix="s"):
    return f"{n} {word}" + ("" if n == 1 else suffix)


def percent_smaller(before, after):
    change = (1 - after / before) * 100 if before else 0.0
    return f"{abs(change):.0f}% {'smaller' if change >= 0 else 'larger'}"


def auto_jobs():
    cores = os.cpu_count() or 2
    return cores - 1 if cores >= 4 else cores


def resolve_jobs(jobs, tasks):
    return max(1, min(jobs or auto_jobs(), tasks, 61))


def lower_priority():
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
        else:
            os.nice(5)
    except Exception:
        pass


ABORT = None
CANCELLED = "cancelled"


def worker_init(event, index):
    global ABORT, REF_INDEX
    ABORT = event
    REF_INDEX = index
    lower_priority()


def abort_event():
    global ABORT
    if ABORT is None:
        ABORT = multiprocessing.Event()
    return ABORT


def make_pool(jobs):
    return ProcessPoolExecutor(max_workers=jobs, initializer=worker_init,
                               initargs=(abort_event(), REF_INDEX))


def watch_cancel(cancel, abort, finished):
    while not finished.wait(0.05):
        if cancel.is_set():
            abort.set()
            return


def find_txds(root, recursive, exclude_dir=None, skip=()):
    if root.is_file():
        return [root], []
    paths = root.rglob("*") if recursive else root.glob("*")
    found = [p for p in paths if p.is_file() and p.suffix.lower() == ".txd"
             and not (exclude_dir and exclude_dir in p.parents)]
    kept = sorted(p for p in found if not matches(p.name, skip))
    return kept, sorted(p for p in found if matches(p.name, skip))


def find_backups(root, recursive=False):
    paths = root.rglob("*") if recursive else root.glob("*")
    return sorted(p for p in paths if p.is_file() and p.name.lower().endswith((".txd.bak", ".img.bak", ".dir.bak")))


def restore_backups(root, recursive=False):
    restored = 0
    for bak in find_backups(root, recursive):
        os.replace(bak, bak.with_name(bak.name[:-4]))
        restored += 1
    return restored


def write_report(path, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(REPORT_HEADER)
        writer.writerows(rows)


def img_dir_path(path):
    path = Path(path)
    with path.open("rb") as f:
        if f.read(4) == b"VER2":
            return None
    for p in path.parent.iterdir():
        if p.is_file() and p.suffix.lower() == ".dir" and p.stem.lower() == path.stem.lower():
            return p
    raise TxdError("not a GTA IMG archive: no VER2 header and no matching .dir file next to it")


def img_rows(path):
    path = Path(path)
    dir_path = img_dir_path(path)
    if dir_path is None:
        with path.open("rb") as f:
            head = f.read(8)
            count = struct.unpack_from("<I", head, 4)[0] if len(head) == 8 else 0
            table = f.read(count * IMG_ENTRY.size)
        if len(head) < 8 or len(table) < count * IMG_ENTRY.size:
            raise TxdError("the IMG directory is truncated")
        return 2, list(IMG_ENTRY.iter_unpack(table))
    table = dir_path.read_bytes()
    if len(table) % IMG_ENTRY_V1.size:
        raise TxdError("the .dir file is truncated or damaged")
    return 1, [(o, s1, 0, n) for o, s1, n in IMG_ENTRY_V1.iter_unpack(table)]


def read_img_directory(path):
    path = Path(path)
    total = path.stat().st_size
    rows = img_rows(path)[1]
    starts = sorted({o * IMG_SECTOR for o, _, _, _ in rows})
    entries = []
    for offset, streaming, archive, raw in rows:
        name = raw.split(b"\0")[0].decode("latin-1")
        start = offset * IMG_SECTOR
        if start > total:
            raise TxdError(f"entry {name!r} starts past the end of the archive")
        size = max(streaming, archive) * IMG_SECTOR
        if not size:
            size = next((x for x in starts if x > start), total) - start
        entries.append(ImgEntry(name, raw, start, min(size, total - start)))
    return entries


def describe_img(path):
    path = Path(path)
    total = path.stat().st_size
    version, rows = img_rows(path)
    header = 8 + IMG_ENTRY.size * len(rows) if version == 2 else 0
    spans = sorted((o * IMG_SECTOR, o * IMG_SECTOR + max(s1, s2) * IMG_SECTOR, i) for i, (o, s1, s2, _) in enumerate(rows))
    gaps = sum(max(0, spans[i + 1][0] - spans[i][1]) for i in range(len(spans) - 1))
    overlaps = sum(spans[i + 1][0] < spans[i][1] for i in range(len(spans) - 1))
    names = [r[3].split(b"\0")[0].decode("latin-1") for r in rows]
    lines = [f"File: {path.name} ({total} bytes, {fmt_size(total)})",
             f"Format: {'VER2 (single file)' if version == 2 else 'VER1 (.img + .dir)'}, {len(rows)} entries",
             f"Directory ends at byte {header}; first data starts at byte {spans[0][0] if spans else 0}",
             f"File size is {'a multiple' if total % IMG_SECTOR == 0 else 'NOT a multiple'} of 2048",
             f"Directory order {'matches' if [x[2] for x in spans] == list(range(len(rows))) else 'differs from'} storage order",
             f"Unused space between entries: {gaps} bytes; overlapping entries: {overlaps}; "
             f"entries past the end of the file: {sum(r[0] * IMG_SECTOR > total for r in rows)}",
             f"Entries with a non-zero streaming size: {sum(bool(r[1]) for r in rows)}; "
             f"with a non-zero size-in-archive: {sum(bool(r[2]) for r in rows)}; "
             f"with both different: {sum(bool(r[1]) and bool(r[2]) and r[1] != r[2] for r in rows)}; "
             f"with neither: {sum(not r[1] and not r[2] for r in rows)}",
             f"Largest entry: {max((max(r[1], r[2]) for r in rows), default=0)} sectors; "
             f"TXD entries: {sum(n.lower().endswith('.txd') for n in names)}; "
             f"duplicate names: {len(names) - len({n.lower() for n in names})}",
             "First entries (offset, streaming, archive, name):"]
    lines += [f"  {o}, {s1}, {s2}, {n}" for (o, s1, s2, _), n in list(zip(rows, names))[:5]]
    return lines


def read_img_entry(path, entry):
    with open(path, "rb") as f:
        f.seek(entry.offset)
        return f.read(entry.size)


def copy_range(fin, out, offset, size, chunk=8 << 20):
    fin.seek(offset)
    written = 0
    while written < size:
        buf = fin.read(min(chunk, size - written))
        if not buf:
            break
        out.write(buf)
        written += len(buf)
    return written


def process_file(src, dst, o, inplace, backup, dry_run=False):
    try:
        src, dst = Path(src), Path(dst)
        data = src.read_bytes()
        eff = options_for(o, src.name)
        new, reps = (data, []) if eff is None else convert_txd(data, eff)
        if not dry_run and not (inplace and new is data):
            if inplace and backup:
                bak = src.with_name(src.name + ".bak")
                if not bak.exists():
                    bak.write_bytes(data)
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".tmp")
            tmp.write_bytes(new)
            os.replace(tmp, dst)
        return len(data), len(new), reps, None
    except Cancelled:
        return 0, 0, [], CANCELLED
    except Exception as e:
        if os.environ.get("TXD_DEBUG"):
            traceback.print_exc()
        return 0, 0, [], f"{type(e).__name__}: {e}"


def process_img_entry(path, entry, o):
    try:
        raw = trim_txd(read_img_entry(path, entry))
        eff = options_for(o, entry.name)
        new, reps = (raw, []) if eff is None else convert_txd(raw, eff)
        return len(raw), new, reps, None
    except Cancelled:
        return 0, b"", [], CANCELLED
    except Exception as e:
        if os.environ.get("TXD_DEBUG"):
            traceback.print_exc()
        return 0, b"", [], f"{type(e).__name__}: {e}"


def copy_untouched(files, base, dst_root):
    for p in files:
        target = dst_root / p.relative_to(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)


def record_result(sm, log, name, bi, bo, reps, err, verbose):
    if err:
        sm.failed += 1
        sm.untouched.append((name, "failed: " + err))
        sm.rows.append((name, "", "", "", "", "", "", "", "", "failed", err))
        log(f"[FAILED] {name}: {err}")
        return
    modified = sum(r.status == "modified" for r in reps)
    skipped = sum(r.status == "skipped" for r in reps)
    sm.ok += 1
    if name.lower().endswith(".txd") and not modified:
        notes = [r.note for r in reps if r.note]
        sm.untouched.append((name, max(set(notes), key=notes.count) if notes else
                             ("nothing processed (empty file, kept by a rule, or not in the reference)" if not reps else "nothing to change")))
    sm.changed += modified
    sm.skipped += skipped
    if name.lower().endswith(".txd"):
        sm.bytes_in += bi
        sm.bytes_out += bo
    log(f"[OK] {name}: {fmt_size(bi)} -> {fmt_size(bo)} ({percent_smaller(bi, bo)})" +
        (f" | {modified}/{len(reps)} textures modified" if reps else "") + (f", {skipped} skipped" if skipped else ""))
    for r in reps:
        if r.old == r.new:
            reason = r.note or "unchanged"
            sm.reasons[reason] = sm.reasons.get(reason, 0) + 1
        sm.rows.append((name, r.name, r.fmt, r.old[0], r.old[1], r.new[0], r.new[1],
                        r.old_mips, r.new_mips, r.status, r.note))
        if r.status == "skipped":
            log(f"      skipped '{r.name}': {r.note}")
        elif verbose:
            log(f"      {r.name} [{r.fmt}]  {r.old[0]}x{r.old[1]} -> {r.new[0]}x{r.new[1]}  "
                f"| mips {r.old_mips} -> {r.new_mips}" + (f"  ({r.note})" if r.note else ""))


def run_folder(src, base, dst_root, o, recursive, inplace, backup, jobs, progress, log, verbose, cancel, dry_run, sm):
    files, excluded = find_txds(src, recursive, None if inplace else dst_root.resolve(), o.skip_files)
    if not files:
        raise TxdError("no .txd files found" + (" (all files were excluded by pattern)" if excluded else ""))
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    jobs = resolve_jobs(jobs, len(files))
    sm.files, sm.excluded = len(files), len(excluded)
    if not recursive and src.is_dir():
        nested = sum(1 for p in src.rglob("*.txd") if p.parent != src and (inplace or dst_root.resolve() not in p.parents))
        if nested:
            log(f"Not included: {plural(nested, '.txd file')} in subfolders. Turn on subfolders to process them.")
    log(f"Found {plural(len(files), '.txd file')}; using {plural(jobs, 'worker process', 'es')}.")
    if excluded:
        copied = not (inplace or dry_run)
        log(f"Excluded {plural(len(excluded), 'file')} by pattern" + (" (copied unchanged)." if copied else "."))
        if copied:
            copy_untouched(excluded, base, dst_root)
    weight = {p: max(1, p.stat().st_size) for p in files}
    total_weight, done_weight = sum(weight.values()), 0
    progress(0, len(files), 0.0)
    done = 0
    with make_pool(jobs) as ex:
        futs = {ex.submit(process_file, p, dst_root / p.relative_to(base), o, inplace, backup, dry_run): p
                for p in files}
        pending = set(futs)
        while pending:
            finished, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            if cancel is not None and cancel.is_set():
                for f in pending:
                    f.cancel()
            for fu in finished:
                if fu.cancelled():
                    continue
                bi, bo, reps, err = fu.result()
                if err == CANCELLED:
                    continue
                record_result(sm, log, futs[fu].name, bi, bo, reps, err, verbose)
                done += 1
                done_weight += weight[futs[fu]]
                progress(done, len(files), done_weight / total_weight)


def process_import_file(path, o, convert):
    try:
        raw = Path(path).read_bytes()
        if not convert:
            return len(raw), raw, [], None
        raw = trim_txd(raw)
        eff = options_for(o, Path(path).name)
        new, reps = (raw, []) if eff is None else convert_txd(raw, eff)
        return len(raw), new, reps, None
    except Cancelled:
        return 0, b"", [], CANCELLED
    except Exception as e:
        if os.environ.get("TXD_DEBUG"):
            traceback.print_exc()
        return 0, b"", [], f"{type(e).__name__}: {e}"


def commit_files(pairs, inplace, backup, log):
    for original, target, temp in pairs:
        if inplace and backup:
            bak = original.with_name(original.name + ".bak")
            if not bak.exists():
                os.replace(original, bak)
                log(f"Original kept as {bak.name}.")
        os.replace(temp, target)


def rebuild_img(src, dst_root, entries, dir_src, specs, extras, jobs, progress, log, verbose, cancel, dry_run, sm,
                inplace, backup):
    items = [(e, specs.get(i)) for i, e in enumerate(entries)]
    items += [(ImgEntry(name, raw, 0, 0), spec) for name, raw, spec in extras]
    queue_ids = [k for k, (_, spec) in enumerate(items) if spec]
    jobs = resolve_jobs(jobs, len(queue_ids))
    archive_size = src.stat().st_size
    log(f"Archive {src.name}: {len(entries)} entries, {entries_text(len(queue_ids))} to process; "
        f"using {plural(jobs, 'worker process', 'es')}. The archive is rebuilt compactly.")

    header = 0 if dir_src else -(-(8 + IMG_ENTRY.size * len(items)) // IMG_SECTOR) * IMG_SECTOR
    out_path = dst_root / src.name
    tmp = out_path.with_name(out_path.name + ".tmp")
    dir_out = dst_root / dir_src.name if dir_src else None
    dir_tmp = dir_out.with_name(dir_out.name + ".tmp") if dir_out else None
    out = None
    if not dry_run:
        dst_root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(dst_root).free
        if free < archive_size + (64 << 20):
            raise TxdError(f"not enough free disk space: about {fmt_size(archive_size + (64 << 20))} is needed "
                           f"to rebuild the archive, {fmt_size(free)} is available")
        out = tmp.open("wb")
        out.write(b"\0" * header)
    table, pos, done = [], header, 0
    progress(0, len(queue_ids))
    try:
        with make_pool(jobs) as ex, src.open("rb") as fin:
            futs, todo = {}, iter(queue_ids)

            def feed():
                for j in todo:
                    func, args, _ = items[j][1]
                    futs[j] = ex.submit(func, *args)
                    if len(futs) >= jobs * 3:
                        break

            feed()
            for k, (e, spec) in enumerate(items):
                if cancel is not None and cancel.is_set():
                    for f in futs.values():
                        f.cancel()
                    raise Cancelled
                data = None
                if spec:
                    bi, data, reps, err = futs.pop(k).result()
                    if err == CANCELLED:
                        raise Cancelled
                    feed()
                    record_result(sm, log, e.name, bi, len(data), reps, err, verbose)
                    data = None if err else data
                    sm.entries += bool(spec[2] and data is not None)
                    done += 1
                    progress(done, len(queue_ids))
                    if data is None and k >= len(entries):
                        continue
                length = e.size if data is None else len(data)
                sectors = -(-length // IMG_SECTOR)
                if sectors > 0xFFFF and not dir_src:
                    raise TxdError(f"entry '{e.name}' is too large for the IMG format")
                if out:
                    written = copy_range(fin, out, e.offset, e.size) if data is None else out.write(data)
                    out.write(b"\0" * (sectors * IMG_SECTOR - written))
                table.append(IMG_ENTRY_V1.pack(pos // IMG_SECTOR, sectors, e.raw) if dir_src
                             else IMG_ENTRY.pack(pos // IMG_SECTOR, sectors, 0, e.raw))
                pos += sectors * IMG_SECTOR
        if out:
            if dir_src:
                dir_tmp.write_bytes(b"".join(table))
            else:
                out.seek(0)
                out.write(b"VER2" + struct.pack("<I", len(table)) + b"".join(table))
            out.close()
            if inplace and not (sm.changed or sm.entries):
                tmp.unlink(missing_ok=True)
                if dir_tmp:
                    dir_tmp.unlink(missing_ok=True)
                pos = archive_size
                log("Nothing was changed, so the archive was left untouched.")
            else:
                commit_files([(src, out_path, tmp)] + ([(dir_src, dir_out, dir_tmp)] if dir_src else []),
                             inplace, backup, log)
    except BaseException:
        if out:
            out.close()
            tmp.unlink(missing_ok=True)
            if dir_tmp:
                dir_tmp.unlink(missing_ok=True)
        if not isinstance(sys.exc_info()[1], Cancelled):
            raise
    sm.archive_in, sm.archive_out = archive_size, pos


def patch_img(src, dst_root, entries, dir_src, specs, extras, jobs, progress, log, verbose, cancel, dry_run, sm,
              inplace, backup):
    version, rows = img_rows(src)
    n, total = len(entries), src.stat().st_size
    items = [specs.get(i) for i in range(n)] + [spec for _, _, spec in extras]
    queue_ids = [k for k, spec in enumerate(items) if spec]
    jobs = resolve_jobs(jobs, len(queue_ids))
    log(f"Archive {src.name}: {n} entries, {entries_text(len(queue_ids))} to process; "
        f"using {plural(jobs, 'worker process', 'es')}. The original layout is kept.")

    def slot_bytes(i):
        return entries[i].size

    moved = set()
    if version == 2 and extras:
        need = 8 + IMG_ENTRY.size * (n + len(extras))
        order = sorted(range(n), key=lambda i: entries[i].offset)
        while len(moved) < n and need > entries[order[len(moved)]].offset:
            moved.add(order[len(moved)])
        if moved:
            log(f"The directory needs more room, so {entries_text(len(moved))} will be moved to the "
                "end of the archive.")

    out_path = dst_root / src.name
    tmp = out_path.with_name(out_path.name + ".tmp")
    dir_out = dst_root / dir_src.name if dir_src else None
    dir_tmp = dir_out.with_name(dir_out.name + ".tmp") if dir_out else None
    table = [list(r) for r in rows] + [[0, 0, 0, raw] for _, raw, _ in extras]
    end = -(-max(total, 8 + IMG_ENTRY.size * len(table)) // IMG_SECTOR) * IMG_SECTOR
    state = {"tf": None, "dirty": False, "grown": False}
    dropped = set()

    def handle():
        if state["tf"] is None and not dry_run:
            dst_root.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(dst_root).free
            if free < total + (64 << 20):
                raise TxdError(f"not enough free disk space: about {fmt_size(total + (64 << 20))} is needed "
                               f"to write the archive, {fmt_size(free)} is available")
            shutil.copyfile(src, tmp)
            state["tf"] = tmp.open("r+b")
        return state["tf"]

    def append(data):
        nonlocal end
        pad = -len(data) % IMG_SECTOR
        offset = end
        if not dry_run:
            h = handle()
            h.seek(offset)
            h.write(data)
            h.write(b"\0" * pad)
        end += len(data) + pad
        state["grown"] = True
        return offset // IMG_SECTOR, (len(data) + pad) // IMG_SECTOR

    def relocate(k, offset, sectors):
        if version == 2 and sectors > 0xFFFF:
            raise TxdError(f"entry '{table[k][3].split(bytes(1))[0].decode('latin-1')}' is too large for the IMG format")
        row = table[k]
        row[0] = offset
        if version == 1 or row[1] or not row[2]:
            row[1] = sectors
        else:
            row[2] = sectors
        state["dirty"] = True

    done = 0
    progress(0, len(queue_ids))
    try:
        with make_pool(jobs) as ex, src.open("rb") as fin:
            futs, todo = {}, iter(queue_ids)

            def feed():
                for j in todo:
                    func, args, _ = items[j]
                    futs[j] = ex.submit(func, *args)
                    if len(futs) >= jobs * 3:
                        break

            feed()
            for k in queue_ids:
                if cancel is not None and cancel.is_set():
                    for f in futs.values():
                        f.cancel()
                    raise Cancelled
                bi, data, reps, err = futs.pop(k).result()
                if err == CANCELLED:
                    raise Cancelled
                feed()
                name = entries[k].name if k < n else extras[k - n][0]
                record_result(sm, log, name, bi, len(data), reps, err, verbose)
                done += 1
                progress(done, len(queue_ids))
                if err:
                    if k >= n:
                        dropped.add(k)
                    continue
                sm.entries += bool(items[k][2])
                if k < n and k not in moved and len(data) <= slot_bytes(k):
                    if not dry_run:
                        h = handle()
                        h.seek(entries[k].offset)
                        h.write(data)
                        h.write(b"\0" * (slot_bytes(k) - len(data)))
                else:
                    relocate(k, *append(data))
                    moved.discard(k)
            for i in sorted(moved):
                fin.seek(entries[i].offset)
                relocate(i, *append(fin.read(slot_bytes(i))))
        final = [r for k, r in enumerate(table) if k not in dropped]
        if len(final) != n:
            state["dirty"] = True
        wrote = state["tf"] is not None
        if inplace and not (sm.changed or sm.entries):
            if state["tf"]:
                state["tf"].close()
            tmp.unlink(missing_ok=True)
            end = total
            log("Nothing was changed, so the archive was left untouched.")
        else:
            if state["dirty"] and not dry_run:
                if dir_src:
                    dir_tmp.write_bytes(b"".join(IMG_ENTRY_V1.pack(r[0], r[1], r[3]) for r in final))
                else:
                    h = handle()
                    h.seek(0)
                    h.write(b"VER2" + struct.pack("<I", len(final)) + b"".join(IMG_ENTRY.pack(*r) for r in final))
            if not dry_run:
                handle().close()
                pairs = [(src, out_path, tmp)]
                if dir_src and state["dirty"]:
                    pairs.append((dir_src, dir_out, dir_tmp))
                elif dir_src and not inplace:
                    shutil.copyfile(dir_src, dir_out)
                commit_files(pairs, inplace, backup, log)
    except BaseException:
        if state["tf"]:
            state["tf"].close()
        tmp.unlink(missing_ok=True)
        if dir_tmp:
            dir_tmp.unlink(missing_ok=True)
        if not isinstance(sys.exc_info()[1], Cancelled):
            raise
    sm.archive_in, sm.archive_out = total, max(total, end if state["grown"] else total)


def run_img(src, dst_root, o, jobs, progress, log, verbose, cancel, dry_run, sm, inplace=False, backup=True,
            compact=False):
    entries = read_img_directory(src)
    dir_src = img_dir_path(src)
    is_txd = [e.name.lower().endswith(".txd") for e in entries]
    work = [i for i, e in enumerate(entries) if is_txd[i] and not matches(e.name, o.skip_files)]
    if not work:
        raise TxdError("the archive contains no .txd entries to process")
    sm.files = len(work)
    sm.excluded = sum(is_txd) - len(work)
    if sm.excluded:
        log(f"Excluded {plural(sm.excluded, 'TXD')} by pattern (kept unchanged in the " +
            ("archive" if inplace else "new archive") + ").")
    specs = {i: (process_img_entry, (src, entries[i], o), False) for i in work}
    (rebuild_img if compact else patch_img)(src, dst_root, entries, dir_src, specs, [], jobs, progress, log, verbose,
                                           cancel, dry_run, sm, inplace, backup)


IGNORED_IMPORTS = (".bak", ".tmp")


def import_candidates(src, recursive):
    if src.is_file():
        return [src]
    paths = src.rglob("*") if recursive else src.glob("*")
    return sorted(p for p in paths if p.is_file() and not p.name.lower().endswith(IGNORED_IMPORTS)
                  and p.name.lower() not in ("thumbs.db", "desktop.ini"))


def run_import(src, img, dst_root, o, convert, add_new, recursive, jobs, progress, log, verbose, cancel, dry_run,
               sm, inplace, backup, compact=False):
    entries = read_img_directory(img)
    dir_src = img_dir_path(img)
    index = {e.name.lower(): i for i, e in enumerate(entries)}
    specs, extras, seen, rejected = {}, [], set(), []
    for f in import_candidates(src, recursive):
        key = f.name.lower()
        if key in seen:
            rejected.append(f"'{f.name}' appears more than once, only the first one is used")
            continue
        seen.add(key)
        if len(f.name.encode("latin-1", "replace")) > 23:
            rejected.append(f"'{f.name}' has a name longer than 23 characters and cannot be stored in an IMG")
            continue
        as_txd = convert and f.suffix.lower() == ".txd" and not matches(f.name, o.skip_files)
        spec = (process_import_file, (f, o, as_txd), True)
        if key in index:
            specs[index[key]] = spec
        elif add_new:
            extras.append((f.name, f.name.encode("latin-1", "replace").ljust(24, b"\0"), spec))
        else:
            rejected.append(f"'{f.name}' is not in the archive (adding new files is turned off)")
    for message in rejected:
        log(f"Skipped {message}.")
    if not specs and not extras:
        raise TxdError("there is nothing to import: no file in the input matches the archive" +
                       ("" if add_new else " (adding new files is turned off)"))
    sm.files, sm.excluded = len(specs) + len(extras), len(rejected)
    log(f"Importing {plural(sm.files, 'file')} into {img.name}: {len(specs)} replace existing entries, "
        f"{len(extras)} will be added.")
    (rebuild_img if compact else patch_img)(img, dst_root, entries, dir_src, specs, extras, jobs, progress, log,
                                           verbose, cancel, dry_run, sm, inplace, backup)


def run_batch(src, dst, o, recursive=False, inplace=False, backup=True, jobs=0,
              progress=None, log=None, verbose=False, cancel=None, dry_run=False,
              import_img=None, convert=True, add_new=True, compact=False):
    log = log or (lambda s: None)
    progress = progress or (lambda *a: None)
    src = Path(src)
    if not src.exists():
        raise TxdError(f"path not found: {src}")
    if src.is_file() and not import_img and src.suffix.lower() not in (".txd", ".img"):
        raise TxdError(f"'{src.name}' is not a .txd file or an .img archive")
    importing = bool(import_img)
    if importing:
        img = Path(import_img)
        if not img.is_file():
            raise TxdError(f"IMG archive not found: {img}")
        if src.is_file() and src.suffix.lower() == ".img":
            raise TxdError("the input must be a folder or a file to import, not an IMG archive")
        base = img.parent
    else:
        base = src.parent if src.is_file() else src
    is_img = not importing and src.is_file() and src.suffix.lower() == ".img"
    if inplace:
        dst_root = base
    elif importing:
        dst_root = Path(dst) if dst else base / (img.stem + "_imported")
    else:
        dst_root = Path(dst) if dst else base.with_name(base.name + "_resized")
    if not inplace and dst_root.resolve() == base.resolve():
        raise TxdError("the output folder must differ from the " + ("archive" if importing else "input") + " folder")
    sm = Summary(output_dir=dst_root)
    t0 = time.time()
    if o.pot != "off" and not (o.size or o.max_size) and o.scale > 1 and o.scale != 2 ** round(math.log2(o.scale)):
        log(f"Note: with power-of-two rounding a factor of {o.scale:g} snaps to the nearest 2^n size "
            f"(for example 1024 px becomes {snap(1024 / o.scale, o.pot)} px). Set rounding to Off for exact sizes.")
    if dry_run:
        log("Dry run: no files will be written.")
    if o.reference:
        log("Reading the reference sizes…")
        index = ensure_reference(o.reference)
        log(f"Reference: {plural(len(index), 'file')}, {plural(sum(len(v) for v in index.values()), 'texture')} indexed.")
    else:
        ensure_reference("")
    abort, finished = abort_event(), threading.Event()
    abort.clear()
    watcher = None
    if cancel is not None:
        watcher = threading.Thread(target=watch_cancel, args=(cancel, abort, finished), daemon=True)
        watcher.start()
    try:
        if importing:
            run_import(src, img, dst_root, o, convert, add_new, recursive, jobs, progress, log, verbose, cancel,
                       dry_run, sm, inplace, backup, compact)
        elif is_img:
            run_img(src, dst_root, o, jobs, progress, log, verbose, cancel, dry_run, sm, inplace, backup, compact)
        else:
            run_folder(src, base, dst_root, o, recursive, inplace, backup, jobs, progress, log, verbose, cancel,
                       dry_run, sm)
    finally:
        finished.set()
        if watcher:
            watcher.join()
        abort.clear()
    sm.seconds = time.time() - t0
    if cancel is not None and cancel.is_set():
        log("Cancelled by user.")
    log(f"Completed in {sm.seconds:.1f} s: {sm.ok} succeeded, {sm.failed} failed, "
        f"{sm.changed} textures modified, {sm.skipped} skipped.")
    if sm.untouched:
        log(f"Files left unchanged: {len(sm.untouched)}")
        for name, reason in sm.untouched[:40]:
            log(f"   {name}: {reason}")
        if len(sm.untouched) > 40:
            log(f"   … and {len(sm.untouched) - 40} more")
    if sm.reasons:
        log(f"Textures not resized: {sum(sm.reasons.values())}")
        for reason, count in sorted(sm.reasons.items(), key=lambda kv: -kv[1]):
            log(f"   {count} × {reason}")
    if sm.bytes_in:
        log(f"Total TXD size: {fmt_size(sm.bytes_in)} -> {fmt_size(sm.bytes_out)} "
            f"({percent_smaller(sm.bytes_in, sm.bytes_out)}).")
    if sm.archive_in:
        log(f"Archive size: {fmt_size(sm.archive_in)} -> {fmt_size(sm.archive_out)} "
            f"({percent_smaller(sm.archive_in, sm.archive_out)}).")
    if dry_run:
        log("Dry run only: no files were written.")
    return sm


def parse_size(s):
    a, _, b = s.lower().replace("*", "x").partition("x")
    return int(a), int(b or a)


def cli(argv):
    ap = argparse.ArgumentParser(
        description="Batch-downscale GTA .txd texture dictionaries, from a folder or an .img archive (VER2, or VER1 with its .dir file). "
                    "Run without arguments to open the graphical interface.")
    ap.add_argument("input", help="folder containing .txd files, a single .txd file, or a .img archive")
    ap.add_argument("-o", "--output", help="output folder (default: <input>_resized)")
    ap.add_argument("--inplace", action="store_true", help="overwrite the original files or the .img archive itself (a .bak backup is kept)")
    ap.add_argument("--no-backup", action="store_true", help="with --inplace: do not create .bak backups")
    ap.add_argument("--img-info", action="store_true",
                    help="print the structure of an .img archive (directory layout and size fields) and exit")
    ap.add_argument("--restore", action="store_true", help="restore all .txd.bak, .img.bak and .dir.bak backups in the input folder and exit")
    ap.add_argument("-r", "--recursive", action="store_true", help="include subfolders")
    ap.add_argument("--dry-run", action="store_true", help="analyse only and report the result without writing files")
    ap.add_argument("--report", metavar="CSV", help="write a per-texture report to this CSV file")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("-s", "--scale", type=float, help="divide dimensions by N, e.g. 2, 3, 4 or 1.5 (default: 2)")
    g.add_argument("-m", "--max-size", type=int, help="limit the longest side to N pixels, keeping the aspect ratio")
    g.add_argument("--size", type=parse_size, help="set a fixed size such as 256x256 (never enlarges)")
    ap.add_argument("--pot", choices=["nearest", "down", "up", "off"], default="nearest",
                    help="power-of-two rounding (default: nearest)")
    ap.add_argument("--min-size", type=int, default=16, help="never shrink the shorter side below N pixels (default: 16)")
    ap.add_argument("--skip-below", type=int, default=0,
                    help="leave textures whose longest side is below N pixels untouched (default: 0 = off)")
    ap.add_argument("--allow-upscale", action="store_true", help="allow enlarging textures")
    ap.add_argument("--mipmaps", choices=["keep", "add", "remove"], default="keep",
                    help="keep = follow the original, add = full mip chain for every texture, remove = base level only")
    ap.add_argument("--filter", choices=list(FILTERS), default="lanczos", help="resampling filter (default: lanczos)")
    ap.add_argument("--sharpen", choices=list(SHARPEN), default="off", help="sharpen resized textures (default: off)")
    ap.add_argument("--quality", choices=list(QUALITY_ROUNDS), default="balanced",
                    help="DXT encoding quality (default: balanced)")
    ap.add_argument("--mip-min", type=int, default=1, metavar="N",
                    help="smallest mip level: levels below N pixels are not generated and are trimmed from "
                         "existing chains (default: 1 = full chain)")
    ap.add_argument("--mip-gamma", action="store_true", help="generate mipmaps in linear light (gamma-correct)")
    ap.add_argument("--fix-npot", action="store_true",
                    help="also resize textures whose sides are not powers of two (follows --pot)")
    ap.add_argument("--import-into", metavar="IMG",
                    help="import the input folder's files into this IMG archive, replacing entries with the same "
                         "name and adding the rest; TXD files are downscaled first unless --no-convert is given "
                         "(--inplace overwrites the archive)")
    ap.add_argument("--compact", action="store_true",
                    help="rebuild .img archives compactly so the file shrinks; by default every entry keeps its "
                         "original position and the file size stays the same (safer for the game)")
    ap.add_argument("--no-convert", action="store_true", help="with --import-into: import the files as they are")
    ap.add_argument("--no-add", action="store_true", help="with --import-into: only replace existing entries")
    ap.add_argument("--set-mip-filter", action="store_true",
                    help="switch the texture filter to linear mip-linear when mipmaps are present")
    ap.add_argument("--skip-files", default="", help="comma-separated file name patterns to leave untouched, e.g. 'hud.txd,fonts*.txd'")
    ap.add_argument("--skip-textures", default="", help="comma-separated texture name patterns to leave untouched, e.g. '*plate*'; "
                    "use 'file.txd:name' to limit a pattern to one file")
    ap.add_argument("--match-sizes", default="", metavar="PATH",
                    help="resize every texture to the size it has in the original files at PATH "
                         "(a folder of .txd files, or an .img archive); other settings apply to textures not found there")
    ap.add_argument("--unmatched", choices=("resize", "keep"), default="resize",
                    help="with --match-sizes: what to do with files and textures that are not in the reference")
    ap.add_argument("--rules", default="",
                    help="per-file rules, first match wins, e.g. 'vehicle*.txd=2x;player.txd=keep;*=512px'")
    ap.add_argument("-j", "--jobs", type=int, default=0, help="number of worker processes (default: automatic)")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every texture")
    ap.add_argument("--version", action="version", version=f"TXD Batch Resizer {__version__}")
    a = ap.parse_args(argv)
    if a.scale is not None and a.scale <= 0:
        ap.error("--scale must be greater than 0")
    if a.scale is not None and a.scale <= 1 and not a.allow_upscale:
        ap.error("--scale must be greater than 1 to shrink textures (use --allow-upscale to enlarge)")
    if a.mip_min < 1:
        ap.error("--mip-min must be at least 1")
    if a.img_info:
        try:
            print("\n".join(describe_img(a.input)))
        except (OSError, TxdError) as e:
            print(f"Error: {e}")
            return 2
        return 0
    if a.restore:
        folder = Path(a.input)
        if not folder.is_dir():
            print("Error: --restore needs a folder")
            return 2
        print(f"Restored {plural(restore_backups(folder, a.recursive), 'file')} from .bak backups.")
        return 0
    try:
        o = Options(scale=a.scale or 2.0, max_size=a.max_size or 0, size=a.size, pot=a.pot, min_size=a.min_size,
                    allow_upscale=a.allow_upscale, mipmaps=a.mipmaps, filter=a.filter, set_mip_filter=a.set_mip_filter,
                    skip_files=parse_patterns(a.skip_files), skip_textures=parse_patterns(a.skip_textures),
                    skip_below=a.skip_below, quality=a.quality, sharpen=a.sharpen, rules=parse_rules(a.rules),
                    mip_floor=a.mip_min, mip_gamma=a.mip_gamma, fix_npot=a.fix_npot,
                    reference=a.match_sizes, ref_unmatched=a.unmatched)
        sm = run_batch(Path(a.input), Path(a.output) if a.output else None, o, a.recursive, a.inplace,
                       not a.no_backup, a.jobs, log=print, verbose=a.verbose, dry_run=a.dry_run,
                       import_img=a.import_into, convert=not a.no_convert, add_new=not a.no_add,
                       compact=a.compact)
    except (TxdError, ValueError) as e:
        print(f"Error: {e}")
        return 2
    if a.report:
        write_report(a.report, sm.rows)
        print(f"Report written to {a.report}")
    return 1 if sm.failed else 0


BG, PANEL, FIELD, LOG_BG = "#14161a", "#1b1e24", "#252a33", "#101216"
BORDER, HOVER = "#2c313b", "#2f3541"
TEXT, MUTED, DISABLED = "#e4e7ec", "#8a93a3", "#5b6371"
ACCENT, ACCENT_HOVER, ACCENT_PRESS = "#3578d6", "#4a8ae6", "#2d68bc"
OK_COLOR, ERR_COLOR, WARN_COLOR = "#5cc08a", "#ec6b6e", "#d9a640"

UI_FONTS = ("Segoe UI Variable Text", "Segoe UI", "SF Pro Text", "Helvetica Neue", "Inter", "Roboto",
            "Noto Sans", "Ubuntu", "DejaVu Sans")
MONO_FONTS = ("Cascadia Mono", "Consolas", "SF Mono", "Menlo", "JetBrains Mono", "DejaVu Sans Mono", "Courier New")

ROUNDING = {"Nearest power of two": "nearest", "Round down": "down", "Round up": "up", "Off (exact size)": "off"}
RESAMPLING = {"Lanczos (sharpest)": "lanczos", "Bicubic": "bicubic", "Bilinear": "bilinear",
              "Box": "box", "Nearest neighbor": "nearest"}
QUALITY_LABELS = {"Fast": "fast", "Balanced": "balanced", "High": "high"}
SHARPEN_LABELS = {"Off": "off", "Light": "light", "Medium": "medium", "Strong": "strong"}
M_FACTOR, M_SIDE, M_FIXED = "Divide by factor", "Limit longest side", "Fixed size"
TABS = ("Resolution", "Mipmaps", "Filters", "Advanced", "IMG")
VIEWS = ("Activity", "Textures")
CUSTOM_PRESET = "Custom"
INSPECT_LIMIT = 5000

DEFAULTS = dict(
    in_dir="", out_dir="", recursive=False, backup=True, verbose=True,
    mode="2", method=M_FACTOR, scale="2", max_side="256", fixed_w="256", fixed_h="256",
    rounding="Nearest power of two", min_size="16", resampling="Lanczos (sharpest)",
    mip="keep", mip_filter=False, skip_files="", skip_textures="", skip_below="0", rules="",
    quality="Balanced", sharpen="Off", workers="Auto", tab="Resolution", view="Activity",
    mip_floor="1", mip_gamma=False, fix_npot=False, import_img="", import_convert=True, import_add=True, img_compact=False,
    reference="", ref_keep=False)
PRESET_KEYS = ("mode", "method", "scale", "max_side", "fixed_w", "fixed_h", "rounding", "min_size",
               "resampling", "mip", "mip_filter", "skip_below", "quality", "sharpen", "mip_floor", "mip_gamma",
               "fix_npot")
WATCH_KEYS = PRESET_KEYS + ("skip_textures", "rules", "reference", "ref_keep")
CHOICES = {"mode": ("2", "3", "4", "factor", "custom"), "method": (M_FACTOR, M_SIDE, M_FIXED), "mip": ("keep", "add", "remove"),
           "rounding": tuple(ROUNDING), "resampling": tuple(RESAMPLING), "quality": tuple(QUALITY_LABELS),
           "sharpen": tuple(SHARPEN_LABELS), "tab": TABS, "view": VIEWS}

BUILTIN_PRESETS = {
    "Balanced: 2× with mipmaps": dict(mode="2", mip="add", mip_filter=True),
    "Performance: 4× with mipmaps": dict(mode="4", mip="add", mip_filter=True),
    "VRAM cap: longest side 512": dict(mode="custom", method=M_SIDE, max_side="512", mip="keep"),
    "Add mipmaps only": dict(mode="custom", method=M_SIDE, max_side="16384", mip="add", mip_filter=True),
    "Remove mipmaps only": dict(mode="custom", method=M_SIDE, max_side="16384", mip="remove"),
    "Tidy: fix odd sizes, trim mips to 4 px": dict(mode="custom", method=M_SIDE, max_side="16384", mip="keep",
                                                   mip_floor="4", fix_npot=True),
    "Quality: 2× with gamma-correct mips": dict(mode="2", mip="add", mip_filter=True, mip_gamma=True,
                                               sharpen="Light"),
}

RESOLUTION_HINTS = {
    "factor": "Divides each side by the value you enter, such as 1.5 or 5. With power-of-two rounding the result "
              "snaps to the nearest 2ⁿ (1024 ÷ 5 becomes 256); choose Off under Size rounding for exact sizes.",
    "2": "Cuts the width and height in half. Files end up roughly 75% smaller.",
    "3": "Divides each side by 3, then rounds to a power of two. A 512 px texture becomes 128 px.",
    "4": "Divides each side by 4. A 1024 px texture becomes 256 px.",
    "custom": "Define your own target size. Textures are never enlarged.",
}
METHOD_HINTS = {
    M_FACTOR: "Divides each side by this value. Fractions such as 1.5 are accepted.",
    M_SIDE: "Textures whose longest side exceeds this value are scaled down proportionally. "
            "Smaller textures are left alone.",
    M_FIXED: "Sets the width and height of every texture to these values. "
             "A dimension that is already smaller is kept as is.",
}
MIPMAP_HINTS = {
    "keep": "Keeps each texture's existing mip chain. Resized textures that had mipmaps get them rebuilt.",
    "add": "Builds a full mip chain for every texture. Reduces shimmering in the distance; adds about 33% to texture size.",
    "remove": "Keeps only the base level. Smallest files, but distant textures may look noisy.",
}


def make_icon(size=256):
    s = 256
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((6, 6, s - 6, s - 6), radius=56, fill=(20, 22, 26, 255), outline=(52, 58, 70, 255), width=4)
    for row in range(4):
        for col in range(4):
            x, y = 38 + col * 33, 38 + row * 33
            d.rectangle((x, y, x + 27, y + 27), fill=(62, 70, 86, 255))
    for row in range(2):
        for col in range(2):
            x, y = 104 + col * 60, 104 + row * 60
            d.rectangle((x - 5, y - 5, x + 59, y + 59), fill=(20, 22, 26, 255))
            d.rectangle((x, y, x + 54, y + 54), fill=(53, 120, 214, 255))
    return img if size == s else img.resize((size, size), RES.LANCZOS)


def icon_png_b64(size):
    buf = io.BytesIO()
    make_icon(size).save(buf, "PNG")
    return base64.b64encode(buf.getvalue())


def checkerboard(size, cell=8):
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w]
    odd = ((xx // cell + yy // cell) % 2).astype(bool)[..., None]
    arr = np.where(odd, np.array((64, 69, 78, 255), np.uint8), np.array((48, 52, 60, 255), np.uint8))
    return Image.fromarray(arr.astype(np.uint8), "RGBA")


def render_preview(arr, scale):
    img = Image.fromarray(arr)
    size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    img = img.resize(size, RES.NEAREST if scale >= 1 else RES.LANCZOS)
    return Image.alpha_composite(checkerboard(size), img).convert("RGB")


def photo_data(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue())


def setup_windows():
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("TXDBatchResizer.App")
    except Exception:
        pass


def pick_font(root, candidates, fallback):
    available = set(tkfont.families(root))
    return next((f for f in candidates if f in available), fallback)


def settings_file():
    base = os.environ.get("APPDATA") if sys.platform == "win32" else None
    return (Path(base) if base else Path.home() / ".config") / "TXDBatchResizer" / "settings.json"


def read_settings():
    try:
        data = json.loads(settings_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_settings(data):
    try:
        path = settings_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def work_area(root, dpi):
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            rect = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
        except Exception:
            pass
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight() - int(80 * dpi)


class Scroller(ttk.Frame if tk else object):
    def __init__(self, parent, step, width):
        super().__init__(parent)
        self.width = width
        self.canvas = tk.Canvas(self, bg=BG, bd=0, highlightthickness=0, yscrollincrement=step, width=width)
        self.bar = ttk.Scrollbar(self, orient="vertical", style="Dark.Vertical.TScrollbar",
                                 command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self.item = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.overflow = False
        self.inner.bind("<Configure>", self.sync)
        self.canvas.bind("<Configure>", self.sync)

    def need(self):
        return self.inner.winfo_reqheight()

    def sync(self, _=None):
        need, width, height = self.need(), self.canvas.winfo_width(), self.canvas.winfo_height()
        self.canvas.itemconfigure(self.item, width=width)
        self.canvas.configure(scrollregion=(0, 0, width, need), height=need,
                              width=max(self.width, self.inner.winfo_reqwidth()))
        overflow = need > height + 1
        if overflow != self.overflow:
            self.overflow = overflow
            if overflow:
                self.bar.pack(side="right", fill="y", before=self.canvas)
            else:
                self.bar.pack_forget()
                self.canvas.yview_moveto(0)

    def wheel(self, event):
        if not self.overflow:
            return
        try:
            widget = self.winfo_containing(event.x_root, event.y_root)
        except (KeyError, tk.TclError):
            return
        while widget is not None and widget is not self:
            widget = widget.master
        if widget is None:
            return
        up = getattr(event, "num", 0) == 4 or getattr(event, "delta", 0) > 0
        self.canvas.yview_scroll(-2 if up else 2, "units")


def texture_format(t):
    try:
        return classify(t).upper().replace("BGRA8888", "32-bit").replace("BGRX8888", "32-bit")
    except Unsupported:
        return "unsupported"


class App:
    def __init__(self, initial=None):
        setup_windows()
        self.root = root = tk.Tk()
        root.title("TXD Batch Resizer")
        root.configure(bg=BG)
        self.dpi = max(1.0, root.winfo_fpixels("1i") / 96.0)
        self.ui = pick_font(root, UI_FONTS, "Helvetica")
        self.mono = pick_font(root, MONO_FONTS, "Courier")
        self.icon_big = tk.PhotoImage(data=icon_png_b64(64))
        self.icon_small = tk.PhotoImage(data=icon_png_b64(int(40 * self.dpi)))
        root.iconphoto(True, self.icon_big)
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.running = self.loading = self.dry = False
        self.started = 0.0
        self.output_dir = None
        self.auto_output = ""
        self.method_shown = None
        self.last_progress, self.last_tick = None, 0.0
        self.user_presets = {}
        self.sources, self.sources_key = {}, None
        self.textures, self.current_name = [], ""
        self.inspect_job = None
        self.preview_imgs = []
        self.last_rows = []
        self.make_vars()
        self.load_settings()
        self.apply_theme()
        self.build()
        self.refresh()
        self.show_view()
        self.fit_window()
        for key in WATCH_KEYS:
            getattr(self, key).trace_add("write", self.on_change)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        for sequence, action in (("<Control-Return>", lambda e: self.start(False)), ("<F5>", lambda e: self.start(True)),
                                 ("<Control-o>", lambda e: self.pick_input()),
                                 ("<Escape>", lambda e: self.stop() if self.running else None)):
            root.bind(sequence, action)
        self.log("Ready. Choose an input folder or IMG archive, pick a resolution and press Start processing "
                 "(Ctrl+Enter). Use Dry run (F5) to see the result without writing any file.", "dim")
        if initial:
            self.out_dir.set("")
            self.set_input(initial)
        root.after(100, self.poll)

    def make_vars(self):
        for key, value in DEFAULTS.items():
            setattr(self, key, (tk.BooleanVar if isinstance(value, bool) else tk.StringVar)(value=value))
        self.inplace = tk.BooleanVar(value=False)
        self.preset = tk.StringVar(value=CUSTOM_PRESET)
        self.inspect_file = tk.StringVar()
        self.scope_file = tk.BooleanVar(value=False)

    def restore(self, values):
        self.loading = True
        try:
            for key, value in values.items():
                var = getattr(self, key, None)
                if key in DEFAULTS and var is not None:
                    var.set(bool(value) if isinstance(DEFAULTS[key], bool) else str(value))
            for key, allowed in CHOICES.items():
                if getattr(self, key).get() not in allowed:
                    getattr(self, key).set(DEFAULTS[key])
            if self.workers.get() != "Auto" and not self.workers.get().isdigit():
                self.workers.set("Auto")
        finally:
            self.loading = False

    def load_settings(self):
        data = read_settings()
        presets = data.get("presets", {})
        self.user_presets = {k: v for k, v in presets.items() if isinstance(v, dict)} if isinstance(presets, dict) else {}
        values = data.get("values", {})
        self.restore(values if isinstance(values, dict) else {})

    def save_settings(self):
        write_settings({"version": 1, "presets": self.user_presets,
                        "values": {key: getattr(self, key).get() for key in DEFAULTS}})

    def apply_theme(self):
        ui, root, dpi = self.ui, self.root, self.dpi
        s = ttk.Style(root)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=TEXT, font=(ui, 10), bordercolor=BORDER, lightcolor=BG,
                    darkcolor=BG, troughcolor=FIELD, focuscolor=BG, insertcolor=TEXT,
                    selectbackground=ACCENT, selectforeground="#ffffff")
        s.configure("TFrame", background=BG)
        s.configure("Card.TFrame", background=PANEL)
        s.configure("TLabel", background=PANEL, foreground=TEXT)
        s.configure("Title.TLabel", background=BG, font=(ui, 18, "bold"))
        s.configure("Subtitle.TLabel", background=BG, foreground=MUTED)
        s.configure("Card.TLabel", background=PANEL, font=(ui, 11, "bold"))
        s.configure("Field.TLabel", background=PANEL)
        s.configure("Hint.TLabel", background=PANEL, foreground=MUTED, font=(ui, 9))
        s.configure("Stat.TLabel", background=PANEL, font=(ui, 18, "bold"))
        s.configure("Status.TLabel", background=BG)

        s.configure("TButton", background=FIELD, foreground=TEXT, bordercolor=BORDER, lightcolor=FIELD,
                    darkcolor=FIELD, focuscolor=FIELD, padding=(14, 8), anchor="center", relief="flat")
        s.map("TButton", background=[("disabled", BG), ("pressed", BORDER), ("active", HOVER)],
              foreground=[("disabled", DISABLED)], bordercolor=[("disabled", BORDER)],
              lightcolor=[("pressed", BORDER), ("active", HOVER)], darkcolor=[("pressed", BORDER), ("active", HOVER)])
        s.configure("Small.TButton", padding=(10, 5), background=FIELD, lightcolor=FIELD, darkcolor=FIELD)
        s.map("Small.TButton", background=[("disabled", BG), ("pressed", BORDER), ("active", HOVER)],
              lightcolor=[("pressed", BORDER), ("active", HOVER)], darkcolor=[("pressed", BORDER), ("active", HOVER)])
        s.configure("Accent.TButton", background=ACCENT, foreground="#ffffff", bordercolor=ACCENT,
                    lightcolor=ACCENT, darkcolor=ACCENT, focuscolor=ACCENT, font=(ui, 10, "bold"), padding=(16, 10))
        s.map("Accent.TButton",
              background=[("disabled", BORDER), ("pressed", ACCENT_PRESS), ("active", ACCENT_HOVER)],
              lightcolor=[("disabled", BORDER), ("pressed", ACCENT_PRESS), ("active", ACCENT_HOVER)],
              darkcolor=[("disabled", BORDER), ("pressed", ACCENT_PRESS), ("active", ACCENT_HOVER)],
              bordercolor=[("disabled", BORDER), ("pressed", ACCENT_PRESS), ("active", ACCENT_HOVER)],
              foreground=[("disabled", MUTED)])

        s.configure("Segment.Toolbutton", background=FIELD, foreground=MUTED, bordercolor=BORDER,
                    lightcolor=FIELD, darkcolor=FIELD, focuscolor=FIELD, padding=(10, 8), anchor="center",
                    relief="flat", borderwidth=1)
        s.map("Segment.Toolbutton",
              background=[("selected", ACCENT), ("active", HOVER)],
              foreground=[("selected", "#ffffff"), ("active", TEXT)],
              bordercolor=[("selected", ACCENT)],
              lightcolor=[("selected", ACCENT), ("active", HOVER)],
              darkcolor=[("selected", ACCENT), ("active", HOVER)],
              relief=[("pressed", "flat"), ("selected", "flat"), ("!selected", "flat")])

        s.layout("Pages.TNotebook.Tab", [])
        s.configure("Pages.TNotebook", background=PANEL, borderwidth=0, tabmargins=0, padding=0,
                    bordercolor=PANEL, lightcolor=PANEL, darkcolor=PANEL)

        s.configure("TCheckbutton", background=PANEL, foreground=TEXT, focuscolor=PANEL, padding=(0, 3),
                    indicatorbackground=FIELD, indicatorforeground="#ffffff", indicatormargin=(0, 0, 8, 0),
                    bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD)
        s.map("TCheckbutton", background=[("active", PANEL)], foreground=[("disabled", DISABLED)],
              indicatorbackground=[("disabled", BG), ("selected", ACCENT), ("pressed", HOVER)],
              indicatorforeground=[("disabled", DISABLED)])

        s.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT, bordercolor=BORDER,
                    lightcolor=FIELD, darkcolor=FIELD, padding=(8, 6))
        s.map("TEntry", bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
              darkcolor=[("focus", ACCENT)], fieldbackground=[("disabled", BG)], foreground=[("disabled", DISABLED)])
        s.configure("TCombobox", fieldbackground=FIELD, background=FIELD, foreground=TEXT, arrowcolor=MUTED,
                    bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD, padding=(8, 6),
                    selectbackground=FIELD, selectforeground=TEXT)
        s.map("TCombobox", fieldbackground=[("readonly", FIELD)], selectbackground=[("readonly", FIELD)],
              selectforeground=[("readonly", TEXT)], background=[("active", HOVER)],
              bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)], darkcolor=[("focus", ACCENT)])
        root.option_add("*TCombobox*Listbox.background", FIELD)
        root.option_add("*TCombobox*Listbox.foreground", TEXT)
        root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        root.option_add("*TCombobox*Listbox.font", (ui, 10))

        s.configure("Horizontal.TProgressbar", troughcolor=FIELD, background=ACCENT, bordercolor=FIELD,
                    lightcolor=ACCENT, darkcolor=ACCENT, thickness=6)
        s.layout("Dark.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {
            "sticky": "ns", "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        s.configure("Dark.Vertical.TScrollbar", troughcolor=LOG_BG, background=BORDER, bordercolor=LOG_BG,
                    lightcolor=BORDER, darkcolor=BORDER, gripcount=0, arrowsize=12)
        s.map("Dark.Vertical.TScrollbar", background=[("active", DISABLED)],
              lightcolor=[("active", DISABLED)], darkcolor=[("active", DISABLED)])

        s.layout("Dark.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.configure("Dark.Treeview", background=LOG_BG, fieldbackground=LOG_BG, foreground=TEXT, borderwidth=0,
                    rowheight=int(26 * dpi), font=(ui, 9))
        s.map("Dark.Treeview", background=[("selected", ACCENT)], foreground=[("selected", "#ffffff")])
        s.configure("Dark.Treeview.Heading", background=PANEL, foreground=MUTED, relief="flat", borderwidth=0,
                    font=(ui, 9, "bold"), padding=(8, 6))
        s.map("Dark.Treeview.Heading", background=[("active", HOVER)])

    def card(self, parent, title=None, expand=False):
        outer = tk.Frame(parent, bg=PANEL, bd=0, highlightthickness=1,
                         highlightbackground=BORDER, highlightcolor=BORDER)
        outer.pack(fill="both" if expand else "x", expand=expand, pady=(0, 12))
        inner = ttk.Frame(outer, style="Card.TFrame", padding=(16, 14, 16, 16))
        inner.pack(fill="both", expand=True)
        if title:
            ttk.Label(inner, text=title, style="Card.TLabel").pack(anchor="w")
        return inner

    def hint(self, parent, text="", **pack):
        lbl = ttk.Label(parent, text=text, style="Hint.TLabel", justify="left", wraplength=int(430 * self.dpi))
        lbl.bind("<Configure>", lambda e: lbl.configure(wraplength=max(60, e.width - 4)))
        lbl.pack(fill="x", **pack)
        return lbl

    def field(self, parent, title, hint):
        box = ttk.Frame(parent, style="Card.TFrame")
        box.pack(fill="x", pady=(12, 0))
        ttk.Label(box, text=title, style="Field.TLabel").pack(anchor="w")
        self.hint(box, hint, pady=(1, 6))
        return box

    def path_row(self, parent, var, buttons):
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="x")
        entry = ttk.Entry(row, textvariable=var)
        entry.pack(side="left", fill="x", expand=True)
        made = []
        for text, command in buttons:
            button = ttk.Button(row, text=text, style="Small.TButton", command=command, cursor="hand2")
            button.pack(side="left", padx=(8, 0))
            made.append(button)
        return entry, made

    def segmented(self, parent, var, items, command):
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="x", pady=(12, 0))
        for i, (text, value) in enumerate(items):
            row.columnconfigure(i, weight=1, uniform="segment")
            ttk.Radiobutton(row, text=text, value=value, variable=var, command=command,
                            style="Segment.Toolbutton", cursor="hand2").grid(row=0, column=i, sticky="ew")

    def setting(self, parent, title, hint, build):
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="x", pady=(14, 0))
        control = ttk.Frame(row, style="Card.TFrame")
        control.pack(side="right", anchor="n", padx=(16, 0))
        text = ttk.Frame(row, style="Card.TFrame")
        text.pack(side="left", fill="x", expand=True)
        ttk.Label(text, text=title, style="Field.TLabel").pack(anchor="w")
        self.hint(text, hint, pady=(1, 0))
        build(control)

    def build(self):
        root = self.root
        header = ttk.Frame(root, padding=(24, 18, 24, 4))
        header.pack(fill="x")
        header.columnconfigure(0, weight=1)
        titles = ttk.Frame(header)
        titles.grid(row=0, column=0, sticky="w")
        ttk.Label(titles, image=self.icon_small, style="Subtitle.TLabel").pack(side="left", padx=(0, 14))
        text = ttk.Frame(titles)
        text.pack(side="left")
        line = ttk.Frame(text)
        line.pack(anchor="w")
        ttk.Label(line, text="TXD Batch Resizer", style="Title.TLabel").pack(side="left")
        ttk.Label(line, text=f"v{__version__}", style="Subtitle.TLabel").pack(side="left", padx=(8, 0), pady=(8, 0))
        ttk.Label(text, text="Batch-downscale GTA texture dictionaries and rebuild their mipmaps.",
                  style="Subtitle.TLabel").pack(anchor="w", pady=(2, 0))
        self.build_presets(header)

        body = ttk.Frame(root, padding=(24, 12, 24, 12))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, minsize=int(500 * self.dpi))
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        left, right = ttk.Frame(body), ttk.Frame(body)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        right.grid(row=0, column=1, sticky="nsew")

        self.build_run_panel(left)
        self.left = Scroller(left, int(24 * self.dpi), int(620 * self.dpi))
        self.left.pack(fill="both", expand=True)
        self.build_folders(self.left.inner)
        self.build_settings(self.left.inner)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            root.bind_all(sequence, self.left.wheel, add="+")
        root.bind_class("TCombobox", "<MouseWheel>", lambda e: self.left.wheel(e) or "break")
        self.build_results(right)
        self.build_views(right)
        self.toggle_inplace()

    def build_presets(self, header):
        box = ttk.Frame(header)
        box.grid(row=0, column=1, sticky="se")
        ttk.Label(box, text="Preset", style="Subtitle.TLabel").pack(side="left", padx=(0, 8))
        self.preset_box = ttk.Combobox(box, textvariable=self.preset, state="readonly", width=28)
        self.preset_box.pack(side="left")
        self.preset_box.bind("<<ComboboxSelected>>", lambda e: self.on_preset())
        ttk.Button(box, text="Save", style="Small.TButton", command=self.save_preset, cursor="hand2").pack(
            side="left", padx=(8, 0))
        self.delete_btn = ttk.Button(box, text="Delete", style="Small.TButton", command=self.delete_preset,
                                     state="disabled")
        self.delete_btn.pack(side="left", padx=(6, 0))
        self.refresh_presets()

    def build_run_panel(self, parent):
        run = ttk.Frame(parent)
        run.pack(side="bottom", fill="x")
        top = tk.Frame(run, bg=BG, height=30)
        top.pack(fill="x")
        top.pack_propagate(False)
        self.status = ttk.Label(top, text="Ready", style="Status.TLabel")
        self.status.pack(side="left")
        self.open_btn = ttk.Button(top, text="Open output folder", style="Small.TButton",
                                   command=self.open_output, cursor="hand2")
        self.bar = ttk.Progressbar(run, mode="determinate", style="Horizontal.TProgressbar")
        self.bar.pack(fill="x", pady=(2, 14))
        buttons = ttk.Frame(run)
        buttons.pack(fill="x")
        self.start_btn = ttk.Button(buttons, text="Start processing", style="Accent.TButton",
                                    command=lambda: self.start(False), cursor="hand2")
        self.start_btn.pack(side="left", fill="x", expand=True)
        self.dry_btn = ttk.Button(buttons, text="Dry run", command=lambda: self.start(True), cursor="hand2")
        self.dry_btn.pack(side="left", padx=(8, 0))
        self.stop_btn = ttk.Button(buttons, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(8, 0))

    def build_folders(self, parent):
        c = self.card(parent, "Folders")
        grid = ttk.Frame(c, style="Card.TFrame")
        grid.pack(fill="x", pady=(10, 0))
        grid.columnconfigure(1, weight=1)
        ttk.Label(grid, text="Input", style="Field.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 14))
        ttk.Entry(grid, textvariable=self.in_dir).grid(row=0, column=1, sticky="ew")
        for i, (text, command) in enumerate((("Folder", self.pick_input), ("File", self.pick_img))):
            ttk.Button(grid, text=text, style="Small.TButton", command=command, cursor="hand2").grid(
                row=0, column=2 + i, padx=(8, 0))
        ttk.Label(grid, text="Output", style="Field.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 14), pady=(8, 0))
        self.out_entry = ttk.Entry(grid, textvariable=self.out_dir)
        self.out_entry.grid(row=1, column=1, sticky="ew", pady=(8, 0))
        self.out_button = ttk.Button(grid, text="Browse", style="Small.TButton", command=self.pick_output,
                                     cursor="hand2")
        self.out_button.grid(row=1, column=2, columnspan=2, sticky="ew", padx=(8, 0), pady=(8, 0))
        self.hint(c, "Input: a folder of .txd files, one .txd, or an .img archive (its .dir file is found "
                     "automatically). Output: where results are saved. Originals stay untouched unless "
                     "Overwrite is ticked.", pady=(8, 0))
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x", pady=(10, 0))
        checks = ttk.Frame(row, style="Card.TFrame")
        checks.pack(side="left")
        ttk.Checkbutton(checks, text="Include subfolders", variable=self.recursive).pack(anchor="w")
        ttk.Checkbutton(checks, text="Overwrite the originals (files or the .img itself)", variable=self.inplace,
                        command=self.toggle_inplace).pack(anchor="w")
        self.backup_check = ttk.Checkbutton(checks, text="Keep a .bak backup of each original", variable=self.backup)
        self.backup_check.pack(anchor="w", padx=(24, 0))
        ttk.Button(row, text="Restore backups", style="Small.TButton", command=self.restore_backups_ui,
                   cursor="hand2").pack(side="right", anchor="n")

    def build_settings(self, parent):
        c = self.card(parent)
        self.segmented(c, self.tab, [(t, t) for t in TABS], self.show_tab)
        self.pages = ttk.Frame(c, style="Card.TFrame")
        self.pages.pack(fill="x", pady=(2, 0))
        self.pages.columnconfigure(0, weight=1)
        self.page = {}
        for name in TABS:
            frame = ttk.Frame(self.pages, style="Card.TFrame")
            frame.grid(row=0, column=0, sticky="nsew")
            self.page[name] = frame
        self.build_resolution(self.page["Resolution"])
        self.build_mipmaps(self.page["Mipmaps"])
        self.build_filters(self.page["Filters"])
        self.build_quality(self.page["Advanced"])
        self.build_import(self.page["IMG"])

    def build_resolution(self, page):
        self.segmented(page, self.mode, [("2×", "2"), ("3×", "3"), ("4×", "4"), ("Factor", "factor"), ("Custom", "custom")],
                       self.refresh)
        self.res_hint = self.hint(page, pady=(10, 0))
        holder = ttk.Frame(page, style="Card.TFrame", height=int(44 * self.dpi))
        holder.pack(fill="x", pady=(6, 0))
        holder.pack_propagate(False)
        self.factor = ttk.Frame(holder, style="Card.TFrame")
        ttk.Label(self.factor, text="Divide by", style="Field.TLabel").pack(side="left")
        ttk.Entry(self.factor, textvariable=self.scale, width=7, justify="center").pack(side="left", padx=(8, 4))
        ttk.Label(self.factor, text="×", style="Hint.TLabel").pack(side="left")
        self.custom = ttk.Frame(holder, style="Card.TFrame")
        ttk.Label(self.custom, text="Method", style="Field.TLabel").pack(side="left")
        combo = ttk.Combobox(self.custom, textvariable=self.method, values=[M_FACTOR, M_SIDE, M_FIXED],
                             state="readonly", width=20)
        combo.pack(side="left", padx=(8, 20))
        combo.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        self.inputs = ttk.Frame(self.custom, style="Card.TFrame")
        self.inputs.pack(side="left")
        self.example = ttk.Label(page, text="", style="Hint.TLabel")
        self.example.pack(anchor="w", pady=(2, 0))
        self.setting(page, "Size rounding",
                     "The game engine expects power-of-two sizes. Turning rounding off keeps exact sizes but may "
                     "cause rendering glitches.",
                     lambda f: ttk.Combobox(f, textvariable=self.rounding, values=list(ROUNDING),
                                            state="readonly", width=21).pack())
        self.setting(page, "Minimum size", "Textures are never reduced below this side length.",
                     lambda f: (ttk.Entry(f, textvariable=self.min_size, width=6, justify="center").pack(side="left"),
                                ttk.Label(f, text="px", style="Hint.TLabel").pack(side="left", padx=(6, 0))))

    def build_mipmaps(self, page):
        self.segmented(page, self.mip, [("Keep existing", "keep"), ("Generate", "add"), ("Remove", "remove")],
                       self.refresh)
        self.mip_hint = self.hint(page, pady=(10, 12))
        ttk.Checkbutton(page, text="Use trilinear filtering on mipmapped textures", variable=self.mip_filter).pack(anchor="w")
        self.hint(page, "Sets the texture filter to linear mip-linear so the game blends between mip levels.",
                  padx=(24, 0))
        self.setting(page, "Smallest mip level",
                     "Levels below this size are not generated and are trimmed from existing chains. "
                     "1 keeps the full chain; 4 drops the tiny 2×2 and 1×1 levels.",
                     lambda f: (ttk.Entry(f, textvariable=self.mip_floor, width=6, justify="center").pack(side="left"),
                                ttk.Label(f, text="px", style="Hint.TLabel").pack(side="left", padx=(6, 0))))
        ttk.Checkbutton(page, text="Gamma-correct mip generation", variable=self.mip_gamma).pack(anchor="w", pady=(12, 0))
        self.hint(page, "Averages in linear light so distant textures keep their brightness. "
                        "Transparent textures are always averaged with their alpha taken into account.",
                  padx=(24, 0))

    def build_filters(self, page):
        box = self.field(page, "Per-file rules",
                         "Different settings per file, first match wins: pattern=2x, 1.5x, 512px or keep. "
                         "Example: vehicle*.txd=2x; player.txd=keep; *=512px")
        ttk.Entry(box, textvariable=self.rules).pack(fill="x")
        box = self.field(page, "Skip files",
                         "File names matching these patterns are left untouched, for example: "
                         "hud.txd, fonts*.txd, radar*.txd")
        ttk.Entry(box, textvariable=self.skip_files).pack(fill="x")
        box = self.field(page, "Skip textures",
                         "Texture names matching these patterns are left untouched, for example: *plate*, font*. "
                         "Write file.txd:name to limit a pattern to one file. You can also pick textures in the "
                         "Textures view.")
        ttk.Entry(box, textvariable=self.skip_textures).pack(fill="x")
        box = self.field(page, "Match original sizes",
                         "Resize each texture to the size it has in the original game files, so every size matches "
                         "exactly. Pick the original models folder or an .img (for example gta3.img).")
        self.path_row(box, self.reference, [("Folder", self.pick_reference_dir), ("IMG", self.pick_reference_img)])
        ttk.Checkbutton(box, text="Leave textures that are not in the original files unchanged",
                        variable=self.ref_keep).pack(anchor="w", pady=(6, 0))
        self.setting(page, "Leave small textures alone",
                     "Textures whose longest side is below this value are not resized. Set 0 to disable.",
                     lambda f: (ttk.Entry(f, textvariable=self.skip_below, width=6, justify="center").pack(side="left"),
                                ttk.Label(f, text="px", style="Hint.TLabel").pack(side="left", padx=(6, 0))))

    def build_quality(self, page):
        workers = ["Auto"] + [str(i) for i in range(1, min(os.cpu_count() or 4, 32) + 1)]
        self.setting(page, "Resampling filter", "Lanczos gives the sharpest result. Box is the fastest.",
                     lambda f: ttk.Combobox(f, textvariable=self.resampling, values=list(RESAMPLING),
                                            state="readonly", width=21).pack())
        self.setting(page, "Sharpening",
                     "Adds a little contrast after resizing to counter the softness of smaller textures.",
                     lambda f: ttk.Combobox(f, textvariable=self.sharpen, values=list(SHARPEN_LABELS),
                                            state="readonly", width=21).pack())
        self.setting(page, "Compression quality",
                     "Applies to DXT textures. High improves colour accuracy slightly but is slower; "
                     "Fast suits very large batches.",
                     lambda f: ttk.Combobox(f, textvariable=self.quality, values=list(QUALITY_LABELS),
                                            state="readonly", width=21).pack())
        self.setting(page, "Parallel workers",
                     "How many files are processed at the same time. Auto leaves one core free so the PC stays responsive.",
                     lambda f: ttk.Combobox(f, textvariable=self.workers, values=workers,
                                            state="readonly", width=21).pack())
        self.setting(page, "Fix non-power-of-two sizes",
                     "Textures whose sides are not powers of two are resized using the rounding mode. "
                     "Such textures often render wrongly in the game.",
                     lambda f: ttk.Checkbutton(f, variable=self.fix_npot).pack())

    def build_import(self, page):
        box = self.field(page, "Import into archive",
                         "Replaces entries of this IMG with the input folder's files and adds the missing ones. "
                         "Leave empty for normal processing. A new copy is written to the output folder unless "
                         "Overwrite is ticked.")
        self.path_row(box, self.import_img, [("Browse", self.pick_import)])
        ttk.Checkbutton(page, text="Downscale TXD files with the current settings first",
                        variable=self.import_convert).pack(anchor="w", pady=(14, 0))
        ttk.Checkbutton(page, text="Add files that are not in the archive yet", variable=self.import_add).pack(
            anchor="w")
        self.hint(page, "Files are matched to entries by name, ignoring case. Names longer than 23 characters "
                        "cannot be stored in an IMG.", pady=(8, 0))
        ttk.Checkbutton(page, text="Shrink the IMG file (rebuilds the layout)", variable=self.img_compact).pack(
            anchor="w", pady=(14, 0))
        self.hint(page, "Off by default: every entry keeps its original position and the file size stays the same, "
                        "which is the safest for the game. The textures inside are still smaller.",
                  padx=(24, 0))

    def build_results(self, parent):
        c = self.card(parent)
        head = ttk.Frame(c, style="Card.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text="Results", style="Card.TLabel").pack(side="left")
        self.export_btn = ttk.Button(head, text="Export CSV", style="Small.TButton", command=self.export_report,
                                     state="disabled", cursor="hand2")
        self.export_btn.pack(side="right")
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x", pady=(10, 0))
        self.stat_value, self.stat_caption = {}, {}
        for i, (key, caption) in enumerate((("files", "Files processed"), ("textures", "Textures modified"),
                                            ("saved", "Space saved"))):
            box = ttk.Frame(row, style="Card.TFrame")
            box.grid(row=0, column=i, sticky="w", padx=(0, 28))
            self.stat_value[key] = ttk.Label(box, text="–", style="Stat.TLabel")
            self.stat_value[key].pack(anchor="w")
            self.stat_caption[key] = ttk.Label(box, text=caption, style="Hint.TLabel")
            self.stat_caption[key].pack(anchor="w")

    def build_views(self, parent):
        c = self.card(parent, expand=True)
        self.segmented(c, self.view, [(v, v) for v in VIEWS], self.show_view)
        self.views = ttk.Notebook(c, style="Pages.TNotebook", height=1)
        self.views.pack(fill="both", expand=True, pady=(10, 0))
        self.view_page = {}
        for name in VIEWS:
            frame = ttk.Frame(self.views, style="Card.TFrame")
            self.views.add(frame, text=name)
            self.view_page[name] = frame
        self.build_log(self.view_page["Activity"])
        self.build_inspector(self.view_page["Textures"])

    def build_log(self, page):
        head = ttk.Frame(page, style="Card.TFrame")
        head.pack(fill="x", pady=(0, 10))
        ttk.Button(head, text="Clear", style="Small.TButton", command=self.clear_log, cursor="hand2").pack(side="right")
        ttk.Button(head, text="Save log", style="Small.TButton", command=self.save_log, cursor="hand2").pack(
            side="right", padx=(0, 6))
        ttk.Checkbutton(head, text="Per-texture detail", variable=self.verbose).pack(side="right", padx=(0, 14))
        wrap = ttk.Frame(page, style="Card.TFrame")
        wrap.pack(fill="both", expand=True)
        self.log_box = tk.Text(wrap, bg=LOG_BG, fg=TEXT, insertbackground=TEXT, bd=0, relief="flat",
                               highlightthickness=1, highlightbackground=BORDER, highlightcolor=BORDER,
                               padx=10, pady=8, wrap="word", state="disabled", font=(self.mono, 9),
                               selectbackground=ACCENT, selectforeground="#ffffff", height=8)
        scroll = ttk.Scrollbar(wrap, orient="vertical", style="Dark.Vertical.TScrollbar", command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_box.pack(side="left", fill="both", expand=True)
        for tag, color in (("ok", OK_COLOR), ("fail", ERR_COLOR), ("warn", WARN_COLOR), ("dim", MUTED)):
            self.log_box.tag_configure(tag, foreground=color)
        self.log_box.tag_configure("head", foreground=TEXT, font=(self.mono, 9, "bold"))

    def build_inspector(self, page):
        top = ttk.Frame(page, style="Card.TFrame")
        top.pack(fill="x")
        self.file_box = ttk.Combobox(top, textvariable=self.inspect_file, state="readonly")
        self.file_box.pack(side="left", fill="x", expand=True)
        self.file_box.bind("<<ComboboxSelected>>", lambda e: self.load_inspected())
        ttk.Button(top, text="Reload", style="Small.TButton", command=self.refresh_sources, cursor="hand2").pack(
            side="left", padx=(8, 0))
        self.inspect_info = self.hint(page, "Choose an input folder or IMG archive to inspect its textures.",
                                      pady=(6, 8))
        wrap = ttk.Frame(page, style="Card.TFrame")
        wrap.pack(fill="both", expand=True)
        columns = (("name", "Texture", 150, True), ("format", "Format", 70, False), ("size", "Size", 80, False),
                   ("mips", "Mips", 44, False), ("result", "Result", 120, True))
        self.tree = ttk.Treeview(wrap, columns=[c[0] for c in columns], show="headings", height=5,
                                 selectmode="extended", style="Dark.Treeview")
        for key, title, width, stretch in columns:
            self.tree.heading(key, text=title, anchor="w")
            self.tree.column(key, width=int(width * self.dpi), anchor="w", stretch=stretch)
        scroll = ttk.Scrollbar(wrap, orient="vertical", style="Dark.Vertical.TScrollbar", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_preview())
        actions = ttk.Frame(page, style="Card.TFrame")
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="Keep selected unchanged", style="Small.TButton", cursor="hand2",
                   command=lambda: self.set_kept(True)).pack(side="left")
        ttk.Button(actions, text="Resize selected again", style="Small.TButton", cursor="hand2",
                   command=lambda: self.set_kept(False)).pack(side="left", padx=(8, 0))
        ttk.Checkbutton(actions, text="This file only", variable=self.scope_file).pack(side="left", padx=(14, 0))
        previews = ttk.Frame(page, style="Card.TFrame")
        previews.pack(fill="x", pady=(10, 0))
        self.box = int(150 * self.dpi)
        self.canvas, self.caption = [], []
        for col, title in enumerate(("Original", "Result")):
            previews.columnconfigure(col, weight=1)
            cell = ttk.Frame(previews, style="Card.TFrame")
            cell.grid(row=0, column=col)
            canvas = tk.Canvas(cell, width=self.box, height=self.box, bg=LOG_BG, highlightthickness=1,
                               highlightbackground=BORDER, bd=0)
            canvas.pack()
            caption = ttk.Label(cell, text=title, style="Hint.TLabel")
            caption.pack(pady=(4, 0))
            self.canvas.append(canvas)
            self.caption.append(caption)

    def fit_window(self):
        root = self.root
        self.show_tab()
        for _ in range(2):
            root.update_idletasks()
            self.left.canvas.configure(height=self.left.need())
            root.update_idletasks()
            x, y, aw, ah = work_area(root, self.dpi)
            margin = int(48 * self.dpi)
            w = min(max(root.winfo_reqwidth(), int(1120 * self.dpi)), aw - 16)
            h = min(root.winfo_reqheight(), ah - margin)
            root.geometry(f"{w}x{h}+{x + (aw - w) // 2}+{y + max(0, (ah - h - margin) // 3)}")
            root.update()
        root.minsize(min(int(w * 0.85), aw), min(h, int(560 * self.dpi)))

    def show_tab(self):
        self.page[self.tab.get()].tkraise()

    def show_view(self):
        self.views.select(self.view_page[self.view.get()])
        if self.view.get() == "Textures" and self.sources_key != (self.in_dir.get().strip(), self.recursive.get()):
            self.refresh_sources()

    def refresh(self):
        mode = self.mode.get()
        self.custom.pack_forget()
        self.factor.pack_forget()
        text = RESOLUTION_HINTS[mode]
        if mode == "custom":
            self.custom.pack(fill="x", pady=(6, 0))
            self.build_inputs()
            text += " " + METHOD_HINTS[self.method.get()]
        elif mode == "factor":
            self.factor.pack(fill="x", pady=(6, 0))
        self.res_hint.configure(text=text)
        self.mip_hint.configure(text=MIPMAP_HINTS[self.mip.get()])
        self.update_example()

    def update_example(self):
        try:
            o = self.options()
        except ValueError:
            self.example.configure(text="")
            return
        parts = []
        for w, h in ((1024, 1024), (512, 256), (256, 256)):
            tw, th = target_size(w, h, "dxt1", o)
            parts.append(f"{w}×{h} → {tw}×{th}" if (tw, th) != (w, h) else f"{w}×{h} (kept)")
        self.example.configure(text="Example:  " + "   ·   ".join(parts))

    def build_inputs(self):
        method = self.method.get()
        if method == self.method_shown:
            return
        self.method_shown = method
        for child in self.inputs.winfo_children():
            child.destroy()
        fields = {M_FACTOR: [("Divide by", self.scale, "×")],
                  M_SIDE: [("Max side", self.max_side, "px")],
                  M_FIXED: [("Width", self.fixed_w, "px"), ("Height", self.fixed_h, "px")]}[method]
        for label, var, unit in fields:
            ttk.Label(self.inputs, text=label, style="Field.TLabel").pack(side="left")
            ttk.Entry(self.inputs, textvariable=var, width=7, justify="center").pack(side="left", padx=(8, 4))
            ttk.Label(self.inputs, text=unit, style="Hint.TLabel").pack(side="left", padx=(0, 16))

    def on_change(self, *_):
        if self.loading:
            return
        self.update_example()
        if self.preset.get() != CUSTOM_PRESET:
            self.preset.set(CUSTOM_PRESET)
            self.sync_preset_buttons()
        if self.textures:
            if self.inspect_job:
                self.root.after_cancel(self.inspect_job)
            self.inspect_job = self.root.after(400, self.update_inspector)

    def refresh_presets(self):
        self.preset_box.configure(values=[CUSTOM_PRESET, *BUILTIN_PRESETS, *sorted(self.user_presets)])
        self.sync_preset_buttons()

    def sync_preset_buttons(self):
        self.delete_btn.configure(state="normal" if self.preset.get() in self.user_presets else "disabled")

    def on_preset(self):
        values = BUILTIN_PRESETS.get(self.preset.get()) or self.user_presets.get(self.preset.get())
        if values:
            self.restore(values)
            self.method_shown = None
            self.refresh()
            self.update_inspector()
        self.sync_preset_buttons()

    def save_preset(self):
        name = simpledialog.askstring("Save preset", "Preset name:", parent=self.root)
        name = (name or "").strip()[:40]
        if not name:
            return
        if name == CUSTOM_PRESET or name in BUILTIN_PRESETS:
            messagebox.showwarning("Save preset", "That name is reserved. Please choose another one.")
            return
        self.user_presets[name] = {key: getattr(self, key).get() for key in PRESET_KEYS}
        self.refresh_presets()
        self.preset.set(name)
        self.sync_preset_buttons()
        self.save_settings()

    def delete_preset(self):
        name = self.preset.get()
        if name in self.user_presets and messagebox.askyesno("Delete preset", f"Delete the preset '{name}'?"):
            del self.user_presets[name]
            self.preset.set(CUSTOM_PRESET)
            self.refresh_presets()
            self.save_settings()

    def toggle_inplace(self):
        inplace = self.inplace.get()
        state = "disabled" if inplace else "normal"
        self.out_entry.configure(state=state)
        self.out_button.configure(state=state)
        self.backup_check.configure(state="normal" if inplace else "disabled")

    def set_input(self, path):
        self.in_dir.set(path)
        parent = str(Path(path).parent if Path(path).is_file() else path).rstrip("/\\")
        if not self.out_dir.get() or self.out_dir.get() == self.auto_output:
            self.auto_output = parent + "_resized"
            self.out_dir.set(self.auto_output)
        if self.view.get() == "Textures":
            self.refresh_sources()

    def pick_input(self):
        d = filedialog.askdirectory(title="Select the folder containing .txd files")
        if d:
            self.set_input(d)

    def pick_img(self):
        f = filedialog.askopenfilename(title="Select an IMG archive or a single TXD file",
                                       filetypes=[("IMG archives and TXD files", "*.img *.txd"),
                                                  ("All files", "*.*")])
        if f:
            self.set_input(f)

    def pick_reference_dir(self):
        d = filedialog.askdirectory(title="Select the folder with the original .txd files or .img archives")
        if d:
            self.load_reference(d)

    def pick_reference_img(self):
        f = filedialog.askopenfilename(title="Select the original IMG archive",
                                       filetypes=[("IMG archives", "*.img"), ("All files", "*.*")])
        if f:
            self.load_reference(f)

    def load_reference(self, path):
        self.reference.set(path)
        self.set_status("Reading the reference sizes…")

        def work():
            try:
                index = ensure_reference(path)
                self.events.put(("ref", len(index), sum(len(v) for v in index.values()), None))
            except Exception as e:
                self.events.put(("ref", 0, 0, f"{type(e).__name__}: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def pick_import(self):
        f = filedialog.askopenfilename(title="Select the IMG archive to import into",
                                       filetypes=[("IMG archives", "*.img"), ("All files", "*.*")])
        if f:
            self.import_img.set(f)

    def pick_output(self):
        d = filedialog.askdirectory(title="Select the output folder")
        if d:
            self.out_dir.set(d)

    def restore_backups_ui(self):
        text = self.in_dir.get().strip()
        path = Path(text) if text else None
        folder = path.parent if path and path.is_file() else path
        if not folder or not folder.is_dir():
            messagebox.showwarning("Restore backups", "Choose an input folder first.")
            return
        found = find_backups(folder, self.recursive.get())
        if not found:
            messagebox.showinfo("Restore backups", "No .bak backups were found in this folder.")
            return
        if not messagebox.askyesno("Restore backups", f"Restore {plural(len(found), 'original file')} from the .bak "
                                                      "backups? The current files will be replaced."):
            return
        try:
            count = restore_backups(folder, self.recursive.get())
        except OSError as e:
            messagebox.showerror("Restore backups", str(e))
            return
        self.log(f"Restored {plural(count, 'file')} from .bak backups.", "head")
        self.sources_key = None

    def refresh_sources(self):
        self.sources_key = (self.in_dir.get().strip(), self.recursive.get())
        self.sources = {}
        text = self.sources_key[0]
        message = "Choose an input folder or IMG archive to inspect its textures."
        try:
            path = Path(text) if text else None
            if path and path.is_file() and path.suffix.lower() == ".img":
                self.sources = {e.name: ("img", path, e) for e in read_img_directory(path)
                                if e.name.lower().endswith(".txd")}
            elif path and path.is_file() and path.suffix.lower() == ".txd":
                self.sources = {path.name: ("file", path, None)}
            elif path and path.is_dir():
                paths = path.rglob("*") if self.recursive.get() else path.glob("*")
                files = sorted(p for p in paths if p.is_file() and p.suffix.lower() == ".txd")[:INSPECT_LIMIT]
                self.sources = {str(p.relative_to(path)): ("file", p, None) for p in files}
            if path and not self.sources:
                message = "No .txd files were found here."
        except (OSError, TxdError) as e:
            message = f"Cannot read this input: {e}"
        names = list(self.sources)
        self.file_box.configure(values=names)
        if self.inspect_file.get() not in self.sources:
            self.inspect_file.set(names[0] if names else "")
        self.inspect_info.configure(text=message)
        self.load_inspected()

    def safe_options(self):
        try:
            return self.options()
        except ValueError:
            return None

    def result_text(self, t, o):
        if o is None:
            return "–"
        eff = options_for(o, self.current_name)
        if eff is None:
            return "kept (rule)"
        plan = plan_texture(t, eff)
        if plan.state == "excluded":
            return "kept (skip list)"
        if plan.kind is None:
            return "skipped"
        if plan.noop:
            return "unchanged"
        return f"{plan.size[0]}×{plan.size[1]}, {plan.mips} mip" + ("" if plan.mips == 1 else "s")

    def set_kept(self, keep):
        selection = self.tree.selection()
        if not selection:
            self.inspect_info.configure(text="Select one or more textures first.")
            return
        scope = f"{self.current_name.lower()}:" if self.scope_file.get() else ""
        patterns = list(parse_patterns(self.skip_textures.get()))
        names = [self.textures[int(i)].tname.lower() for i in selection]
        for name in names:
            key = scope + re.sub(r"([*?\[])", r"[\1]", name)
            if keep and key not in patterns:
                patterns.append(key)
            elif not keep:
                patterns = [p for p in patterns if p != key]
        self.skip_textures.set(", ".join(patterns))
        if keep:
            self.inspect_info.configure(text=f"{plural(len(names), 'texture')} will be kept unchanged. "
                                             "They are listed under Filters → Skip textures.")
            return
        left = sorted({p for p in patterns if any(
            fnmatch.fnmatchcase(f"{self.current_name.lower()}:{n}" if ":" in p else n, p) for n in names)})
        self.inspect_info.configure(text=(f"Still kept by: {', '.join(left)}. Edit them under Filters → Skip textures."
                                          if left else f"{plural(len(names), 'texture')} will be resized again."))

    def clear_previews(self):
        self.preview_imgs = []
        for canvas, caption, title in zip(self.canvas, self.caption, ("Original", "Result")):
            canvas.delete("all")
            caption.configure(text=title)

    def load_inspected(self):
        self.tree.delete(*self.tree.get_children())
        self.textures = []
        self.clear_previews()
        name = self.inspect_file.get()
        if name not in self.sources:
            return
        kind, path, entry = self.sources[name]
        try:
            data = path.read_bytes() if kind == "file" else trim_txd(read_img_entry(path, entry))
            self.textures = list_textures(data)
        except (OSError, TxdError, struct.error) as e:
            self.inspect_info.configure(text=f"Cannot read this file: {e}")
            return
        self.current_name = Path(name).name
        o = self.safe_options()
        for i, t in enumerate(self.textures):
            self.tree.insert("", "end", iid=str(i), values=(t.tname, texture_format(t), f"{t.width}×{t.height}",
                                                              t.nmip, self.result_text(t, o)))
        pixels = sum(len(level) for t in self.textures for level in t.levels)
        self.inspect_info.configure(text=f"{plural(len(self.textures), 'texture')} · {fmt_size(pixels)} of pixel data. "
                                         "Select a texture to compare it with the result of the current settings.")
        if self.textures:
            self.tree.selection_set("0")

    def update_inspector(self):
        self.inspect_job = None
        if not self.textures:
            return
        o = self.safe_options()
        for i, t in enumerate(self.textures):
            self.tree.set(str(i), "result", self.result_text(t, o))
        self.show_preview()

    def show_preview(self):
        selection = self.tree.selection()
        if not selection:
            return
        t = self.textures[int(selection[0])]
        o = self.safe_options()
        eff = options_for(o, self.current_name) if o else None
        try:
            kind = classify(t)
            before = decode_texture(t, kind)
            converted = convert_texture(t, eff)[0] if eff else None
            after = decode_texture(converted, kind) if converted else before
        except (Unsupported, TxdError, ValueError, IndexError, struct.error):
            self.clear_previews()
            self.caption[0].configure(text="Preview unavailable for this texture")
            return
        scale = self.box / max(before.shape[:2])
        self.preview_imgs = []
        for canvas, caption, arr, title in zip(self.canvas, self.caption, (before, after), ("Original", "Result")):
            photo = tk.PhotoImage(data=photo_data(render_preview(arr, scale)))
            self.preview_imgs.append(photo)
            canvas.delete("all")
            canvas.create_image(self.box // 2, self.box // 2, image=photo)
            caption.configure(text=f"{title} · {arr.shape[1]}×{arr.shape[0]}")

    def log(self, text, tag=None):
        if tag is None:
            if text.startswith("[OK]"):
                tag = "ok"
            elif text.startswith("[FAILED]"):
                tag = "fail"
            elif "skipped '" in text or text.startswith(("Cancelled", "Excluded", "Files left unchanged", "Textures not resized", "Not included")):
                tag = "warn"
            elif text.startswith("      "):
                tag = "dim"
            elif text.startswith(("Found", "Archive", "Completed", "Total", "Dry run", "Restored")):
                tag = "head"
        self.log_box.configure(state="normal")
        self.log_box.insert("end", text + "\n", tag or ())
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def save_log(self):
        path = filedialog.asksaveasfilename(title="Save log", defaultextension=".txt",
                                            initialfile="txd_resizer_log.txt",
                                            filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            Path(path).write_text(self.log_box.get("1.0", "end-1c"), encoding="utf-8")
        except OSError as e:
            messagebox.showerror("Cannot save log", str(e))

    def export_report(self):
        path = filedialog.asksaveasfilename(title="Export report", defaultextension=".csv",
                                            initialfile="txd_report.csv",
                                            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        try:
            write_report(path, self.last_rows)
        except OSError as e:
            messagebox.showerror("Cannot export report", str(e))

    def set_status(self, text, color=TEXT):
        self.status.configure(text=text, foreground=color)

    def options(self):
        mode, method = self.mode.get(), self.method.get()
        o = Options(pot=ROUNDING[self.rounding.get()], filter=RESAMPLING[self.resampling.get()],
                    mipmaps=self.mip.get(), set_mip_filter=self.mip_filter.get(),
                    quality=QUALITY_LABELS[self.quality.get()], sharpen=SHARPEN_LABELS[self.sharpen.get()],
                    skip_files=parse_patterns(self.skip_files.get()),
                    skip_textures=parse_patterns(self.skip_textures.get()),
                    mip_gamma=self.mip_gamma.get(), fix_npot=self.fix_npot.get(),
                    reference=self.reference.get().strip(), ref_unmatched="keep" if self.ref_keep.get() else "resize")
        o.rules = parse_rules(self.rules.get())
        try:
            o.min_size = int(self.min_size.get())
            o.mip_floor = int(self.mip_floor.get() or 1)
            o.skip_below = int(self.skip_below.get() or 0)
            if mode == "factor":
                o.scale = float(self.scale.get().replace(",", "."))
            elif mode != "custom":
                o.scale = float(mode)
            elif method == M_FACTOR:
                o.scale = float(self.scale.get().replace(",", "."))
            elif method == M_SIDE:
                o.max_size = int(self.max_side.get())
            else:
                o.size = (int(self.fixed_w.get()), int(self.fixed_h.get()))
        except ValueError:
            raise ValueError("Please enter whole numbers for sizes. Only the factor may contain decimals.") from None
        if o.min_size < 1 or o.skip_below < 0 or o.mip_floor < 1 or (o.size and min(o.size) < 1) \
                or (method == M_SIDE and mode == "custom" and o.max_size < 1):
            raise ValueError("Sizes must be positive numbers.")
        if o.scale <= 1 and not (o.size or o.max_size):
            raise ValueError("The scale factor must be greater than 1.")
        return o

    def start(self, dry=False):
        if self.running:
            return
        src = self.in_dir.get().strip()
        if not os.path.exists(src):
            messagebox.showwarning("Input", "Please choose an existing input folder or IMG archive.")
            return
        try:
            o = self.options()
        except ValueError as e:
            messagebox.showwarning("Invalid settings", str(e))
            return
        imp = self.import_img.get().strip()
        if imp and not os.path.isfile(imp):
            messagebox.showwarning("Import", "The IMG archive to import into does not exist.")
            return
        if imp and src.lower().endswith(".img"):
            messagebox.showwarning("Import", "When importing, the input must be a folder or a file to import, "
                                             "not an IMG archive.")
            return
        inplace = self.inplace.get()
        target = "The IMG archive will be replaced" if imp or src.lower().endswith(".img") \
            else "The original files will be replaced"
        if inplace and not dry and not messagebox.askyesno(
                "Overwrite originals",
                target + (" (a .bak backup is kept)." if self.backup.get() else " WITHOUT a backup.") +
                "\n\nContinue?"):
            return
        dst = None if inplace else (self.out_dir.get().strip() or None)
        jobs = 0 if self.workers.get() == "Auto" else int(self.workers.get())
        self.save_settings()
        self.cancel.clear()
        self.started = time.time()
        self.last_progress = None
        self.running, self.dry = True, dry
        self.open_btn.pack_forget()
        for button in (self.start_btn, self.dry_btn):
            button.configure(state="disabled")
        self.export_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal", text="Stop")
        self.bar.configure(value=0)
        self.set_status("Analysing…" if dry else "Starting…")
        for key in ("files", "textures", "saved"):
            self.stat_value[key].configure(text="–")
        self.stat_caption["saved"].configure(text="Estimated space saved" if dry else "Space saved")
        self.view.set("Activity")
        self.show_view()
        self.log("-" * 60, "dim")
        args = (Path(src), Path(dst) if dst else None, o, self.recursive.get(), inplace, self.backup.get(),
                jobs, self.verbose.get(), dry, imp or None, self.import_convert.get(), self.import_add.get(),
                self.img_compact.get())
        threading.Thread(target=self.worker, args=args, daemon=True).start()

    def stop(self):
        if not self.running or self.cancel.is_set():
            return
        self.cancel.set()
        self.stop_btn.configure(state="disabled", text="Stopping…")
        self.set_status("Stopping…", WARN_COLOR)
        self.log("Stop requested.", "dim")

    def worker(self, src, dst, o, recursive, inplace, backup, jobs, verbose, dry, imp, convert, add, compact):
        try:
            sm = run_batch(src, dst, o, recursive, inplace, backup, jobs,
                           progress=lambda d, t, f=None: self.events.put(("progress", d, t, f)),
                           log=lambda m: self.events.put(("log", m)), verbose=verbose, cancel=self.cancel,
                           dry_run=dry, import_img=imp, convert=convert, add_new=add, compact=compact)
            self.events.put(("done", sm, None))
        except Exception as e:
            self.events.put(("log", f"[FAILED] {type(e).__name__}: {e}"))
            self.events.put(("done", None, f"{type(e).__name__}: {e}"))

    def finish(self, sm, err):
        self.running = False
        for button in (self.start_btn, self.dry_btn):
            button.configure(state="normal")
        self.stop_btn.configure(state="disabled", text="Stop")
        if err:
            self.set_status("Failed", ERR_COLOR)
            messagebox.showerror("Processing failed", err)
            return
        self.output_dir, self.last_rows = sm.output_dir, sm.rows
        self.export_btn.configure(state="normal" if sm.rows else "disabled")
        if not self.dry:
            self.open_btn.pack(side="right")
        before, after = (sm.bytes_in, sm.bytes_out)
        saved = (1 - after / before) * 100 if before else 0.0
        self.stat_value["files"].configure(text=str(sm.ok))
        self.stat_value["textures"].configure(text=str(sm.changed))
        self.stat_value["saved"].configure(text=f"{saved:.0f}%")
        self.stat_caption["saved"].configure(
            text=f"{'Estimated s' if self.dry else 'S'}pace saved ({fmt_size(before)} → {fmt_size(after)})")
        word = "Cancelled" if self.cancel.is_set() else ("Dry run complete" if self.dry else "Completed")
        self.set_status(f"{word}: {sm.ok} succeeded, {sm.failed} failed.", WARN_COLOR if sm.failed else OK_COLOR)

    def open_output(self):
        if not self.output_dir:
            return
        try:
            if sys.platform == "win32":
                os.startfile(self.output_dir)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(self.output_dir)])
        except OSError as e:
            messagebox.showerror("Cannot open folder", str(e))

    def render_progress(self):
        done, total, frac = self.last_progress
        if self.cancel.is_set():
            self.set_status("Stopping…", WARN_COLOR)
            return
        elapsed = int(time.time() - self.started)
        text = (f"{'Analysing' if self.dry else 'Processing'} file {min(done + 1, total)} of {total}"
                f" · {int(frac * 100)}% · {elapsed // 60}:{elapsed % 60:02d} elapsed")
        if 0.02 <= frac < 1 and elapsed >= 3:
            remaining = elapsed / frac * (1 - frac)
            text += (f" · about {int(remaining // 60)} min {int(remaining % 60):02d} s left" if remaining >= 60
                     else f" · about {int(remaining) + 1} s left")
        self.set_status(text + "…")

    def poll(self):
        try:
            while True:
                kind, *a = self.events.get_nowait()
                if kind == "log":
                    self.log(a[0])
                elif kind == "progress":
                    done, total, frac = a
                    frac = done / max(1, total) if frac is None else frac
                    self.last_progress = (done, total, frac)
                    self.bar.configure(maximum=1000, value=frac * 1000)
                    self.stat_value["files"].configure(text=f"{done} / {total}")
                    self.render_progress()
                elif kind == "ref":
                    files, textures, err = a
                    if err:
                        self.set_status(f"Reference: {err}", WARN_COLOR)
                    else:
                        self.set_status(f"Reference loaded: {plural(files, 'file')}, {plural(textures, 'texture')}.")
                        self.update_inspector()
                else:
                    self.finish(*a)
        except queue.Empty:
            pass
        if self.running and self.last_progress and time.time() - self.last_tick >= 0.5:
            self.last_tick = time.time()
            self.render_progress()
        self.root.after(100, self.poll)

    def on_close(self):
        if self.running:
            if not messagebox.askyesno("Processing in progress", "Files are still being processed. Stop and exit?"):
                return
            self.cancel.set()
            self.save_settings()
            os._exit(0)
        self.save_settings()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    multiprocessing.freeze_support()
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w"))
    args = sys.argv[1:]
    dropped = getattr(sys, "frozen", False) and len(args) == 1 and os.path.exists(args[0])
    if args and not dropped:
        return cli(args)
    if tk is None:
        print("tkinter is not available in this Python installation. Use the command line: "
              "python txd_resizer.py --help")
        return 1
    App(os.path.abspath(args[0]) if dropped else None).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
