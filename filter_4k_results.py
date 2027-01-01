#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
生成后清理：把「探测失败但同源已被证实为 4K」的接口从结果文件里剔除。

背景
----
iptv-api 3.1.0 的 channel_quality.channel_result_rejection：
    if filter_resolution and resolution:          # ← 分辨率字段为空就整段跳过
        if resolution_value > max_resolution: return "filtered_resolution"
而 utils/speed.py 的 get_speed 中，HTTP 下载测速与 ffprobe 探测共用同一个
asyncio.timeout(speed_test_timeout) 预算，ffprobe 常因剩余时间不足返回 None。
于是同一条组播流在 A 入口探出 3840x2160（被过滤），在 B/C 入口探不出，
反而以「有效」进入播放列表 —— 这正是电视解码 4K 卡死的来源。

做法
----
1. 从本轮 speed_test.log 里取出所有「分辨率: 3840x2160」的记录；
2. 把每条 URL 归一化成指纹：
     - 含 /rtp/ 的取组播地址（如 239.77.0.58:5146）→ 覆盖所有转发入口
     - 其余取整条 URL
3. 在所有结果文件里删除 URL 含任一指纹的条目（m3u 成对删 #EXTINF + URL）。

指纹每轮自动从日志重新提取，源站换组播地址也能跟上；不新增任何网络请求，
不改 iptv-api 源码，不受 import-upstream 的 rm -rf iptv-api 影响。

用法（generate.yml 的 Generate playlist 之后、Collect results 之前）：
    - name: Drop 4K leakage
      run: python3 filter_4k_results.py --root iptv-api/output
"""
import argparse
import os
import re
import sys

RTP_RE = re.compile(r"/rtp/([^/:]+:\d+)")
RES_RE = re.compile(r"分辨率:\s*(\d+x\d+)")
URL_RE = re.compile(r"接口:\s*([^,]+),")

TXT_FILES = ("result.txt", "ipv4/result.txt", "ipv6/result.txt")
M3U_FILES = ("result.m3u", "ipv4/result.m3u", "ipv6/result.m3u")

# 保守的静态特征：只覆盖「URL 里明写 4K」且完全没进测速池的条目
# （例如 IPv6 产物里的 channel4k2160p.m3u8）。刻意不用宽泛的 "4k"，
# 以免误伤 http://r.jdshipin.com/ZQ4kN 这种随机短链。
STATIC_HINTS = ("4k2160p", "2160p.m3u8", "4k.php")


def collect_fingerprints(speed_log, max_resolution=(1920, 1080)):
    """返回 (指纹集合, 4K 记录数, 4K 原始 URL 列表)"""
    limit = max_resolution[0] * max_resolution[1]
    fps, records = set(), []
    if not os.path.exists(speed_log):
        return fps, 0, records
    for line in open(speed_log, encoding="utf-8", errors="replace"):
        m = RES_RE.search(line)
        if not m:
            continue
        try:
            w, h = (int(x) for x in m.group(1).split("x"))
        except ValueError:
            continue
        if w * h <= limit:
            continue
        u = URL_RE.search(line)
        if not u:
            continue
        url = u.group(1).strip()
        records.append(url)
        gm = RTP_RE.search(url)
        fps.add(gm.group(1) if gm else url)
    return fps, len(records), records


def hit(url, fps):
    if any(h in url.lower() for h in STATIC_HINTS):
        return True
    gm = RTP_RE.search(url)
    if gm and gm.group(1) in fps:
        return True
    return url in fps or any(f in url for f in fps if not f[0].isdigit())


def clean_txt(path, fps):
    if not os.path.exists(path):
        return 0
    lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    kept, removed = [], 0
    for line in lines:
        if "," in line and not line.startswith("#"):
            url = line.split(",", 1)[1].strip()
            if url.startswith(("http://", "https://")) and hit(url, fps):
                removed += 1
                continue
        kept.append(line)
    if removed:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + "\n")
    return removed


def clean_m3u(path, fps):
    if not os.path.exists(path):
        return 0
    lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    out, removed, pending_extinf = [], 0, None
    for line in lines:
        if line.startswith("#EXTINF"):
            pending_extinf = line
            continue
        if pending_extinf is not None:
            if line.strip().startswith(("http://", "https://")) and hit(line.strip(), fps):
                removed += 1
                pending_extinf = None
                continue
            out.append(pending_extinf)
            pending_extinf = None
        out.append(line)
    if pending_extinf is not None:
        out.append(pending_extinf)
    if removed:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
    return removed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="iptv-api/output", help="iptv-api 产物目录")
    ap.add_argument("--max-resolution", default="1920x1080")
    a = ap.parse_args()
    try:
        w, h = (int(x) for x in a.max_resolution.lower().split("x"))
    except ValueError:
        print("[!] --max-resolution 格式应为 1920x1080")
        return 1
    root = a.root
    fps, n4k, urls = collect_fingerprints(os.path.join(root, "log", "speed_test.log"), (w, h))
    print(f"===== 4K 泄漏清理（上限 {a.max_resolution}）=====")
    print(f"  本轮 speed_test.log 中 4K 记录 {n4k} 条 → 归纳指纹 {len(fps)} 个")
    for f in sorted(fps):
        print(f"    {f}")
    if not fps:
        print("  无 4K 指纹，跳过清理")
        return 0
    total = 0
    for rel in TXT_FILES + M3U_FILES:
        p = os.path.join(root, rel)
        fn = clean_txt if rel in TXT_FILES else clean_m3u
        c = fn(p, fps)
        total += c
        if c:
            print(f"  {rel}: 删除 {c} 条")
    print(f"  合计删除 {total} 条（各文件格式独立计数）")
    print("===== 清理结束 =====")
    return 0


if __name__ == "__main__":
    sys.exit(main())
