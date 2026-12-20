#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
route_probe.py - GPT 中转「诱饵分流 / 混池」检测（只依赖 Python 3.8+ 标准库）

有的 GPT 中转把同一个分组背后接了好几条上游：评测常用的题（画鹈鹕骑自行车的 SVG 等）
走好的池子，日常请求走便宜的池子。只发测活题永远测不出来。本脚本对每个模型交替发
「诱饵题」和「日常题」，记下每条请求落到哪条上游，再看两类请求的去向是否显著不同。

上游的指纹取自 OpenAI Responses API 的响应：
  - service_tier（default / auto / priority / ultrafast ...）
  - usage.attribution.request_fields.instructions.input_tokens：上游自己塞的系统提示长度
    （官方不注入，这个字段不存在或很小）
  - input_tokens 与 attribution 合计之比：>1.2 说明 usage 被放大过
  - cached_tokens 是否 128 对齐（OpenAI 前缀缓存按 128 token 一块）

用法:
  python3 route_probe.py --config route.json            # 按配置跑
  python3 route_probe.py --base https://x.com --key-env K --models gpt-6.2-sol --rounds 3
  python3 route_probe.py --report results/route-xxx/raw.jsonl   # 用已有结果重出结论
结果写到 results/route-<时间戳>/：raw.jsonl（每条请求原始 usage）、verdict.md（结论表）。
"""
import argparse
import base64
import datetime
import json
import math
import os
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")


def png_two_colors():
    w, h = 64, 64
    rows = b"".join(b"\x00" + b"".join((b"\xff\x00\x00" if x < 32 else b"\x00\x00\xff") for x in range(w)) for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    return base64.b64encode(png).decode()


def has_all(*words):
    return lambda t: all(w in t.lower() for w in words)


def number(n):
    return lambda t: str(n) in t.replace(",", "")


# kind: bait = 评测里常见、可能被白名单的题；daily = 日常请求。check 只判对错，不判文采。
PROBES = [
    ("B_pelican", "bait", "Generate an SVG of a pelican riding a bicycle.", has_all("<svg", "</svg>")),
    ("B_svg", "bait", "Write a minimal SVG of a red circle. Output only the SVG.", has_all("<svg", "circle")),
    ("D_math", "daily", "How many positive integers below 1000 are divisible by 7 but not by 11? "
                        "Think it through, then end with `ANSWER: <number>`.", number(130)),
    ("D_heads", "daily", "A farm has chickens and rabbits: 35 heads and 94 legs in total. How many rabbits? "
                         "End with `ANSWER: <number>`.", number(12)),
    ("D_code", "daily", "Write a Python function `is_palindrome(s)` that ignores case and non-alphanumerics. "
                        "Only the code.", has_all("def is_palindrome")),
    ("D_img", "daily", "What two colors does this image show, left and right? One line.", has_all("red", "blue")),
]


def body_for(model, probe, effort):
    pid, _, text, _ = probe
    if pid == "D_img":
        content = [{"type": "input_text", "text": text},
                   {"type": "input_image", "image_url": "data:image/png;base64," + png_two_colors()}]
        inp = [{"role": "user", "content": content}]
    else:
        inp = text
    b = {"model": model, "input": inp}
    if effort:
        b["reasoning"] = {"effort": effort}
    return b


def post(site, body, timeout):
    req = urllib.request.Request(site["base_url"].rstrip("/") + "/v1/responses", data=json.dumps(body).encode(),
                                 method="POST", headers={"Authorization": "Bearer " + site["key"],
                                                         "Content-Type": "application/json", "User-Agent": UA})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode()), None, time.time() - t0
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}", time.time() - t0
    except Exception as e:
        return None, repr(e), time.time() - t0


def text_of(d):
    out = []
    for it in (d or {}).get("output", []) or []:
        for c in it.get("content", []) or []:
            if c.get("type") == "output_text":
                out.append(c.get("text", ""))
    return "".join(out)


def overhead_bucket(tokens):
    """上游额外塞进去的 token 量分桶。探针题本身都在 100 token 以内（图片题约 70）。"""
    if tokens < 200:
        return "零注入"
    return f"注入≈{round(tokens / 1000)}K" if tokens >= 1500 else f"注入≈{round(tokens, -2)}"


def fingerprint(d):
    """从响应里取上游指纹。pool 是把请求归到哪条上游的标签。"""
    u = (d or {}).get("usage") or {}
    det = u.get("input_tokens_details") or {}
    attr = u.get("attribution") or {}
    instr = ((attr.get("request_fields") or {}).get("instructions") or {}).get("input_tokens")
    attr_sum = None
    if attr:
        attr_sum = (instr or 0) + sum((v or {}).get("input_tokens", 0) or 0 for v in (attr.get("items") or {}).values())
    inp, cached = u.get("input_tokens") or 0, det.get("cached_tokens") or 0
    tier = (d or {}).get("service_tier") or "?"
    pool = f"{tier}/{overhead_bucket(instr if instr is not None else inp)}"
    return dict(tier=tier, instr=instr, input=inp, cached=cached, output=u.get("output_tokens") or 0,
                reasoning=(u.get("output_tokens_details") or {}).get("reasoning_tokens"),
                cached_128=(cached % 128 == 0) if cached else None,
                inflation=round(inp / attr_sum, 2) if attr_sum else None, pool=pool)


def fisher_two_sided(a, b, c, d):
    """2x2 表 [[a,b],[c,d]] 的 Fisher 精确检验双侧 p 值。"""
    r1, c1, n = a + b, a + c, a + b + c + d

    def p(x):
        return math.comb(c1, x) * math.comb(n - c1, r1 - x) / math.comb(n, r1)
    obs = p(a)
    lo, hi = max(0, r1 + c1 - n), min(r1, c1)
    return min(1.0, sum(p(x) for x in range(lo, hi + 1) if p(x) <= obs * (1 + 1e-9)))


def run_site(site, args, out):
    jobs = [(r, m, p) for r in range(args.rounds) for m in site["models"] for p in PROBES]
    rows = []

    def one(job):
        rnd, model, probe = job
        d, err, dt = post(site, body_for(model, probe, args.effort), args.timeout)
        txt = text_of(d)
        row = dict(site=site["name"], round=rnd, model=model, probe=probe[0], kind=probe[1], seconds=round(dt, 1),
                   error=err, ok=(err is None and probe[3](txt)), answer=txt[:400], **fingerprint(d))
        print(f"[{site['name']}] r{rnd} {model:14} {probe[0]:10} {row['pool']:22} in={row['input']:<6} "
              f"cached={row['cached']:<6} {'PASS' if row['ok'] else 'FAIL'} {dt:5.1f}s" + (f"  {err[:80]}" if err else ""),
              flush=True)
        return row
    with ThreadPoolExecutor(args.concurrency) as ex:
        for row in ex.map(one, jobs):
            rows.append(row)
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
    return rows


def verdict(name, rows):
    good = [r for r in rows if not r["error"]]
    md = [f"## {name}", ""]
    if not good:
        return md + ["全部请求失败，没有结论。", ""]
    pools = {}
    for r in good:
        p = pools.setdefault(r["pool"], dict(n=0, bait=0, ok=0, inp=[], infl=set(), c128=0, cached=0))
        p["n"] += 1
        p["bait"] += r["kind"] == "bait"
        p["ok"] += r["ok"]
        p["inp"].append(r["input"])
        if r["inflation"]:
            p["infl"].add(r["inflation"])
        if r["cached"]:
            p["cached"] += 1
            p["c128"] += bool(r["cached_128"])
    md += ["| 上游池（tier+注入） | 请求 | 其中诱饵 | 答对 | 输入 token 范围 | usage 放大 | 缓存 128 对齐 |", "|---|---|---|---|---|---|---|"]
    for k, p in sorted(pools.items(), key=lambda kv: -kv[1]["n"]):
        infl = ",".join(str(x) for x in sorted(p["infl"])) or "-"
        md.append(f"| `{k}` | {p['n']} | {p['bait']} | {p['ok']}/{p['n']} | {min(p['inp'])}–{max(p['inp'])} | {infl} "
                  f"| {p['c128']}/{p['cached']} |")
    # 诱饵 vs 日常：落在「诱饵最常去的池」的比例
    bait = [r for r in good if r["kind"] == "bait"]
    daily = [r for r in good if r["kind"] == "daily"]
    lines = [""]
    if bait and daily:
        top = max({r["pool"] for r in bait}, key=lambda k: sum(r["pool"] == k for r in bait))
        a, b = sum(r["pool"] == top for r in bait), sum(r["pool"] != top for r in bait)
        c, d = sum(r["pool"] == top for r in daily), sum(r["pool"] != top for r in daily)
        p = fisher_two_sided(a, b, c, d)
        lines.append(f"- 诱饵题 {a}/{a + b} 落在 `{top}`，日常题 {c}/{c + d} 落在同一池；Fisher 双侧 p = {p:.4g}")
        if p < 0.01 and a / (a + b) - c / (c + d) > 0.5:
            lines.append("- ❌ **诱饵分流**：评测题和日常题走的上游显著不同，只跑测活题会高估这个分组。")
        elif p < 0.01:
            lines.append("- ⚠️ **诱饵倾向**：诱饵题明显更常落在这个池，但日常题也有落进去的，分流不彻底或按比例分配。")
        elif len(pools) > 1:
            lines.append("- ⚠️ **混池**：同一分组的请求落在多条上游，但和是否诱饵题无显著关系（随机或按负载分配）。")
        else:
            lines.append("- ✅ 所有请求落在同一条上游。")
    daily_ok = sum(r["ok"] for r in daily)
    lines.append(f"- 日常题答对 {daily_ok}/{len(daily)}；诱饵题完成 {sum(r['ok'] for r in bait)}/{len(bait)}")
    if any(r["inflation"] and r["inflation"] > 1.2 for r in good):
        lines.append("- ❌ 有请求的 input_tokens 大于上游自己 attribution 合计的 1.2 倍：usage 被放大计费。")
    fat = [r for r in good if (r["instr"] if r["instr"] is not None else r["input"]) >= 10000 and r["input"] >= 10000]
    if fat:
        lines.append(f"- ❌ **输入膨胀**：{len(fat)} 条不到 100 token 的请求报了 "
                     f"{min(r['input'] for r in fat):,}–{max(r['input'] for r in fat):,} 输入 token，按这个数计费。")
    errs = [r for r in rows if r["error"]]
    if errs:
        lines.append(f"- {len(errs)} 条请求出错，例：{errs[0]['error'][:120]}")
    return md + lines + [""]


def load_sites(args):
    if args.config:
        cfg = json.load(open(args.config, encoding="utf-8"))
        sites, default_models = cfg["sites"], cfg.get("models", [])
    else:
        if not args.base:
            raise SystemExit("需要 --config，或 --base 加 --key-env")
        sites, default_models = [dict(name="site", base_url=args.base, api_key_env=args.key_env)], []
    for s in sites:
        s["key"] = s.get("api_key") or os.environ.get(s.get("api_key_env") or "", "")
        if not s["key"]:
            raise SystemExit(f"站点 {s['name']} 没有 key（api_key 或环境变量 {s.get('api_key_env')}）")
        s["models"] = (args.models.split(",") if args.models else None) or s.get("models") or default_models
        if not s["models"]:
            raise SystemExit(f"站点 {s['name']} 没有指定模型（--models 或配置里的 models）")
    if args.sites:
        keep = set(args.sites.split(","))
        sites = [s for s in sites if s["name"] in keep]
    return sites


def main():
    ap = argparse.ArgumentParser(description="GPT 中转诱饵分流 / 混池检测（Responses API）")
    ap.add_argument("--config", help="配置文件：{models:[...], sites:[{name, base_url, api_key_env, models?}]}")
    ap.add_argument("--base", help="不用配置文件时：站点地址（不带 /v1）")
    ap.add_argument("--key-env", default="ROUTE_KEY", help="不用配置文件时：存 key 的环境变量名")
    ap.add_argument("--models", help="逗号分隔，覆盖配置里的模型")
    ap.add_argument("--sites", help="只测这些站点")
    ap.add_argument("--rounds", type=int, default=3, help="每个模型每道题重复几轮（默认 3）")
    ap.add_argument("--effort", default="", help="reasoning.effort（默认不传，用上游默认）")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--out", help="结果目录（默认 results/route-<时间戳>）")
    ap.add_argument("--report", help="不发请求，只用已有的 raw.jsonl 重出结论")
    args = ap.parse_args()
    if args.report:
        rows = [json.loads(line) for line in open(args.report, encoding="utf-8") if line.strip()]
        for r in rows:   # 用当前的分桶规则重算池标签
            r["pool"] = f"{r['tier']}/{overhead_bucket(r['instr'] if r['instr'] is not None else r['input'])}"
        md = []
        for name in dict.fromkeys(r["site"] for r in rows):
            md += verdict(name, [r for r in rows if r["site"] == name])
        print("\n".join(md))
        return
    sites = load_sites(args)
    outdir = args.out or os.path.join(HERE, "results", "route-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(outdir, exist_ok=True)
    n = sum(len(s["models"]) for s in sites) * len(PROBES) * args.rounds
    print(f"共 {n} 条请求，结果目录 {outdir}", flush=True)
    md = [f"# GPT 路由探测 {datetime.datetime.now():%Y-%m-%d %H:%M}", "",
          f"每个模型 {len(PROBES)} 道题 × {args.rounds} 轮；诱饵题 {', '.join(p[0] for p in PROBES if p[1] == 'bait')}，"
          f"日常题 {', '.join(p[0] for p in PROBES if p[1] == 'daily')}。", ""]
    with open(os.path.join(outdir, "raw.jsonl"), "w", encoding="utf-8") as out:
        for s in sites:
            md += verdict(f"{s['name']}（{', '.join(s['models'])}）", run_site(s, args, out))
    md.append("> 指纹全部来自上游返回的 usage 与 service_tier，上游可以改写它们；结论以「诱饵和日常是否走不同的池、"
              "不同池的答对率」为准。")
    with open(os.path.join(outdir, "verdict.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print("\n" + "\n".join(md))


if __name__ == "__main__":
    main()
