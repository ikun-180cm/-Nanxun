#!/usr/bin/env python3
"""Convert visible voice messages to text, then let the normal OCR see the text.

Why not the built-in auto-translate?
------------------------------------
WeChat's "语音消息自动转成文字" setting only applies to newly received messages,
so every voice bubble already in the history stays unreadable. This tool drives
the per-bubble "语音转文字" menu action instead.

Why it never clicks blind
-------------------------
A right-click menu is dismissed by any stray click, and the item order differs by
version. So after opening the menu this grabs the popup, OCRs it, and clicks the
line that actually reads 语音转文字. If that line is not found, or the menu never
opened, it presses Esc and leaves the bubble untouched. Nothing else can be hit:
the second click only happens at a coordinate that already contains the expected
label.

Usage:
  python convert_voice.py --dry-run          # only report detected voice bubbles
  python convert_voice.py --max 5            # convert up to 5 in the current view
  python convert_voice.py --shot out.png     # convert, then save the crop
"""
from __future__ import annotations

import argparse
import ctypes
import re
import sys
import time
from ctypes import wintypes

import numpy as np
from PIL import Image

gdi32 = ctypes.windll.gdi32
user32 = ctypes.windll.user32


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


# GDI handles are pointer-sized. Without explicit argtypes ctypes narrows them to
# a 32-bit int and every call silently fails on a 64-bit build.
user32.GetDC.restype = wintypes.HDC
user32.GetDC.argtypes = [wintypes.HWND]
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.mouse_event.argtypes = [wintypes.DWORD, ctypes.c_int, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p]
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_void_p]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                            ctypes.c_void_p, ctypes.POINTER(BITMAPINFOHEADER), wintypes.UINT]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]

# Without this declaration, GetWindowRect reports physical pixels while the rest
# of the process works in logical pixels (desktop is scaled here), so every crop
# lands outside the window.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

MOUSE_LEFT_DOWN = 0x0002
MOUSE_LEFT_UP = 0x0004
MOUSE_RIGHT_DOWN = 0x0008
MOUSE_RIGHT_UP = 0x0010
VK_ESCAPE = 0x1B
SW_MAXIMIZE = 3

VOICE_RE = re.compile(r"^\s*\d{1,3}\s*[\"'″”’]?\s*[\)）]?\s*$")


def bring_to_front(hwnd) -> bool:
    """Raise WeChat and prove it worked before any click is sent.

    Windows refuses SetForegroundWindow from a background process, so a silent
    failure here would send the right-click into whatever window is actually in
    front. The return value gates every click in this script.
    """
    user32.ShowWindow(hwnd, 9)   # SW_RESTORE (undo minimize)
    time.sleep(0.3)
    user32.ShowWindow(hwnd, SW_MAXIMIZE)
    time.sleep(0.9)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.5)
    return user32.GetForegroundWindow() == hwnd


def find_wechat_window():
    hwnd = user32.FindWindowW(None, "微信")
    if hwnd:
        return hwnd
    hwnd = user32.FindWindowW("WeChatMainWndForPC", None)
    return hwnd or 0


def window_rect(hwnd):
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def compute_crop(rect):
    left, top, right, bottom = rect
    w, h = right - left, bottom - top
    x0 = left + int(min(w * 0.30, max(240, w * 0.172)))
    y0 = top + int(min(130, max(80, h * 0.08)))
    return x0, y0, w - (x0 - left), h - (y0 - top) - int(h * 0.20)


def grab(box):
    """GDI screen grab, the same path the capture script uses.

    PIL's ImageGrab returns a blank surface in this environment (DPI virtualisation
    plus a second monitor), so it is not used at all.
    """
    x0, y0, x1, y1 = box
    w, h = int(x1 - x0), int(y1 - y0)
    hdc = user32.GetDC(0)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(mem, bmp)
    gdi32.BitBlt(mem, 0, 0, w, h, hdc, int(x0), int(y0), 0x00CC0020)
    bi = BITMAPINFOHEADER()
    bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.biWidth = w
    bi.biHeight = -h
    bi.biPlanes = 1
    bi.biBitCount = 32
    bi.biCompression = 0
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)
    gdi32.SelectObject(mem, old)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(0, hdc)
    arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)
    return arr[:, :, 2::-1].copy()


def ocr(engine, arr):
    result, _ = engine(np.array(arr)[:, :, ::-1])
    out = []
    for item in result or []:
        box, text, score = item[0], str(item[1]).strip(), float(item[2])
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        out.append({"x0": min(xs), "x1": max(xs), "y0": min(ys), "y1": max(ys),
                    "text": text, "score": score})
    return out


def click(x, y, right=False):
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.06)
    if right:
        user32.mouse_event(MOUSE_RIGHT_DOWN, 0, 0, 0, 0)
        time.sleep(0.02)
        user32.mouse_event(MOUSE_RIGHT_UP, 0, 0, 0, 0)
    else:
        user32.mouse_event(MOUSE_LEFT_DOWN, 0, 0, 0, 0)
        time.sleep(0.02)
        user32.mouse_event(MOUSE_LEFT_UP, 0, 0, 0, 0)


def press_esc():
    user32.keybd_event(VK_ESCAPE, 0, 0, 0)
    time.sleep(0.02)
    user32.keybd_event(VK_ESCAPE, 0, 2, 0)


def find_menu_item(engine, px, py):
    """OCR the popup area and return the click point for 语音转文字, or None."""
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)
    box = (max(0, px - 40), max(0, py - 60), min(sw, px + 520), min(sh, py + 640))
    arr = grab(box)
    for item in ocr(engine, arr):
        t = item["text"].replace(" ", "")
        if "转文字" in t or "语音转" in t:
            cx = box[0] + (item["x0"] + item["x1"]) / 2
            cy = box[1] + (item["y0"] + item["y1"]) / 2
            return cx, cy, item["text"]
    return None


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max", type=int, default=5)
    ap.add_argument("--shot", default="")
    ap.add_argument("--wait", type=float, default=1.8)
    args = ap.parse_args()

    hwnd = find_wechat_window()
    if not hwnd:
        print("找不到微信主窗口", file=sys.stderr)
        return 2

    user32.ShowWindow(hwnd, SW_MAXIMIZE)
    time.sleep(0.8)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.4)

    if user32.GetForegroundWindow() != hwnd:
        if not bring_to_front(hwnd):
            print("微信没有切到前台（被其他窗口挡住）。已中止，未发送任何点击。", file=sys.stderr)
            print("请先手动点一下微信窗口，再重试。", file=sys.stderr)
            return 3

    x0, y0, cw, ch = compute_crop(window_rect(hwnd))
    print(f"采集区: ({x0},{y0}) {cw}x{ch}")

    from rapidocr_onnxruntime import RapidOCR
    engine = RapidOCR()

    arr = grab((x0, y0, x0 + cw, y0 + ch))
    items = ocr(engine, arr)

    voices = []
    for it in items:
        h = it["y1"] - it["y0"]
        w = it["x1"] - it["x0"]
        if VOICE_RE.match(it["text"]) and w < 140 and h < 46:
            cx = (it["x0"] + it["x1"]) / 2
            side = "R" if cx > cw * 0.5 else "L"
            voices.append((it, side))

    print(f"检出疑似语音条: {len(voices)}")
    for it, side in voices[:10]:
        print(f"  [{side}] '{it['text']}' @ ({it['x0']:.0f},{it['y0']:.0f}) {it['x1']-it['x0']:.0f}x{it['y1']-it['y0']:.0f}")

    if args.dry_run:
        if args.shot:
            from PIL import Image
            Image.fromarray(arr).save(args.shot)
            print(f"已保存: {args.shot}")
        return 0
    if not voices:
        return 0

    done = 0
    for it, side in voices:
        if done >= args.max:
            break
        # the clickable bubble is to the right of the duration label for left
        # bubbles and to the left for right bubbles; the label itself is inside
        # the bubble either way, so its centre is a safe target
        px = x0 + int((it["x0"] + it["x1"]) / 2)
        py = y0 + int((it["y0"] + it["y1"]) / 2)
        click(px, py, right=True)
        time.sleep(0.55)

        hit = find_menu_item(engine, px, py)
        if hit is None:
            print(f"  菜单里没有『语音转文字』，Esc 跳过 ({px},{py})")
            press_esc()
            time.sleep(0.25)
            continue

        mx, my, label = hit
        print(f"  点击『{label}』@ ({mx:.0f},{my:.0f})")
        click(mx, my)
        time.sleep(args.wait)
        press_esc()
        time.sleep(0.2)
        done += 1

    print(f"完成转换: {done}")

    if args.shot:
        arr = grab((x0, y0, x0 + cw, y0 + ch))
        from PIL import Image
        Image.fromarray(arr).save(args.shot)
        print(f"已保存: {args.shot}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
