# relay-bench: check what a Claude API relay actually serves

English | [简体中文](README.md)

An API relay sits between you and Anthropic. You pay the relay, it forwards your requests, and you take its word for which model answered and how many tokens you used. relay-bench sends test requests through a relay with your own key and looks for signs of trouble: hidden system prompts, a weaker model behind an Opus name, cache reads billed at the wrong price, and long prompts with the middle cut out.

- **Run it:** `python3 relay_bench.py check -y`, after a short [setup](#quick-start). It needs Python 3.8 or later and no packages.
- **Cost:** about $3 per relay at Anthropic's list price for Claude Opus 5.5, charged to your relay balance at the relay's own rate. A first connectivity test costs about $0.001.
- **What it cannot tell you:** it cannot prove which model answered, and it says nothing about requests it did not send. A pass means these requests showed no problem. A fail is a reason to look at the raw responses, not proof of fraud. See [Limits](#limits).

**Who makes this:** [CoreCode](https://corecode.live) develops relay-bench and releases it under the MIT license. CoreCode also sells access to Claude through its own API relay, so we have a commercial interest in how relays are judged. The scripts contain no special handling for CoreCode, and you can run them against us like any other relay.

> The scripts print their results in Chinese. [Reading the results](#reading-the-results) translates every row of the report.

## Before you run it

- **Use a separate key with a small spending limit.** The scripts send it only to the `base_url` you configure. Nothing is sent to CoreCode unless CoreCode is the relay you are testing.
- **The `iq` test runs code on your machine.** Question Q7 asks the model to write a Python function, then runs the answer in a temporary directory with `python -I` and a 60-second limit. That is not a sandbox: the code has your user's permissions, and the relay controls what comes back. For a relay you do not trust, use a container or a disposable VM, or [skip Q7](#skip-the-code-question). `check` and `all` both include `iq`.
- **Read the files before you share them.** `results/` holds full model answers and response headers. It is in `.gitignore`, and so is `config.json`.

## Quick start

```bash
git clone https://github.com/CoreCodeAI/relay-bench.git
cd relay-bench
cp config.example.json config.json
```

Edit `config.json`. The example lists two relays, and **every relay in the file needs a key**, even if you select one with `--sites`. To test a single relay, keep one entry:

```json
"sites": [
  {
    "name": "relayA",
    "base_url": "https://relay-a.example.com",
    "api_key_env": "RELAY_A_KEY"
  }
]
```

Leave `/v1` off `base_url`. Then:

```bash
export RELAY_A_KEY=sk-...
python3 relay_bench.py probe       # connectivity and hidden prompt, about $0.001
python3 relay_bench.py check -y    # the recommended set, about $3
```

Add more entries to `sites` to compare relays side by side. The relay must accept the Anthropic Messages API (`POST /v1/messages`).

Each run writes to `results/<timestamp>/`:

| File | Contents |
|---|---|
| `verdict.md` | One table: ✅ pass, ⚠️ suspicious, ❌ outside the expected range, — no conclusion |
| `summary.md` | The measurements behind the verdict |
| `<test>.json` | Raw responses, usage and response headers |

## Tests and cost

Costs are estimates built into the script, per relay, at Claude Opus 5.5 list prices ($4 per million input tokens, $20 output). They are not measured bills, and they do not change when you edit the prices in `config.json`. What you pay is the list-price cost times the relay's rate.

| Test | What it checks | List price |
|---|---|---|
| `probe` | Minimal request, model list, response headers, usage endpoint | $0.001 |
| `auth` | Hidden prompts, knowledge questions, tokenizer count, thinking signature present, tools, structured output, images | $0.05 |
| `iq` | 10 questions with fixed answers, including one coding task | $0.25 |
| `effort` | Whether the `effort` setting changes how much the model thinks | $0.15 |
| `speed` | Time to first token, output speed, 8 parallel requests | $0.15 |
| `longout` | Long outputs arrive whole, and input tokens do not grow with output length | $0.65 |
| `cache` | Hit rate for four ways of caching, plus a control with no caching | $0.35 |
| `cachebill` | What cache writes and reads really cost, from the change in your balance | $0.05 |
| `longconv` | Recall and caching over 20 turns, up to about 390,000 tokens | $4 |
| `boundary` | Recall, reasoning and speed on both sides of 200,000 tokens | $3.30 |
| `trunc` | Whether parts of a prompt of about 290,000 tokens go missing | $1.50, plus $0.80 with `--control` |

| Set | Tests | List price |
|---|---|---|
| `check` | `probe auth iq cache cachebill trunc`, with the `trunc` control | $3 |
| `all` | The first eight tests | $1.65 |
| `all --heavy` | All eleven, without the `trunc` control | $10.45 |

If the estimate is above $1, the script asks before it starts; `-y` skips the question. `budget_usd_per_site` (default 15) stops new requests once a relay's running total reaches that list-price amount. Requests already in flight still finish, so a run can end slightly above it.

## Reading the results

`verdict.md` uses these fixed limits. Rows appear only for the tests you ran.

| Row in the report | Meaning | How it is judged |
|---|---|---|
| 偷塞系统提示词 | Hidden system prompt | ❌ if a minimal request reports more than 40 input tokens; 13–15 is normal |
| 真模型（知识截止） | Knowledge of 2025 events | ✅ only for 4 of 4, otherwise ❌ |
| 功能完整 | Thinking signature, strict tools, structured output, images | ⚠️ if any is missing or wrong |
| 分词器指纹 | Token count of a fixed text | — unless you set `fingerprint_ref`; then ❌ if it differs |
| 满血智商 | Reasoning questions | ✅ 9–10 correct, ⚠️ 7–8, ❌ 6 or fewer |
| effort 参数生效 | `effort` works | ⚠️ unless `max` uses over 1.5 times the thinking tokens of `low` |
| 生成速度 / 并发 | Speed and parallel requests | Always —, for comparison only |
| 长输出完整 | Long output is complete | ⚠️ if lines are missing or a request fails |
| 长输出不虚增输入 token | Input tokens stay flat | ❌ if near-identical prompts differ by more than 300 input tokens |
| 没设缓存不偷按写入价收 | No caching you did not ask for (`cache`) | ❌ if the uncached control reports cache writes or reads |
| 缓存真的命中 | Caching works | ⚠️ if the hit rate is 0% for system, user-message or multi-turn caching |
| 缓存读按缓存价计费 | Cache read price ÷ input price | ✅ 0.025–0.09, ❌ above, ⚠️ below; list price is 0.05 |
| 缓存写按写入价计费 | Cache write price ÷ input price | ✅ 1.0–1.55, ❌ above, ⚠️ below; list price is 1.25 for 5 minutes and 2.0 for 1 hour |
| 不设缓存不额外收费 | No caching you did not ask for (`cachebill`) | ❌ if the uncached request reports cache writes or reads |
| 上报的 cache_read 不虚增 | Reported cache reads match the text sent | ⚠️ above 1.5 times |
| 缓存计费对账 | Cache billing check as a whole | — if skipped; ⚠️ if other spending disturbed the reading |
| 长对话召回（阈值两侧） | Recall in a long conversation | ❌ if recall above the threshold is over 20 points lower than below it |
| 阈值上模型说“找不到” | The model cannot find a passage (`boundary`) | ❌ if any answer is `NOTFOUND` |
| 不截断中间内容 | Nothing cut from a long prompt (`trunc`) | ❌ if a chapter is missing, ⚠️ if all are listed but a code is wrong |
| 计费倍率 | Units charged per $1 of list price, when only one test can be compared | Always — |
| 计费倍率稳定 | The same rate across tests | ⚠️ if the highest is 1.3 times the lowest or more |

The summary line counts ❌ as 实锤异常 ("confirmed problem"). Read it as "outside the limit above".

### Check these before you accuse anyone

In the current version, some rows can be wrong for reasons that have nothing to do with the model:

- **Failed requests are scored as if they were answers.** When requests fail, the knowledge, reasoning and `trunc` rows can show ❌, and the two `cache` rows can show ✅. A relay that rejects a 290,000-token prompt with an error gets the same ❌ as one that cuts it. If a `trunc` row says `0 token`, the request failed. Look for `error` in the JSON files first.
- **The cache read limit fits only some models.** A read costs 0.05 times the input price on Claude Opus 5.6, Opus 5.5, Sonnet 5.6 and Sonnet 5.5. Most other Claude models are priced at 0.1, so a relay charging exactly the list price gets ❌. Ignore that row for them. ([Anthropic's prices](https://platform.claude.com/docs/en/about-claude/pricing), checked December 31, 2026.)
- **The reasoning score counts correct answers, not the share.** With `--questions Q1,Q7`, 2 out of 2 is still ❌.
- **`longconv` compares two recall rates.** If both are zero, the row shows ✅. Read the actual counts next to it.

### How `trunc` works

The script sends numbered chapters, each with a random code in the middle, and asks the model to list every chapter and code it can see. If whole chapters are missing while the reported usage covers the full prompt, something removed text between you and the model. The control repeats this below the threshold, where nothing should be missing. Run it again before you draw a conclusion: a model can also skip a chapter by mistake.

### How `cachebill` works

A relay can write any number it likes in `usage`, so this test reads your balance before and after each of four requests: one uncached, one that writes the cache, and two that read it. The ratios between the resulting prices do not depend on the relay's rate. It needs a usage endpoint that returns `total_usage`, as new-api and one-api relays do, and a key nothing else is using. Otherwise it skips the test or marks it unreliable.

## Configuration

| Field in `config.json` | Meaning | Default |
|---|---|---|
| `model` | Model ID; can also be set per relay | `claude-opus-5-5` |
| `budget_usd_per_site` | Spending stop per relay and run, at list price | `15` |
| `settle_seconds` | Wait after each test before reading the balance | `8` |
| `balance_path` | Usage endpoint; `null` turns balance reading off | `/v1/dashboard/billing/usage` |
| `balance_divisor` | Divides the returned value into the relay's credit units | `100` |
| `price_per_mtok` | List prices in dollars per million tokens | Opus 5.5 |
| `fingerprint_ref` | Optional. The `auth` token count from Anthropic's own API, used as the reference | not set |
| `sites[]` | `name`, `base_url`, and `api_key` or `api_key_env` | — |

If both `api_key` and `api_key_env` are set, `api_key` is used.

The defaults are written for Claude Opus 5.x. For another model, change `model` and `price_per_mtok`, and expect to change the script too: it sends `output_config.effort`, assumes an Opus 5.x token count per word, and asks about events in 2025.

### Common options

| Option | Effect |
|---|---|
| `--sites a,b` | Test only these relays |
| `--config PATH`, `--out DIR` | Use another config file or results directory |
| `-y`, `--yes` | Skip the cost confirmation |
| `--questions Q1,Q2` | Run only these `iq` questions |
| `--effort high` | Effort level for `iq` |
| `--runs 3`, `--concurrency 8` | Sequential and parallel requests in `speed` |
| `--sizes 520,780,1500` | Line counts for `longout` |
| `--doc-words 4000` | Document length for `cache`; `cachebill` uses half |
| `--threshold 200000` | Suspected cut-off in tokens, for the three long-context tests |
| `--chapter-words 8000`, `--chapters N` | Chapter length, and number of chapters in `trunc` |
| `--turns 20`, `--lookback 7`, `--pause 370` | Length, recall distance and final pause (seconds) of `longconv` |
| `--control` | Add the below-threshold control to `trunc` |

```bash
python3 relay_bench.py iq speed --sites relayA,relayB            # compare two relays
python3 relay_bench.py trunc --control --sites relayA -y         # truncation only
python3 relay_bench.py trunc --threshold 128000 --sites relayA   # suspect a 128,000-token cut
python3 relay_bench.py longconv --turns 10 --pause 0             # shorter conversation, no pause
```

### Skip the code question

```bash
python3 relay_bench.py check -y --questions Q1,Q2,Q3,Q4,Q5,Q6,Q8,Q9,Q10
```

No model-written code runs. The reasoning row then needs all 9 answers correct for a ✅.

## GPT relays: `route_probe.py`

Some relays put several upstreams behind one name. If popular test prompts go to a good one and everyday requests to a cheap one, testing with popular prompts tells you nothing. `route_probe.py` sends both kinds through the OpenAI Responses API (`POST /v1/responses`) and checks whether they are handled differently.

```bash
export ROUTE_KEY=sk-...
python3 route_probe.py --base https://relay.example.com --models gpt-6.2-sol --rounds 3
python3 route_probe.py --report results/route-<timestamp>/raw.jsonl   # redo the report, no requests
```

Each round sends two common test prompts (SVG drawings) and four everyday ones (arithmetic, a word problem, code, an image). Answers are only matched against expected text; no code is run. Requests are grouped by `service_tier` and by how many extra input tokens the upstream reports.

| Result | Condition |
|---|---|
| ❌ 诱饵分流 (test prompts routed separately) | Fisher's exact test p < 0.01, and the shares in the main group differ by more than 50 points |
| ⚠️ 诱饵倾向 (partly separated) | p < 0.01, with a smaller difference |
| ⚠️ 混池 (mixed upstreams) | Several groups, with no significant link to the prompt type |
| ❌ 输入膨胀 (inflated input) | A prompt under 100 tokens reports 10,000 or more input tokens |
| ❌ usage 放大 (inflated usage) | `input_tokens` is over 1.2 times the upstream's own breakdown |

**Test one model per run.** The report pools all models of a relay, so two models with different service tiers look like mixed upstreams. The script has no cost estimate or budget stop. We put two models at three rounds (36 requests) under $0.50 at list price. Routing can change with load, so repeat the test at different times.

## Limits

- **It sees only what the relay returns.** The model name, message ID, usage and headers can all be rewritten. Give more weight to what the model can do and to the balance changes than to those fields.
- **It does not identify the model.** Knowledge questions, reasoning scores and token counts can expose a poor substitute. A close relative with the same tokenizer may pass. The script checks that a thinking signature is present, not that it is valid; the [manual checks](https://corecode.live/docs/en/verify/) cover that.
- **The prompts are public.** A relay could recognize them and treat them differently.
- **One run is one sample.** Scores, speed and thinking length vary. Repeat a surprising result, and compare several relays in the same run.
- **It does not measure reliability.** Uptime and error rates need monitoring over time.
- **It sends a browser `User-Agent`,** because some relays behind Cloudflare block Python's default one. A relay that admits only certain clients may still refuse it.

## Published measurements

CoreCode publishes checks of one group of Claude models on its own relay, with the raw data. **They were not made with relay-bench**, and they are a vendor's tests of its own service, not an independent audit or a comparison of relays.

| Data | Date and sample | Method | What it does not show |
|---|---|---|---|
| [Interface checks](https://corecode.live/docs/verify/signals/2026-12-24.json) | December 24, 2026: 6 models × 3 rounds = 18 rounds | Response format, cache write then read, and replay of a thinking block with its original and an altered signature | Which model answered. One day, one group of models |
| [Model fingerprints](https://corecode.live/docs/verify/model-trace/latest.json) | Every 3 days; 12 runs listed from November 25 to December 28, 2026. Latest: 12 models × 3 rounds × 3 answers | [ModelTrace](https://github.com/xqy2006/ModelTrace) compares the numbers a model picks with stored fingerprints | Anything about models without a stored fingerprint, 3 of the 12 in the latest run |
| [Missing-fingerprint control](https://corecode.live/docs/verify/absent-model/2026-12-25.json) | December 25, 2026: published rounds from November 25 to December 22, scored again | Remove one model's fingerprint and score its answers again | A pass or fail for any relay. It measures the method's error |

In the interface checks, all 18 rounds read the cache back, accepted the original thinking block and refused the altered one. In the control, removing the Claude Opus 5.5 fingerprint cut its average "is Claude" probability from 99.8% to 11.5% over 30 rounds, so a low score for a model without a fingerprint is not evidence of a fake.

The [verification page](https://corecode.live/docs/en/verify/) explains each method and its limits, and shows how to run the interface checks by hand.

## Citing

Use the "Cite this repository" button on GitHub, or [CITATION.cff](CITATION.cff). There is no release yet, so include the commit you ran:

> CoreCode. *relay-bench* [computer software]. https://github.com/CoreCodeAI/relay-bench, commit `<hash>`.

When you publish results, include the date, the model ID, the command, the number of runs and any failed requests. For the measurements above, link to the dated JSON file and name CoreCode as the source. `latest.json` changes with every run; its `run` field gives the dated file.

## License

[MIT](LICENSE)
