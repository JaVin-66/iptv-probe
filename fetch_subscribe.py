#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
daily-subscribe: 从 IPTV神器Pro 收集「新上线/存活」IP 的直出订阅链接，
# 【本版】在上一版（仅修 Deprecated）基础上新增「节目数量」提示：
#   直出自检时本来就会 GET 完整 txt/m3u，顺手读头部 #节目数量：N 写进注释行。
#   零额外请求、零额外耗时；所有采集参数保持原值，广东覆盖不变。
生成 iptv-api 可直接读取的 config/subscribe.txt。

本版在 fetch_subscribe_gd.py 基础上改动：
  1. 新增「广东地区专页」：t=<type>&province=gd&limit=20&page=N
     （与官网地区下拉框一致的参数），不再靠全量翻页碰运气。
  2. 广东专页的行优先纳入 picked，再由地区保底稳定排序推到队首。
  3. 广东行被筛时打印原始 status 全文，便于判断"存活两三天"为什么没收。
  4. 页失败单独重试 1 次（429 退避耗尽时救回该页）。
  其余（签名、直出自检、MAX_PER_TYPE=20、地区保底、年龄上限、汇总格式）全部不变。
"""
import os
import re
import time
import hmac
import hashlib
import random
import string
import requests
from html import unescape
from urllib.parse import urlencode
from datetime import datetime, timedelta, timezone

KEY = "tdSQ4QZEaQPPff7e4wMReKjhnwXecJUxJTdAVDGIql9xR3fIAf"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
BASE = "https://iptv.cqshushu.com/index.php"

TYPES = ["multicast", "hotel", "migu", "other"]
MAX_PAGES = 6          # 全量列表每类最多翻几页
MAX_PER_TYPE = 20      # 每类最多保留几条直出链接（下游测速容量，不变）
MAX_PICK = 60          # 每类内部候选上限，仅用于筛选，不等于请求数
PRIORITY_KEYWORDS = ("广东", "汕头", "潮州", "揭阳", "汕尾")
MAX_AGE_HOURS = 96        # 其他地区：只保留最近 N 小时更新过的
PRIORITY_AGE_HOURS = 168  # 广东/潮汕类型单独放宽到 7 天
GD_PROVINCE = "gd"        # 官网下拉框里「广东」的 code
GD_PAGES = 3              # 广东专页最多翻几页（每页 1 个签名请求，很轻）
GD_QUOTA = 10             # 广东最多占该类的前 N 条，避免整类只剩广东
PAGE_FAIL_RETRY = 1       # 页失败额外重试次数
DELAY = 0.8            # 请求间隔，防 429
RETRIES = 5
OUT_FILE = "config/subscribe.txt"

CN_TZ = timezone(timedelta(hours=8))  # 站点时间按北京时间理解


def token():
    ts = str(int(time.time()))
    r = "".join(random.choices(string.ascii_lowercase + string.digits, k=20))
    sig = hmac.new(KEY.encode(), f"{ts}|{r}".encode(), hashlib.sha256).hexdigest()
    return f"{ts}|{r}|{sig}"


def signed_get(query, sess):
    """带签名的 GET，返回 JSON（含 html 字段）。内含 429/503 指数退避。"""
    headers = {"User-Agent": UA, "X-Requested-With": "XMLHttpRequest", "X-CSRF-TOKEN": token()}
    for attempt in range(RETRIES):
        try:
            r = sess.get(BASE + "?" + query, headers=headers, timeout=30)
            if r.status_code in (429, 503):
                wait = min(30, DELAY * (2 ** attempt) * 3)
                print(f"    [!] {r.status_code} 限流，{wait:.1f}s 后重试")
                time.sleep(wait)
                continue
            r.raise_for_status()
            time.sleep(DELAY)
            return r
        except requests.RequestException as e:
            if attempt + 1 >= RETRIES:
                raise
            wait = DELAY * (2 ** attempt)
            print(f"    [!] 网络异常 {type(e).__name__}，{wait:.1f}s 后重试")
            time.sleep(wait)
    raise RuntimeError("请求失败: " + query)


def plain_get(url, sess):
    """模拟 iptv-api 的普通 GET：不带任何签名头。"""
    return sess.get(url, headers={"User-Agent": UA}, timeout=25)


def strip(s):
    txt = unescape(re.sub(r"<[^>]+>", "", s)).replace("\xa0", " ")
    # 源站偶尔把 PHP Deprecated 警告混进单元格，只保留最后一行有效文本
    lines = [l.strip() for l in txt.splitlines()
             if l.strip() and not l.strip().startswith("Deprecated:")]
    return lines[-1] if lines else ""


def parse_dt(s):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime((s or "").strip(), fmt).replace(tzinfo=CN_TZ)
        except ValueError:
            pass
    return None


def parse_rows(html):
    """解析 IP 列表 HTML 片段。"""
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.I | re.S):
        m = re.search(r"gotoIP\('([^']+)'", tr)
        if not m:
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.I | re.S)
        if len(tds) < 6:
            continue
        rows.append({
            "p": m.group(1).strip(),
            "host": strip(tds[0]),
            "type": strip(tds[2]),
            "online": strip(tds[3]),
            "update": strip(tds[4]),
            "status": strip(tds[5]),
        })
    return rows


def usable(row, now):
    st = row["status"]
    if not ("新上线" in st or "存活" in st):
        return False
    dt = parse_dt(row["update"]) or parse_dt(row["online"])
    if dt is None:
        return False
    age_limit = (PRIORITY_AGE_HOURS
                 if any(k in row["type"] for k in PRIORITY_KEYWORDS)
                 else MAX_AGE_HOURS)
    return (now - dt).total_seconds() / 3600 <= age_limit


def find_s_token(detail_text):
    """从详情页返回内容（JSON 字符串）中提取频道列表 s_token。"""
    for pat in (r"[?&]s=([^&'\"\\]+)", r"data-s=[\"']([^\"']+)[\"']"):
        m = re.search(pat, detail_text)
        if m:
            return m.group(1).strip()
    return ""


def looks_like_playlist(text):
    head = text[:4000]
    return ("#EXTM3U" in text[:300]) or bool(re.search(r"^[^#\s][^,]*,\s*https?://", head, re.M))


def program_count(text):
    """取节目数量：优先源站头部 #节目数量：N，兜底数频道行 / #EXTINF。
    注意：直出自检本来就要 GET 这份内容，这里只是复用，不新增任何请求。
    """
    m = re.search(r"节目数量[:：]\s*(\d+)", text[:1000])
    if m:
        return int(m.group(1))
    n = sum(1 for l in text.splitlines()
            if re.match(r"^[^#\s][^,]*,\s*https?://", l.strip()))
    if n:
        return n
    return text.count("#EXTINF")


def build_direct_url(s, t, fmt):
    return BASE + "?" + urlencode({"s": s, "t": t, "channels": 1, "format": fmt})


def fetch_page(q, sess, t, page, tag):
    """取一页并解析；页失败额外重试 PAGE_FAIL_RETRY 次。返回 rows 或 None。"""
    for extra in range(PAGE_FAIL_RETRY + 1):
        try:
            data = signed_get(q, sess).json()
            if data.get("status") != "success":
                print(f"  [{t}] {tag}第{page}页返回 {data.get('status')}")
                return None
            return parse_rows(data.get("html", ""))
        except Exception as e:
            if extra >= PAGE_FAIL_RETRY:
                print(f"  [{t}] {tag}第{page}页失败: {type(e).__name__} {e}")
                return None
            print(f"  [{t}] {tag}第{page}页失败，{30}s 后重试一次: {type(e).__name__}")
            time.sleep(30)
    return None


def main():
    now = datetime.now(CN_TZ)
    sess = requests.Session()
    results = []          # (类型, 地区描述, 直出URL, IP, 状态, 更新时间)
    seen_p = set()

    print("===== daily-subscribe 开始 =====")
    print(f"北京时间: {now:%Y-%m-%d %H:%M:%S} | 新鲜度上限: {MAX_AGE_HOURS}h（广东 {PRIORITY_AGE_HOURS}h）")

    for t in TYPES:
        picked = []

        def collect(rows, tag):
            """把一批行按 usable 纳入 picked，广东行被筛时打印诊断。"""
            added = 0
            for row in rows:
                is_gd = any(k in row["type"] for k in PRIORITY_KEYWORDS)
                if row["p"] in seen_p:
                    continue
                if not usable(row, now):
                    if is_gd:
                        dt = parse_dt(row["update"]) or parse_dt(row["online"])
                        if not ("新上线" in row["status"] or "存活" in row["status"]):
                            why = f"状态不符（原始状态='{row['status']}'）"
                        else:
                            why = (f"超龄 {(now - dt).total_seconds() / 3600:.1f}h" if dt
                                   else "时间不可解析")
                        print(f"    [诊断] 广东行被筛: {row['host']} | {row['type']} | {why}")
                    continue
                seen_p.add(row["p"])
                picked.append(row)
                added += 1
            return added

        # ---- ① 广东地区专页：与官网下拉框一致，直接拿广东的列表 ----
        gd_pages_ok = 0
        if t in ("multicast", "hotel", "migu"):
            for gp in range(1, GD_PAGES + 1):
                q = urlencode({"t": t, "province": GD_PROVINCE, "limit": 20, "page": gp})
                rows = fetch_page(q, sess, t, gp, "广东专页")
                if rows is None:
                    break
                gd_rows = [r for r in rows if any(k in r["type"] for k in PRIORITY_KEYWORDS)]
                print(f"  [{t}] 广东专页第{gp}页 {len(rows)} 行（其中广东类型 {len(gd_rows)} 行）")
                if not rows:
                    break
                collect(rows, "广东专页")
                gd_pages_ok += 1
                if len(picked) >= MAX_PICK:
                    break
            print(f"  [{t}] 广东专页成功 {gd_pages_ok} 页，当前候选 {len(picked)} 个")

        # ---- ② 全量列表翻页（保持原有逻辑，补其他地区）----
        for page in range(1, MAX_PAGES + 1):
            q = urlencode({"t": t, "limit": 20, "page": page})
            rows = fetch_page(q, sess, t, page, "")
            if rows is None:
                break
            gd_rows = [r for r in rows if any(k in r["type"] for k in PRIORITY_KEYWORDS)]
            print(f"  [{t}] 第{page}页 {len(rows)} 行（其中广东类型 {len(gd_rows)} 行）")
            if not rows:
                break
            collect(rows, "")
            if len(picked) >= MAX_PICK:
                break

        # 稳定排序：优先地区在前，同组内保持网站原始顺序
        picked.sort(key=lambda r: 0 if any(k in r["type"] for k in PRIORITY_KEYWORDS) else 1)
        gd_picked = [r for r in picked if any(k in r["type"] for k in PRIORITY_KEYWORDS)]
        print(f"  [{t}] 入选 {len(picked)} 个 IP（地区保底已启用；其中广东类型 {len(gd_picked)} 个）")

        got = 0
        gd_got = 0
        for row in picked:
            if got >= MAX_PER_TYPE:
                break
            is_gd = any(k in row["type"] for k in PRIORITY_KEYWORDS)
            if is_gd and gd_got >= GD_QUOTA:
                continue
            try:
                d = signed_get(urlencode({"p": row["p"], "t": t}), sess)
                s = find_s_token(d.text)
                if not s:
                    print(f"    [-] {row['host']} 未找到 s_token，跳过")
                    continue
                url = ""
                count = 0
                for fmt in ("txt", "m3u"):
                    u = build_direct_url(s, t, fmt)
                    try:
                        rr = plain_get(u, sess)
                        if rr.status_code == 200 and looks_like_playlist(rr.text):
                            url = u
                            count = program_count(rr.text)
                            break
                    except requests.RequestException:
                        pass
                    time.sleep(DELAY)
                if not url:
                    print(f"    [-] {row['host']} 直出接口不可用，跳过")
                    continue
                results.append((t, row["type"], url, row["host"], row["status"], row["update"], count))
                got += 1
                if is_gd:
                    gd_got += 1
                print(f"    [+] {row['host']} | {row['type']} | 节目数量：{count} | {row['status']}")
            except Exception as e:
                print(f"    [-] {row['host']} 异常 {type(e).__name__}: {e}")
        time.sleep(DELAY)

    print(f"\n===== 汇总：{len(results)} 条直出链接 =====")
    for t, label, u, host, st, upd, cnt in results:
        print(f"  {t:10s} {label[:28]:28s} {host:16s} 节目数量：{cnt:<4d} {st:8s} {u}")

    if not results:
        print("[!] 本轮无有效结果，保留上一版 config/subscribe.txt（请留意是否连续多天出现）")
        return 0

    lines = [
        "# 由 daily-subscribe 自动生成，请勿手动编辑",
        "# 来源：IPTV神器Pro 直出接口（频道名,播放地址）",
        f"# 更新时间：{now:%Y-%m-%d %H:%M:%S}（北京时间）",
        f"# 本轮收录：{len(results)} 条",
        "# 说明：# 开头的注释行会被 iptv-api 忽略，仅用于人工阅读；紧随其后的一行才是订阅地址",
        "",
    ]
    type_cn = {"multicast": "组播", "hotel": "酒店", "migu": "咪咕", "other": "其他"}
    for t, label, u, host, st, upd, cnt in results:
        lines.append(f"# [{type_cn.get(t, t)}] {label} | {host} | 节目数量：{cnt} | {st} | 更新 {upd}")
        lines.append(u)
    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"[+] 已写入 {OUT_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
