"""
XAUUSD SMC/ICT Signal Bot (Telegram)
------------------------------------
Chi bao tin hieu, KHONG tu dat lenh. Khong co tin hieu nao dam bao thang.

Logic:
  1. Bias khung lon (H4/H1): cau truc HH-HL / LH-LL
  2. Setup M15 (SMC/ICT): Liquidity Sweep -> MSS/CHoCH -> FVG (entry 50% FVG)
  3. Premium/Discount: BUY o discount, SELL o premium (theo range H4)
  4. Kill Zone: London / New York (gio New York, tu xu ly DST)
  5. Vi mo: DXY va US10Y (nghich chieu vang)
  6. Tam ly/tin tuc: diem tu khoa tieu de tin (Google News RSS)
  7. Loc tin: tranh tin USD "High impact" (ForexFactory calendar)
  Chi gui khi tong diem >= MIN_SCORE va khong vi pham bo loc cung.
"""
import os
import json
import time
import logging
import datetime as dt
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import requests
import pandas as pd
import yfinance as yf

# ----------------------------- CONFIG -----------------------------
TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
SYMBOL = os.getenv("SYMBOL", "GC=F")          # vang futures; gia co the lech spot vai $
MIN_SCORE = int(os.getenv("MIN_SCORE", "70"))  # nguong diem gui tin hieu
COOLDOWN_HOURS = float(os.getenv("COOLDOWN_HOURS", "4"))
NEWS_BLOCK_BEFORE_MIN = 60                     # khong bao tin hieu truoc tin USD high 60 phut
NEWS_BLOCK_AFTER_MIN = 20                      # ... va sau tin 20 phut
LOCAL_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
NY_TZ = ZoneInfo("America/New_York")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("xau-bot")
_last_signal = {}  # direction -> datetime
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")


def load_state():
    """Doc trang thai chong lap tin hieu (dung cho che do RUN_ONCE tren GitHub Actions)."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            for k, v in json.load(f).items():
                _last_signal[int(k)] = dt.datetime.fromisoformat(v)
    except FileNotFoundError:
        pass
    except Exception as ex:
        log.warning("Doc state loi: %s", ex)


def save_state():
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({str(k): v.isoformat() for k, v in _last_signal.items()}, f)


# ----------------------------- DATA -------------------------------
def get_df(symbol, interval, period):
    df = yf.download(symbol, interval=interval, period=period,
                     progress=False, auto_adjust=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.rename(columns=str.lower)[["open", "high", "low", "close"]].dropna()
    df.index = (df.index.tz_localize("UTC") if df.index.tz is None
                else df.index.tz_convert("UTC"))
    return df


def drop_unclosed(df, minutes):
    """Bo nen dang chay do dang."""
    if len(df) and df.index[-1] + pd.Timedelta(minutes=minutes) > pd.Timestamp.now(tz="UTC"):
        return df.iloc[:-1]
    return df


def mirror(df):
    """Lat guong gia (nhan -1) de dung chung logic BUY cho SELL."""
    return pd.DataFrame({"open": -df.open, "high": -df.low,
                         "low": -df.high, "close": -df.close}, index=df.index)


def atr(df, n=14):
    tr = pd.concat([df.high - df.low,
                    (df.high - df.close.shift()).abs(),
                    (df.low - df.close.shift()).abs()], axis=1).max(axis=1)
    return float(tr.rolling(n).mean().iloc[-1])


# ----------------------------- SMC CORE ---------------------------
def swings(df, n=2):
    """Fractal swing high/low. Tra ve list (index, price)."""
    h, l = df.high.values, df.low.values
    highs, lows = [], []
    for i in range(n, len(df) - n):
        if h[i] == max(h[i - n:i + n + 1]):
            highs.append((i, h[i]))
        if l[i] == min(l[i - n:i + n + 1]):
            lows.append((i, l[i]))
    return highs, lows


def trend(df, n=2):
    """+1 tang (HH+HL), -1 giam (LH+LL), 0 di ngang."""
    highs, lows = swings(df, n)
    if len(highs) < 2 or len(lows) < 2:
        return 0
    hh = highs[-1][1] > highs[-2][1]
    hl = lows[-1][1] > lows[-2][1]
    if hh and hl:
        return 1
    if not hh and not hl:
        return -1
    return 0


def setup_long(df, lookback=40):
    """
    Setup BUY kieu ICT: sweep sell-side liquidity -> MSS len -> retrace ve FVG tang.
    Tra ve dict hoac None.
    """
    n = 2
    h, l, c = df.high.values, df.low.values, df.close.values
    N = len(df)
    if N < lookback + 10:
        return None
    a = atr(df)
    sh, sl = swings(df, n)

    # 1) Liquidity sweep: quet day swing low truoc do roi dong cua quay lai tren
    k = None
    for i in range(N - lookback, N - 3):
        prev = [p for (idx, p) in sl if idx < i]
        if not prev:
            continue
        ref = prev[-1]
        if l[i] < ref and max(c[i:i + 3]) > ref:
            k = i
            sweep_level = ref
    if k is None:
        return None

    # 2) MSS/CHoCH: dong cua pha swing high gan nhat truoc sweep
    prev_highs = [p for (idx, p) in sh if idx < k]
    if not prev_highs:
        return None
    ref_high = prev_highs[-1]
    j = next((x for x in range(k + 1, N) if c[x] > ref_high), None)
    if j is None:
        return None

    # 3) FVG tang sinh ra sau sweep (displacement), chua bi lap hoan toan
    zone = None
    for i in range(k + 1, N):
        if i >= 2 and l[i] > h[i - 2] and i <= j + 2:
            zl, zh = h[i - 2], l[i]
            if i + 1 >= N or l[i + 1:].min() > zl:
                zone = (zl, zh)
    if zone is None:
        return None
    zl, zh = zone
    entry = (zl + zh) / 2

    # Gia phai dang o gan/trong vung FVG (khong qua xa)
    dist = c[-1] - entry
    if not (-0.5 * a <= dist <= 2 * a):
        return None

    sl_price = float(l[k:].min()) - 0.25 * a
    risk = entry - sl_price
    if not (0.5 * a <= risk <= 5 * a):
        return None

    tp1 = entry + 2 * risk
    liq = [p for (_, p) in sh if p > tp1]
    tp2 = min(liq) if liq else entry + 3 * risk
    return dict(entry=entry, sl=sl_price, tp1=tp1, tp2=tp2,
                sweep=sweep_level, fvg=(zl, zh), risk=risk)


# ----------------------------- FILTERS ----------------------------
def kill_zone(now_utc):
    ny = now_utc.astimezone(NY_TZ)
    t = ny.hour + ny.minute / 60
    if 2 <= t < 5:
        return "London"
    if 7 <= t < 10:
        return "New York"
    return None


def usd_events():
    """Tin USD high impact trong tuan (ForexFactory)."""
    try:
        r = requests.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=15)
        r.raise_for_status()
        out = []
        for e in r.json():
            if e.get("country") == "USD" and e.get("impact") == "High":
                t = dt.datetime.fromisoformat(e["date"]).astimezone(dt.timezone.utc)
                out.append((t, e.get("title", "")))
        return sorted(out)
    except Exception as ex:
        log.warning("Calendar loi: %s", ex)
        return None


def news_blackout(events, now):
    if events is None:
        return False, None  # khong lay duoc lich -> khong chan, nhung se canh bao
    for t, title in events:
        if t - dt.timedelta(minutes=NEWS_BLOCK_BEFORE_MIN) <= now <= t + dt.timedelta(minutes=NEWS_BLOCK_AFTER_MIN):
            return True, f"{title} ({t.astimezone(LOCAL_TZ):%H:%M})"
    return False, None


def macro_points(direction):
    """DXY & US10Y nghich chieu vang: BUY vang can DXY/US10Y yeu (gia < EMA50 H1)."""
    pts, notes = 0.0, []
    for sym, name in (("DX-Y.NYB", "DXY"), ("^TNX", "US10Y")):
        try:
            d = get_df(sym, "1h", "15d")
            ema = d.close.ewm(span=50).mean().iloc[-1]
            state = -1 if d.close.iloc[-1] < ema else 1   # -1: yeu, +1: manh
            ok = state == -direction
            pts += 7.5 if ok else 0
            notes.append(f"{name} {'↓' if state < 0 else '↑'} {'✓' if ok else '✗'}")
        except Exception as ex:
            notes.append(f"{name} n/a")
            log.warning("Macro %s loi: %s", name, ex)
    return pts, notes


BULL = ["rate cut", "dovish", "safe haven", "safe-haven", "geopolitic", "weaker dollar",
        "weak dollar", "dollar slips", "dollar falls", "yields fall", "gold rises",
        "gold gains", "gold jumps", "gold surges", "gold climbs", "record high", "gold holds"]
BEAR = ["rate hike", "hawkish", "strong dollar", "stronger dollar", "dollar rises",
        "dollar gains", "yields rise", "yields jump", "gold falls", "gold drops",
        "gold slips", "gold slides", "gold tumbles", "profit-taking", "strong jobs"]


def sentiment():
    """Diem tam ly -1..1 tu tieu de tin 24h gan nhat (rat tho, chi mang tinh tham khao)."""
    try:
        url = ("https://news.google.com/rss/search?q=gold+price+OR+Fed+OR+dollar+OR+yields"
               "&hl=en-US&gl=US&ceid=US:en")
        r = requests.get(url, timeout=15)
        root = ET.fromstring(r.content)
        now = dt.datetime.now(dt.timezone.utc)
        bull = bear = 0
        for it in root.iter("item"):
            try:
                if now - parsedate_to_datetime(it.findtext("pubDate")) > dt.timedelta(hours=24):
                    continue
            except Exception:
                pass
            title = (it.findtext("title") or "").lower()
            bull += sum(k in title for k in BULL)
            bear += sum(k in title for k in BEAR)
        return 0.0 if bull + bear == 0 else (bull - bear) / (bull + bear)
    except Exception as ex:
        log.warning("Sentiment loi: %s", ex)
        return 0.0


# ----------------------------- TELEGRAM ---------------------------
def send(text):
    if not TOKEN or not CHAT_ID:
        log.info("[DRY-RUN]\n%s", text)
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                          json={"chat_id": CHAT_ID, "text": text}, timeout=15)
        r.raise_for_status()
    except Exception as ex:
        log.error("Gui Telegram loi: %s", ex)


# ----------------------------- SCAN -------------------------------
def scan():
    now = dt.datetime.now(dt.timezone.utc)
    if now.weekday() >= 5:
        return

    m15 = drop_unclosed(get_df(SYMBOL, "15m", "5d"), 15)
    h1 = drop_unclosed(get_df(SYMBOL, "1h", "60d"), 60)
    h4 = h1.resample("4h").agg({"open": "first", "high": "max",
                                "low": "min", "close": "last"}).dropna()
    t4, t1 = trend(h4), trend(h1)
    rng = h4.tail(60)
    eq = (rng.high.max() + rng.low.min()) / 2

    events = usd_events()
    blocked, why = news_blackout(events, now)
    kz = kill_zone(now)
    sent = None

    for direction in (1, -1):
        if blocked:
            log.info("Chan tin hieu do tin: %s", why)
            break
        last = _last_signal.get(direction)
        if last and now - last < dt.timedelta(hours=COOLDOWN_HOURS):
            continue
        if t4 == -direction:           # khong di nguoc xu huong H4
            continue

        s = setup_long(m15 if direction == 1 else mirror(m15))
        if not s:
            continue
        if direction == -1:            # doi nguoc ve gia that
            s = dict(entry=-s["entry"], sl=-s["sl"], tp1=-s["tp1"], tp2=-s["tp2"],
                     sweep=-s["sweep"], fvg=(-s["fvg"][1], -s["fvg"][0]), risk=s["risk"])

        score, lines = 0.0, []
        # Bias khung lon (25)
        p = (15 if t4 == direction else 0) + (10 if t1 == direction else 0)
        score += p
        lines.append(f"Bias: H4 {'↑' if t4 > 0 else '↓' if t4 < 0 else '→'} | "
                     f"H1 {'↑' if t1 > 0 else '↓' if t1 < 0 else '→'}  (+{p})")
        # Setup cot loi (30)
        score += 30
        lines.append(f"Setup: sweep {s['sweep']:.2f} → MSS → FVG "
                     f"{s['fvg'][0]:.2f}-{s['fvg'][1]:.2f}  (+30)")
        # Premium/Discount (10)
        pd_ok = (s["entry"] < eq) if direction == 1 else (s["entry"] > eq)
        score += 10 if pd_ok else 0
        lines.append(f"{'Discount' if direction == 1 else 'Premium'} H4 "
                     f"(EQ {eq:.2f}): {'✓' if pd_ok else '✗'}  (+{10 if pd_ok else 0})")
        # Kill zone (10)
        score += 10 if kz else 0
        lines.append(f"Kill zone: {kz or 'ngoai gio'}  (+{10 if kz else 0})")
        # Vi mo (15)
        mp, mn = macro_points(direction)
        score += mp
        lines.append("Vi mo: " + ", ".join(mn) + f"  (+{mp:g})")
        # Tam ly (10)
        sv = sentiment() * direction
        sp = 10 if sv >= 0.3 else 5 if sv > 0.1 else 0
        score += sp
        lines.append(f"Tam ly tin: {sv * direction:+.2f}  (+{sp})")

        log.info("%s score=%.1f", "BUY" if direction == 1 else "SELL", score)
        if score < MIN_SCORE:
            continue

        side = "BUY LIMIT 🟢" if direction == 1 else "SELL LIMIT 🔴"
        upcoming = [f"{t.astimezone(LOCAL_TZ):%a %H:%M} {ti}" for t, ti in (events or []) if t > now][:3]
        msg = (
            f"XAUUSD {side} (M15)\n"
            f"Entry: {s['entry']:.2f}\n"
            f"SL: {s['sl']:.2f}  (rui ro {s['risk']:.1f}$)\n"
            f"TP1 (2R): {s['tp1']:.2f}  → chot 50%, doi SL ve hoa von\n"
            f"TP2: {s['tp2']:.2f}\n\n"
            f"Diem confluence: {score:.0f}/100\n" + "\n".join("• " + x for x in lines) + "\n\n"
            + ("Tin USD sap toi (UTC+7):\n" + "\n".join("• " + u for u in upcoming) + "\n\n" if upcoming else "")
            + ("⚠️ Khong lay duoc lich kinh te, tu kiem tra tin truoc khi vao.\n" if events is None else "")
            + "Huy lenh neu nen M15 dong cua vuot SL khi lenh chua khop.\n"
            f"Gia lay tu {SYMBOL}, co the lech spot vai $. Rui ro ≤1% von/lenh. Khong phai loi khuyen dau tu."
        )
        send(msg)
        _last_signal[direction] = now
        sent = direction
    return sent


def main():
    if os.getenv("RUN_ONCE") == "1":       # GitHub Actions: chay 1 luot roi thoat
        load_state()
        if scan() is not None:
            save_state()
        return
    send("✅ XAUUSD SMC bot da khoi dong. Quet M15 moi 15 phut.")
    while True:
        try:
            scan()
        except Exception as ex:
            log.exception("Loi scan: %s", ex)
        time.sleep(900 - (time.time() % 900) + 20)  # cho nen M15 tiep theo dong


if __name__ == "__main__":
    main()
