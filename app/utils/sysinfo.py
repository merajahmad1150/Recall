"""
sysinfo.py -- startup diagnostics for the log, and the network addresses shown at launch.

Writes the machine/environment details to the log on every start, so a bug report
(the log file) always says which Windows, Python, CPU, RAM, disk and library versions
it came from. API keys are never written.
"""

import os
import sys
import socket
import platform
import ipaddress
import shutil
from typing import Dict, List


def _ram_total_gb() -> float:
    try:
        import psutil
        return round(psutil.virtual_memory().total / 1024 ** 3, 1)
    except Exception:
        pass
    try:                                       # Windows without psutil
        import ctypes

        class MEMSTAT(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MEMSTAT()
        m.dwLength = ctypes.sizeof(MEMSTAT)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return round(m.ullTotalPhys / 1024 ** 3, 1)
    except Exception:
        return 0.0


def _version(mod: str) -> str:
    try:
        m = __import__(mod)
        return str(getattr(m, "__version__", None) or "installed")
    except Exception as e:
        return f"NOT AVAILABLE ({type(e).__name__})"


def system_info_lines(base_dir: str, cfg: Dict = None) -> List[str]:
    cfg = cfg or {}
    try:
        free_gb = round(shutil.disk_usage(base_dir).free / 1024 ** 3, 1)
    except Exception:
        free_gb = "?"
    ai = cfg.get("ai", {}) or {}
    ocr = cfg.get("gemini_ocr", {}) or {}
    rows = [
        ("os", platform.platform()),
        ("machine", platform.machine()),
        ("cpu", platform.processor() or "unknown"),
        ("cpu_count", os.cpu_count()),
        ("ram_total_gb", _ram_total_gb()),
        ("python", sys.version.split()[0] + f" ({sys.executable})"),
        ("app_dir", base_dir),
        ("app_drive_free_gb", free_gb),
        ("tesseract_on_path", bool(shutil.which("tesseract"))),
        ("ffmpeg_on_path", bool(shutil.which("ffmpeg"))),
        ("main_ai_provider", ai.get("provider", "not set")),
        ("main_ai_key_set", bool(ai.get("api_key"))),
        ("gemini_ocr_key_set", bool(ocr.get("api_key") or (ai.get("provider") == "gemini" and ai.get("api_key")))),
    ]
    for mod in ("flask", "waitress", "fitz", "pdfplumber", "PIL", "requests", "rapidfuzz",
                "sentence_transformers", "torch", "qrcode"):
        rows.append((f"lib_{mod}", _version(mod)))
    return [f"{k:<22} {v}" for k, v in rows]


def lan_addresses() -> List[Dict]:
    """Every IPv4 address of this PC, labelled. A Tailscale address (100.64.x.x - 100.127.x.x)  # scan:ignore
    only works for devices that also run Tailscale; a normal Wi-Fi address (192.168.x.x, 10.x.x.x,
    172.16-31.x.x) works for any phone/tablet on the same Wi-Fi."""
    found = set()
    try:                                       # the address Windows really uses to reach the network
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # scan:ignore
        found.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except Exception:
        pass
    out = []
    for ip in sorted(found):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_loopback or a.is_link_local or ip == "0.0.0.0":
            continue
        if a in ipaddress.ip_network("100.64.0.0/10"):  # scan:ignore
            kind, rank = "Tailscale (only devices running Tailscale)", 2
        elif a.is_private:
            kind, rank = "Wi-Fi / LAN (any device on the same Wi-Fi)", 1
        else:
            kind, rank = "other", 3
        out.append({"ip": ip, "kind": kind, "rank": rank})
    return sorted(out, key=lambda d: (d["rank"], d["ip"]))


def qr_ascii(url: str) -> str:
    """A scannable QR code drawn with text, or '' when the qrcode package is missing."""
    try:
        import qrcode
        import io
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        buf = io.StringIO()
        qr.print_ascii(out=buf, invert=True)
        return buf.getvalue()
    except Exception:
        return ""
