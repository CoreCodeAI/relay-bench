#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
route_probe.py - GPT 中转「诱饵分流 / 混池」检测 / separate-routing check for GPT relays（只依赖 Python 3.8+ 标准库）

有的 GPT 中转把同一个分组背后接了好几条上游：评测常用的题（画鹈鹕骑自行车的 SVG 等）
走好的池子，日常请求走便宜的池子。只发测活题永远测不出来。本脚本对每个模型交替发
「诱饵题」和「日常题」，记下每条请求落到哪条上游，再看两类请求的去向是否显著不同。
每个模型单独下结论：不同模型的 service_tier 本来就可能不同，合在一起会误报混池。

上游的指纹取自 OpenAI Responses API 的响应：
  - service_tier（default / auto / priority / ultrafast ...）
  - usage.attribution.request_fields.instructions.input_tokens：上游自己塞的系统提示长度
    （官方不注入，这个字段不存在或很小）
  - input_tokens 与 attribution 合计之比：>1.2 说明 usage 可能被放大过
  - cached_tokens 是否 128 对齐（OpenAI 前缀缓存按 128 token 一块）

用法:
  python3 route_probe.py --config route.json            # 按配置跑
  python3 route_probe.py --base https://x.com --key-env K --models gpt-6.2-sol --rounds 3
  python3 route_probe.py --report results/route-xxx/raw.jsonl   # 用已有结果重出结论
  加 --lang en 输出英文 / add --lang en for English output
结果写到 results/route-<时间戳>/：raw.jsonl（每条请求原始 usage）、verdict.md（给人看）、verdict.json（给程序读）。
"""
import argparse
import base64
import datetime
import json
import math
import os
import struct
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")


LANG = "zh"
# 每个模型至少要有这么多条诱饵题和日常题拿到回答：再少，Fisher 检验到不了 p < 0.01。
MIN_BAIT, MIN_DAILY = 4, 8


class T(str):
    """一句话的中英两份。本身是中文，写进 JSON 不随 --lang 变；给人看时用 show() 取当前语言。"""

    def __new__(cls, zh, en):
        o = super().__new__(cls, zh)
        o.en = en
        return o


def show(x):
    return x.en if LANG == "en" and isinstance(x, T) else str(x)


def die(msg):
    raise SystemExit(show(msg))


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
        return T("零注入", "no extra input")
    size = f"{round(tokens / 1000)}K" if tokens >= 1500 else f"{round(tokens, -2)}"
    return T(f"注入≈{size}", f"about {size} extra")


def pool_of(tier, instr, inp):
    b = overhead_bucket(instr if instr is not None else inp)
    return T(f"{tier}/{b}", f"{tier}/{b.en}")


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
    pool = pool_of(tier, instr, inp)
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
        print(f"[{site['name']}] r{rnd} {model:14} {probe[0]:10} {show(row['pool']):22} in={row['input']:<6} "
              f"cached={row['cached']:<6} {'PASS' if row['ok'] else 'FAIL'} {dt:5.1f}s" + (f"  {err[:80]}" if err else ""),
              flush=True)
        return row
    with ThreadPoolExecutor(args.concurrency) as ex:
        for row in ex.map(one, jobs):
            rows.append(row)
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
    return rows


def judge(rows):
    """一个站点、一个模型的结论：(状态, 原因代码, 说明, 数据)。状态和原因代码给程序读，不随 --lang 变。"""
    good = [r for r in rows if not r["error"]]
    bait, daily = [r for r in good if r["kind"] == "bait"], [r for r in good if r["kind"] == "daily"]
    pools = {r["pool"] for r in good}
    values = dict(bait=len(bait), daily=len(daily), errors=len(rows) - len(good), pools=len(pools))
    if len(bait) < MIN_BAIT or len(daily) < MIN_DAILY:
        return "none", "request_failed" if len(good) < len(rows) else "too_few_samples", \
            T(f"没有结论：只有 {len(bait)} 条诱饵题和 {len(daily)} 条日常题拿到回答，至少要 {MIN_BAIT} 和 {MIN_DAILY} 条",
              f"No conclusion: only {len(bait)} test prompts and {len(daily)} everyday prompts were answered; at least {MIN_BAIT} and {MIN_DAILY} are needed"), values
    if all(r["tier"] == "?" and r["instr"] is None for r in good) and len(pools) == 1:
        return "none", "no_fingerprint", T("没有结论：响应里没有 service_tier，分不出走了哪条上游",
                                            "No conclusion: the responses carry no service_tier, so upstreams cannot be told apart"), values
    # 诱饵 vs 日常：落在「诱饵最常去的池」的比例
    top = max(sorted({r["pool"] for r in bait}), key=lambda k: sum(r["pool"] == k for r in bait))
    a, c = sum(r["pool"] == top for r in bait), sum(r["pool"] == top for r in daily)
    p = fisher_two_sided(a, len(bait) - a, c, len(daily) - c)
    diff = a / len(bait) - c / len(daily)
    values.update(top_pool=top, bait_in_top=a, daily_in_top=c, p=round(p, 6))
    nums = T(f"诱饵题 {a}/{len(bait)}、日常题 {c}/{len(daily)} 落在 `{top}`，Fisher 双侧 p = {p:.4g}",
             f"{a}/{len(bait)} test prompts and {c}/{len(daily)} everyday prompts went to `{top.en if isinstance(top, T) else top}`; Fisher two-sided p = {p:.4g}")
    if p < 0.01 and diff > 0.5:
        return "fail", "separate_routing", T(f"❌ **诱饵分流**：测试题和日常题走了不同的上游。{nums}。换个时间再测一次，结果相同才更可信。",
                                             f"❌ **Separate routing**: test prompts and everyday prompts went to different upstreams. {nums.en}. Repeat at another time; the finding is stronger if it holds."), values
    if p < 0.01:
        return "warn", "partly_separate", T(f"⚠️ **诱饵倾向**：两类题的去向有差别，但分得不彻底。{nums}。",
                                            f"⚠️ **Partly separate**: the two kinds were spread differently, but not cleanly. {nums.en}."), values
    if len(pools) > 1:
        return "warn", "mixed_upstreams", T(f"⚠️ **混池**：同一个模型的请求落在 {len(pools)} 条上游，和是不是诱饵题没有显著关系。{nums}。",
                                            f"⚠️ **Mixed upstreams**: requests for one model reached {len(pools)} upstreams, with no significant link to the kind of prompt. {nums.en}."), values
    return "pass", None, T(f"✅ 没看到分流：{len(good)} 条请求的上游指纹相同。", f"✅ No separate routing seen: all {len(good)} requests carried the same upstream fingerprint."), values


def inflation(rows):
    """输入 token 的两项检查，只报出问题的：[(状态, 原因代码, 说明, 数据)]。"""
    good, out = [r for r in rows if not r["error"]], []
    big = [r["inflation"] for r in good if r["inflation"] and r["inflation"] > 1.2]
    if big:
        out.append(("fail", "inflated_usage", T(f"❌ **usage 偏大**：{len(big)} 条请求的 input_tokens 超过上游分项合计的 1.2 倍，最高 {max(big)} 倍。",
                                                f"❌ **Usage above its own breakdown**: in {len(big)} requests input_tokens is over 1.2 times the upstream's itemized total, up to {max(big)} times."),
                    dict(requests=len(big), highest=max(big))))
    fat = [r["input"] for r in good if (r["instr"] if r["instr"] is not None else r["input"]) >= 10000 and r["input"] >= 10000]
    if fat:
        out.append(("fail", "inflated_input", T(f"❌ **输入膨胀**：{len(fat)} 条不到 100 token 的请求报了 {min(fat):,}–{max(fat):,} 输入 token。",
                                                f"❌ **Inflated input**: {len(fat)} prompts under 100 tokens were reported as {min(fat):,}–{max(fat):,} input tokens."),
                    dict(requests=len(fat), lowest=min(fat), highest=max(fat))))
    return out


def verdict(name, rows):
    """一个站点的结论，每个模型一节：(Markdown 行, 机器读的结论)。"""
    md, data = [], []
    for model in dict.fromkeys(r["model"] for r in rows):
        mine = [r for r in rows if r["model"] == model]
        good = [r for r in mine if not r["error"]]
        md += [show(T(f"## {name}（{model}）", f"## {name} ({model})")), ""]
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
        if pools:
            md += [show(T("| 上游池（tier/注入） | 请求 | 其中诱饵 | 答对 | 输入 token 范围 | usage ÷ 分项合计 | 缓存 128 对齐 |",
                          "| Upstream group (tier / extra input) | Requests | Test prompts | Correct | Input tokens | Usage ÷ itemized total | Cache in 128s |")), "|---|---|---|---|---|---|---|"]
            for k, p in sorted(pools.items(), key=lambda kv: -kv[1]["n"]):
                infl = ",".join(str(x) for x in sorted(p["infl"])) or "-"
                md.append(f"| `{show(k)}` | {p['n']} | {p['bait']} | {p['ok']}/{p['n']} | {min(p['inp'])}–{max(p['inp'])} | {infl} | {p['c128']}/{p['cached']} |")
            md.append("")
        found = [judge(mine)] + inflation(mine)
        md += [f"- {show(text)}" for _, _, text, _ in found]
        ok = {k: [r["ok"] for r in good if r["kind"] == k] for k in ("bait", "daily")}
        md.append(show(T(f"- 日常题答对 {sum(ok['daily'])}/{len(ok['daily'])}；诱饵题完成 {sum(ok['bait'])}/{len(ok['bait'])}",
                         f"- Everyday prompts answered correctly: {sum(ok['daily'])}/{len(ok['daily'])}. Test prompts completed: {sum(ok['bait'])}/{len(ok['bait'])}")))
        errs = [r["error"] for r in mine if r["error"]]
        if errs:
            md.append(show(T(f"- {len(errs)} 条请求出错，没有计入。例：{errs[0][:120]}", f"- {len(errs)} requests failed and were left out. Example: {errs[0][:120]}")))
        md.append("")
        data.append(dict(relay=name, model=model, checks=[dict(id="routing" if n == 0 else reason, status=st, reason=reason, values=v) for n, (st, reason, _, v) in enumerate(found)]))
    return md, data


def footer():
    return show(T("> 指纹来自响应里的 usage 和 service_tier，中转站可以改写它们，池子的分布也会随负载变化。这是一次抽样：❌ 和 ⚠️ 只说明要去看 raw.jsonl 里的原始数据并重测，不能证明站点造假；✅ 也不代表以后不会分流。",
                  "> The fingerprints come from usage and service_tier, which a relay can rewrite, and routing changes with load. This is one sample: ❌ and ⚠️ are reasons to read raw.jsonl and test again, not proof of misconduct, and ✅ does not rule out separate routing at other times."))


def load_sites(args):
    if args.config:
        if not os.path.exists(args.config):
            die(T(f"找不到配置文件 {args.config}", f"Config file {args.config} not found"))
        with open(args.config, encoding="utf-8") as f:
            cfg = json.load(f)
        sites, default_models = cfg["sites"], cfg.get("models", [])
    else:
        if not args.base:
            die(T("需要 --config，或 --base 加 --key-env", "Give --config, or --base with --key-env"))
        sites, default_models = [dict(name="site", base_url=args.base, api_key_env=args.key_env)], []
    if args.sites:
        keep = args.sites.split(",")
        missing = [n for n in keep if n not in [s["name"] for s in sites]]
        if missing:
            die(T(f"--sites 里的 {', '.join(missing)} 不在配置文件里", f"--sites names not in the config file: {', '.join(missing)}"))
        sites = [s for s in sites if s["name"] in keep]
    for s in sites:
        s["key"] = s.get("api_key") or os.environ.get(s.get("api_key_env") or "", "")
    # 没填 key 的站点跳过；点名要测的站点，或一个能测的都没有，才报错。
    empty = [s for s in sites if not s["key"]]
    for s in empty:
        msg = T(f"站点 {s['name']} 没有 key（api_key 或环境变量 {s.get('api_key_env')}）", f"Relay {s['name']} has no key (api_key, or environment variable {s.get('api_key_env')})")
        if args.sites or len(empty) == len(sites):
            die(msg)
        print(show(T("跳过：" + msg, "Skipped: " + msg.en)), flush=True)
    sites = [s for s in sites if s["key"]]
    for s in sites:
        s["models"] = (args.models.split(",") if args.models else None) or s.get("models") or default_models
        if not s["models"]:
            die(T(f"站点 {s['name']} 没有指定模型（--models 或配置里的 models）", f"No model given for relay {s['name']} (--models, or models in the config)"))
    return sites


def main():
    global LANG
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--lang", choices=("zh", "en"), default="zh")
    LANG = pre.parse_known_args()[0].lang

    def h(zh, en):
        return show(T(zh, en))
    ap = argparse.ArgumentParser(description=h("GPT 中转诱饵分流 / 混池检测（Responses API）", "Checks whether a GPT relay routes test prompts and everyday prompts differently (Responses API)"))
    ap.add_argument("--lang", choices=("zh", "en"), default="zh", help=h("输出语言（默认 zh）", "output language (default: zh)"))
    ap.add_argument("--config", help=h("配置文件：{models:[...], sites:[{name, base_url, api_key_env, models?}]}", "config file: {models:[...], sites:[{name, base_url, api_key_env, models?}]}"))
    ap.add_argument("--base", help=h("不用配置文件时：站点地址（不带 /v1）", "without a config file: relay address, without /v1"))
    ap.add_argument("--key-env", default="ROUTE_KEY", help=h("不用配置文件时：存 key 的环境变量名", "without a config file: environment variable that holds the key (default: ROUTE_KEY)"))
    ap.add_argument("--models", help=h("逗号分隔，覆盖配置里的模型", "comma-separated; overrides the models in the config"))
    ap.add_argument("--sites", help=h("只测这些站点", "test only these relays"))
    ap.add_argument("--rounds", type=int, default=3, help=h("每个模型每道题重复几轮（默认 3；少于 2 轮样本不够，不下结论）", "rounds per model (default: 3; fewer than 2 is too few for a conclusion)"))
    ap.add_argument("--effort", default="", help=h("reasoning.effort（默认不传，用上游默认）", "reasoning.effort (not sent by default)"))
    ap.add_argument("--concurrency", type=int, default=4, help=h("并发数（默认 4）", "parallel requests (default: 4)"))
    ap.add_argument("--timeout", type=int, default=300, help=h("单条请求超时秒数（默认 300）", "seconds before a request times out (default: 300)"))
    ap.add_argument("--out", help=h("结果目录（默认 results/route-<时间戳>）", "results directory (default: results/route-<timestamp>)"))
    ap.add_argument("--report", help=h("不发请求，只用已有的 raw.jsonl 重出结论", "send nothing; redo the report from an existing raw.jsonl"))
    args = ap.parse_args()
    if args.report:
        with open(args.report, encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
        for r in rows:   # 用当前的分桶规则重算池标签
            r["pool"] = pool_of(r["tier"], r["instr"], r["input"])
        md = []
        for name in dict.fromkeys(r["site"] for r in rows):
            md += verdict(name, [r for r in rows if r["site"] == name])[0]
        print("\n".join(md + [footer()]))
        return
    sites = load_sites(args)
    outdir = args.out or os.path.join(HERE, "results", "route-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(outdir, exist_ok=True)
    n = sum(len(s["models"]) for s in sites) * len(PROBES) * args.rounds
    print(show(T(f"共 {n} 条请求，结果目录 {outdir}", f"{n} requests. Results directory: {outdir}")), flush=True)
    now = f"{datetime.datetime.now():%Y-%m-%d %H:%M}"
    bait, daily = (", ".join(p[0] for p in PROBES if p[1] == k) for k in ("bait", "daily"))
    md, data = [show(T(f"# GPT 路由探测 {now}", f"# GPT routing check {now}")), "",
                show(T(f"每个模型 {len(PROBES)} 道题 × {args.rounds} 轮；诱饵题 {bait}，日常题 {daily}。",
                       f"{len(PROBES)} prompts × {args.rounds} rounds per model. Test prompts: {bait}. Everyday prompts: {daily}.")), ""], []
    with open(os.path.join(outdir, "raw.jsonl"), "w", encoding="utf-8") as out:
        for s in sites:
            m, d = verdict(s["name"], run_site(s, args, out))
            md += m
            data += d
    md.append(footer())
    with open(os.path.join(outdir, "verdict.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    with open(os.path.join(outdir, "verdict.json"), "w", encoding="utf-8") as f:
        json.dump(dict(tool="route_probe", time=now, rounds=args.rounds, results=data), f, ensure_ascii=False, indent=1)
    print("\n" + "\n".join(md))


if __name__ == "__main__":
    main()
