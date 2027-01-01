# relay-bench: check what a Claude API relay actually serves

English | [简体中文](README.md)

An API relay sits between you and Anthropic. You pay the relay, it forwards your requests, and you take its word for which model answered and how many tokens you used. relay-bench sends test requests through a relay with your own key and looks for signs of trouble: hidden system prompts, a weaker model behind an Opus name, cache reads billed at the wrong price, and long prompts with the middle cut out.

- **Run it:** `python3 relay_bench.py check -y --lang en`, after a short [setup](#quick-start). It needs Python 3.8 or later and no packages.
- **Language:** the scripts print Chinese by default. Every command below uses `--lang en`.
- **Cost:** about $3 per relay at Anthropic's list price for Claude Opus 5.5, charged to your relay balance at the relay's own rate. A first connectivity test costs about $0.001.
- **What it cannot tell you:** it cannot prove which model answered, and it says nothing about requests it did not send. A pass means these requests showed no problem. A fail is a reason to look at the raw responses, not proof of fraud. See [Limits](#limits).

**Who makes this:** [CoreCode](https://corecode.live) develops relay-bench and releases it under the MIT license. CoreCode also sells access to Claude through its own API relay, so we have a commercial interest in how relays are judged. The scripts contain no special handling for CoreCode, and you can run them against us like any other relay.

On CoreCode's own relay, "Cache writes billed at the write price" gets ❌ when the request goes to an upstream that keeps a cache entry for a full hour. There, CoreCode uses the one-hour cache for streamed requests that don't set a duration, and a write costs twice the input price instead of 1.25 times ([details](https://corecode.live/docs/en/cache/#ttl)). In our own run on 2027-01-01 (`claude-opus-5-5`, one run) the ratio was 2.00. The limit is the same for every relay.

## Before you run it

- **Use a separate key with a small spending limit.** The scripts send it only to the `base_url` you configure. Nothing is sent to CoreCode unless CoreCode is the relay you are testing.
- **Model-written code runs only if you ask for it.** Question Q7 of the `iq` test asks the model for a Python function and has to run it to grade it. It is off by default. See [The code question](#the-code-question).
- **Read the files before you share them.** `results/` holds full model answers and response headers. It is in `.gitignore`, and so is `config.json`.

## Quick start

```bash
git clone https://github.com/CoreCodeAI/relay-bench.git
cd relay-bench
cp config.example.json config.json
```

Edit `config.json`. The example lists two relays. To test one, fill in the first and leave the second: relays without a key are skipped with a notice.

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
python3 relay_bench.py probe --lang en       # connectivity and hidden prompt, about $0.001
python3 relay_bench.py check -y --lang en    # the recommended set, about $3
```

Add more entries to `sites` to compare relays side by side. The relay must accept the Anthropic Messages API (`POST /v1/messages`).

Each run writes to `results/<timestamp>/`:

| File | Contents |
|---|---|
| `verdict.md` | One table: ✅ as expected, ⚠️ worth a second look, ❌ outside the expected range, — no conclusion |
| `verdict.json` | The same results for programs. IDs, statuses and reasons do not change with `--lang` |
| `summary.md` | The measurements behind the verdict |
| `<test>.json` | Raw responses, usage and response headers. The keys and notes are partly in Chinese in either language |

## Tests and cost

Costs are estimates built into the script, per relay, at Claude Opus 5.5 list prices ($4 per million input tokens, $20 output). They are not measured bills. For another Claude model, the script scales its estimate by that model's input price. What you pay is the list-price cost times the relay's rate.

| Test | What it checks | List price |
|---|---|---|
| `probe` | Minimal request, model list, response headers, usage endpoint | $0.001 |
| `auth` | Hidden prompts, knowledge questions, tokenizer count, thinking signature present, tools, structured output, images | $0.05 |
| `iq` | 9 questions with fixed answers, plus one coding question if you add `--run-model-code` | $0.25 |
| `effort` | Whether the `effort` setting changes how much the model thinks | $0.15 |
| `speed` | Time to first token, output speed, 8 parallel requests | $0.15 |
| `longout` | Long outputs arrive whole, and input tokens do not grow with output length | $0.65 |
| `cache` | Hit rate for four ways of caching, plus a control with no caching | $0.35 |
| `cachebill` | What cache writes and reads really cost, from the change in your balance | $0.05 |
| `longconv` | Recall and caching over 20 turns, up to about 390,000 tokens | $4.80; about $2.80 if the cache survives the pause |
| `boundary` | Recall, reasoning and speed on both sides of 200,000 tokens | $3.30 |
| `trunc` | Whether parts of a prompt of about 290,000 tokens go missing | $1.50, plus $0.80 with `--control` |

| Set | Tests | List price |
|---|---|---|
| `check` | `probe auth iq cache cachebill trunc`, with the `trunc` control | $3 |
| `all` | The first eight tests | $1.65 |
| `all --heavy` | All eleven, without the `trunc` control | $11.25 |

If the estimate is above $1, the script asks before it starts; `-y` skips the question. `budget_usd_per_site` (default 15) stops new requests once a relay's running total reaches that list-price amount. Requests already in flight still finish, so a run can end slightly above it.

## Reading the results

A result is scored only when there is something to score. If requests fail, the relay rejects a prompt, too few samples come back, or there is no reference for the model, the row says "no conclusion" and gives the reason.

| Row in `verdict.md` | ID in `verdict.json` | How it is judged |
|---|---|---|
| No hidden system prompt | `hidden_prompt` | ❌ if a minimal request reports more than 40 input tokens |
| Knowledge of 2025 | `knowledge` | ✅ 4 of 4, ⚠️ 3, ❌ 2 or fewer. Only for models with a knowledge cutoff in 2026 or later |
| Features | `features` | ⚠️ if the thinking signature, strict tools, structured output or images came back wrong |
| Tokenizer count | `tokenizer` | ❌ if it differs from `fingerprint_ref`; no conclusion if that is not set |
| Reasoning questions | `reasoning` | ✅ from 85% correct, ⚠️ from 70%, otherwise ❌. Needs at least 8 answers and an Opus 5.x model |
| Effort setting works | `effort` | ⚠️ unless `max` uses over 1.5 times the thinking tokens of `low` |
| Speed and parallel requests | `speed` | Never scored, for comparison only |
| Long output is complete | `longout_complete` | ⚠️ if lines are missing |
| Input tokens stay flat | `longout_input` | ❌ if near-identical prompts differ by more than 300 input tokens |
| No caching you did not ask for | `cache_uninvited` | ❌ if the uncached control reports cache writes or reads |
| Caching works | `cache_hits` | ⚠️ if system (A), user-message (B) or multi-turn (D) caching never hits |
| Cache reads billed at the cache price | `bill_read` | Read price ÷ input price, against the list price of the model you test: ✅ 0.5 to 1.8 times it, ❌ above, ⚠️ below |
| Cache writes billed at the write price | `bill_write` | Write price ÷ input price: ✅ 1.0–1.55, ❌ above, ⚠️ below. List price is 1.25 for 5 minutes and 2.0 for 1 hour, so a relay that upgrades you to 1-hour caching gets ❌. The row also gives the duration the relay reported |
| No cache charges without caching | `bill_uncached` | ❌ if the uncached request reports cache writes or reads |
| Reported cache reads match the text sent | `bill_reported` | ⚠️ above 1.5 times |
| Cache billing | `bill` | Shown when the test was skipped or other spending disturbed it; no conclusion |
| Recall in a long conversation | `longconv_recall` | ❌ if recall above the threshold is over 20 points lower than below it. Needs 3 turns on each side and at least 80% recall below |
| Passages found on both sides of the threshold | `boundary_found` | ❌ if the model answers `NOTFOUND` |
| Nothing missing from a long prompt | `trunc_long`, `trunc_control` | ❌ if two or more chapters are missing, or one is and the model mentions a `[...]` marker. ⚠️ for one missing chapter or a wrong code |
| Same rate across tests | `rate` | ⚠️ if the highest rate is 1.3 times the lowest or more. Tests where an answer broke off are left out: the relay may have charged for it |

**A ❌ is not proof of fraud.** It means this result was outside the limit in the table. Before you accuse anyone, read the raw responses in the JSON files, run the test again at another time, and compare with another relay.

The model prices and knowledge cutoffs are built into `relay_bench.py` (`MODELS`), checked against [Anthropic's pricing page](https://platform.claude.com/docs/en/about-claude/pricing) on December 31, 2026. A cache read costs 0.05 times the input price on some models and 0.1 on most others. A model that is not in the list gets no conclusion on cache billing.

### How `trunc` works

The script sends numbered chapters, each with a random code in the middle, and asks the model to list every chapter and code it can see. If whole chapters are missing while the reported usage covers the full prompt, something removed text between you and the model. The control repeats this below the threshold, where nothing should be missing. Run it again before you draw a conclusion: a model can also skip a chapter by mistake. A relay that refuses the prompt with an error has not cut it, so that is reported as a rejection with no conclusion.

### How `cachebill` works

A relay can write any number it likes in `usage`, so this test reads your balance before and after each of four requests: one uncached, one that writes the cache, and two that read it. The ratios between the resulting prices do not depend on the relay's rate. It needs a usage endpoint that returns `total_usage`, as new-api and one-api relays do, and a key nothing else is using. Otherwise there is no conclusion.

## Configuration

| Field in `config.json` | Meaning | Default |
|---|---|---|
| `model` | Model ID; can also be set per relay | `claude-opus-5-5` |
| `budget_usd_per_site` | Spending stop per relay and run, at list price | `15` |
| `settle_seconds` | Wait after each test before reading the balance | `8` |
| `balance_path` | Usage endpoint; `null` turns balance reading off | `/v1/dashboard/billing/usage` |
| `balance_divisor` | Divides the returned value into the relay's credit units | `100` |
| `price_per_mtok` | Optional. Your own prices for the cost figures: `input`, `output`, `cache_write_5m`, `cache_write_1h`, `cache_read`, in dollars per million tokens. Does not affect the cache billing rows | built-in list prices |
| `fingerprint_ref` | Optional. The `auth` token count from Anthropic's own API, used as the reference | not set |
| `sites[]` | `name`, `base_url`, and `api_key` or `api_key_env` | — |

If both `api_key` and `api_key_env` are set, `api_key` is used.

The defaults are written for Claude Opus 5.x. For another Claude model, change `model`; prices follow. You may have to change the script too: it sends `output_config.effort`, which some models reject, and assumes an Opus 5.x token count per word.

### Common options

| Option | Effect |
|---|---|
| `--lang en` | English output; the default is Chinese (`zh`) |
| `--sites a,b` | Test only these relays |
| `--config PATH`, `--out DIR` | Use another config file or results directory |
| `-y`, `--yes` | Skip confirmations |
| `--questions Q1,Q2` | Run only these `iq` questions; fewer than 8 answers give no conclusion |
| `--run-model-code` | Add the coding question to `iq` |
| `--effort high` | Effort level for `iq` |
| `--runs 3`, `--concurrency 8` | Sequential and parallel requests in `speed` |
| `--sizes 520,780,1500` | Line counts for `longout` |
| `--doc-words 4000` | Document length for `cache`; `cachebill` uses half |
| `--threshold 200000` | Suspected cut-off in tokens, for the three long-context tests |
| `--chapter-words 8000`, `--chapters N` | Chapter length, and number of chapters in `trunc` |
| `--turns 20`, `--lookback 7`, `--pause 370` | Length, recall distance and final pause (seconds) of `longconv` |
| `--control` | Add the below-threshold control to `trunc` |

```bash
python3 relay_bench.py iq speed --sites relayA,relayB --lang en            # compare two relays
python3 relay_bench.py trunc --control --sites relayA -y --lang en         # truncation only
python3 relay_bench.py trunc --threshold 128000 --sites relayA --lang en   # suspect a 128,000-token cut
python3 relay_bench.py longconv --turns 10 --pause 0 --lang en             # shorter conversation, no pause
```

### The code question

```bash
python3 relay_bench.py iq --run-model-code --lang en
```

This adds Q7 to `iq`. The script warns you and asks before it starts, unless you pass `-y`. The model's function runs in a temporary directory with `python -I` and a 60-second limit. **That is not a sandbox:** the code has your user's permissions, and the relay controls what comes back. Use a container or a throwaway VM.

## GPT relays: `route_probe.py`

Some relays put several upstreams behind one name. If popular test prompts go to a good one and everyday requests to a cheap one, testing with popular prompts tells you nothing. `route_probe.py` sends both kinds through the OpenAI Responses API (`POST /v1/responses`) and checks whether they are handled differently.

```bash
export ROUTE_KEY=sk-...
python3 route_probe.py --base https://relay.example.com --models gpt-6.2-sol --rounds 3 --lang en
python3 route_probe.py --report results/route-<timestamp>/raw.jsonl --lang en   # redo the report, no requests
```

Each round sends two common test prompts (SVG drawings) and four everyday ones (arithmetic, a word problem, code, an image). Answers are only matched against expected text; no code is run. Requests are grouped by `service_tier` and by how many extra input tokens the upstream reports.

| Result | Condition |
|---|---|
| ❌ Separate routing | Fisher's exact test p < 0.01, and the shares in the main group differ by more than 50 points |
| ⚠️ Partly separate | p < 0.01, with a smaller difference |
| ⚠️ Mixed upstreams | Several groups, with no significant link to the prompt type |
| ❌ Inflated input | A prompt under 100 tokens reports 10,000 or more input tokens |
| ❌ Usage above its own breakdown | `input_tokens` is over 1.2 times the upstream's own breakdown |
| No conclusion | Fewer than 4 test prompts or 8 everyday prompts were answered (three rounds send 6 and 12), or the responses carry no `service_tier` |

Each model is judged on its own, and `verdict.json` holds the same results for programs. The script has no cost estimate or budget stop. We put two models at three rounds (36 requests) under $0.50 at list price. Routing can change with load, so repeat the test at different times.

## Limits

- **It sees only what the relay returns.** The model name, message ID, usage and headers can all be rewritten. Give more weight to what the model can do and to the balance changes than to those fields.
- **It does not identify the model.** Knowledge questions, reasoning scores and token counts can expose a poor substitute. A close relative with the same tokenizer may pass. The script checks that a thinking signature is present, not that it is valid; the [manual checks](https://corecode.live/docs/en/verify/) cover that.
- **The prompts are public.** A relay could recognize them and treat them differently.
- **One run is one sample.** Scores, speed and thinking length vary. Repeat a surprising result, and compare several relays in the same run.
- **It does not measure reliability.** Uptime and error rates need monitoring over time.
- **It sends a browser `User-Agent`,** because some relays behind Cloudflare block Python's default one. A relay that admits only certain clients may still refuse it.

## Run the tests

```bash
python3 -m unittest discover tests
```

The tests start a pretend relay on your machine. They use no network, cost nothing and take a few seconds. They check that an honest relay passes, that relays with a known problem (a cut prompt, reads billed at the input price, a hidden prompt and others) are caught, and that failures and rejections give no conclusion. To try the scripts by hand, run `python3 tests/mock_relay.py` and put the address it prints in `config.json`.

## Published measurements

CoreCode publishes checks of one group of Claude models on its own relay, with the raw data. **They were not made with relay-bench**, and they are a vendor's tests of its own service, not an independent audit or a comparison of relays.

| Data | Date and sample | Method | What it does not show |
|---|---|---|---|
| [Interface checks](https://corecode.live/docs/verify/signals/2026-12-24.json) | December 24, 2026: 6 models × 3 rounds = 18 rounds | Response format, cache write then read, and replay of a thinking block with its original and an altered signature | Which model answered. One day, one group of models |
| [Model fingerprints](https://corecode.live/docs/verify/model-trace/latest.json) | Every 3 days from October 28 to December 31, 2026, then stopped; 13 runs listed since November 25. Last run: 12 models × 3 rounds × 3 answers | [ModelTrace](https://github.com/xqy2006/ModelTrace) compares the numbers a model picks with stored fingerprints | Anything about models without a stored fingerprint, 3 of the 12 in the last run |
| [Missing-fingerprint control](https://corecode.live/docs/verify/absent-model/2026-12-25.json) | December 25, 2026: published rounds from November 25 to December 22, scored again | Remove one model's fingerprint and score its answers again | A pass or fail for any relay. It measures the method's error |

In the interface checks, all 18 rounds read the cache back, accepted the original thinking block and refused the altered one. In the control, removing the Claude Opus 5.5 fingerprint cut its average "is Claude" probability from 99.8% to 11.5% over 30 rounds, so a low score for a model without a fingerprint is not evidence of a fake.

The [verification page](https://corecode.live/docs/en/verify/) explains each method and its limits, and shows how to run the interface checks by hand.

## Citing

Use the "Cite this repository" button on GitHub, or [CITATION.cff](CITATION.cff). Name the version you ran, or the commit if it is not a release:

> CoreCode. *relay-bench* (v0.1.0) [computer software]. https://github.com/CoreCodeAI/relay-bench

When you publish results, include the date, the model ID, the command, the number of runs and any failed requests. For the measurements above, link to the dated JSON file and name CoreCode as the source. `latest.json` summarizes the last fingerprint run, on December 31, 2026; its `run` field gives the dated file.

## License

[MIT](LICENSE)
