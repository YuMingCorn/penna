"""Human-readable formatting for durations, byte sizes, and compact SI token counts.

給人看的數字格式：時間長度、位元組數與緊湊 SI token 數。"""
from __future__ import annotations


def fmt_tokens_si(n: int | None) -> str:
    """將 token 數格式化為緊湊小寫 SI 單位（1 位小數）：
    < 1,000 顯示整數原值，1,000..999,949 顯示 k，>= 999,950 進位為 m（避免 1000.0k）。"""
    val = int(n or 0)
    sign = "-" if val < 0 else ""
    mag = abs(val)
    if mag < 1_000:
        return f"{sign}{mag}"
    k_tenths = (mag + 50) // 100
    if k_tenths < 10_000:
        whole, frac = divmod(k_tenths, 10)
        return f"{sign}{whole}.{frac}k"
    m_tenths = (mag + 50_000) // 100_000
    whole, frac = divmod(m_tenths, 10)
    return f"{sign}{whole}.{frac}m"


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
