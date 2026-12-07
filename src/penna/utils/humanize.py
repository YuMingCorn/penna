"""給人看的數字格式：時間長度與位元組數。"""
from __future__ import annotations


def format_duration(sec: float) -> str:
    """秒數寫成短字串。不到 9.95 秒用一位小數（0.0s 到 9.9s）；之後四捨五入到整秒，
    寫成 Ns、MmSs 或 HhMmSs（59.6 → 1m0s，3599.6 → 1h0m0s），所以不會出現 60s 或 1m60s。負數當成 0。"""
    sec = max(0.0, sec)
    if sec < 9.95:
        return f"{sec:.1f}s"
    total = int(round(sec))
    if total < 60:
        return f"{total}s"
    minutes, seconds = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{seconds}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes}m{seconds}s"


def fmt_bytes(n: int) -> str:
    """位元組數寫成 B、KB、MB、GB 或 TB（以 1024 進位）：512 → "512 B"，16_000_000 → "15.3 MB"。
    換單位看四捨五入後的值，所以不會出現 "1024.0 KB"。"""
    value, unit = float(max(0, n)), "B"
    for bigger in ("KB", "MB", "GB", "TB"):
        if round(value, 1) < 1024:
            break
        value, unit = value / 1024, bigger
    return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
