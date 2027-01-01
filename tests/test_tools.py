"""Run with: python3 -m unittest discover tests    （全程用本机模拟站点，不联网、不花钱）"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mock_relay  # noqa: E402
import relay_bench as rb  # noqa: E402
import route_probe as rp  # noqa: E402

CJK = re.compile("[\u3000-\u30ff\u3400-\u9fff\uff00-\uffef]")
SMALL = ["--threshold", "20000", "--chapter-words", "800"]     # the long-context tests at a tenth of their size


class Clock:
    """time, except that sleep() returns at once and moves the clock forward."""
    def __init__(self):
        self.skipped = 0.0

    def time(self):
        return time.time() + self.skipped

    def sleep(self, s):
        self.skipped += s

    def __getattr__(self, name):
        return getattr(time, name)


class Case(unittest.TestCase):
    def setUp(self):
        self.srv = mock_relay.connect()
        self.addCleanup(urllib.request.install_opener, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def main(self, module, argv, stdin=""):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", [module.__name__ + ".py"] + argv), mock.patch.object(module, "time", Clock()), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            module.main()
        return out.getvalue()

    def config(self, relays, **extra):
        """relays: {name: model}. The name picks the behaviour in mock_relay.BEHAVIOURS."""
        path = os.path.join(self.dir, "config.json")
        cfg = dict(settle_seconds=0, sites=[dict(name=n, base_url=f"{self.srv.url}/{n}", api_key="k", model=m) for n, m in relays.items()], **extra)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return path

    def bench(self, tests, relays, *argv, **extra):
        if not isinstance(relays, dict):
            relays = {relays: "claude-opus-5-5"}
        self.out = tempfile.mkdtemp(dir=self.dir)
        self.stdout = self.main(rb, tests.split() + ["-y", "--config", self.config(relays, **extra), "--out", self.out] + SMALL + list(argv))
        with open(os.path.join(self.out, "verdict.json"), encoding="utf-8") as f:
            self.report = json.load(f)
        return {n: {c["id"]: c for c in r["checks"]} for n, r in self.report["relays"].items()}

    def read(self, name):
        with open(os.path.join(self.out, name), encoding="utf-8") as f:
            return f.read()

    def assertStatus(self, checks, cid, status, reason=None):
        self.assertIn(cid, checks)
        self.assertEqual((checks[cid]["status"], checks[cid]["reason"]), (status, reason), checks[cid])


class RelayBench(Case):
    def test_good_relay_passes_everything(self):
        c = self.bench("all --heavy", "good", fingerprint_ref=None)["good"]
        neutral = {"tokenizer": "no_baseline", "speed": "comparison_only"}
        for cid, x in c.items():
            self.assertStatus(c, cid, "none" if cid in neutral else "pass", neutral.get(cid))
        self.assertEqual(len(c), 19)

    def test_relay_that_is_down_gets_no_conclusion(self):
        c = self.bench("all --heavy", "down")["down"]
        self.assertEqual({x["status"] for x in c.values()}, {"none"}, c)
        md = self.read("verdict.md")
        self.assertNotRegex(md.split("| 检查项 |")[1].split("- **down**")[0], "✅|❌|⚠️")
        self.assertIn("**down**：没有结论", md)

    def test_refusals_are_not_scored(self):
        c = self.bench("probe auth iq trunc", "refuses")["refuses"]
        self.assertEqual({x["status"] for x in c.values()}, {"none"}, c)
        self.assertEqual(c["reasoning"]["reason"], "refused")

    def test_rejected_long_prompt_is_not_missing_content(self):
        c = self.bench("trunc", "limit", "--control")["limit"]
        self.assertStatus(c, "trunc_control", "pass")
        self.assertStatus(c, "trunc_long", "none", "rejected")
        self.assertIn("HTTP 400", self.read("verdict.md"))

    def test_boundary_only_asks_about_chapters_it_sent(self):
        args = ["--threshold", "200000", "--chapter-words", "8000"]     # the defaults
        self.assertStatus(self.bench("boundary", "good", *args)["good"], "boundary_found", "pass")

    def test_rejected_long_prompts_in_longconv_and_boundary(self):
        c = self.bench("longconv boundary", "limit")["limit"]
        self.assertStatus(c, "longconv_recall", "none", "rejected")
        self.assertStatus(c, "boundary_found", "none", "rejected")

    def test_truncated_prompt_is_caught(self):
        c = self.bench("trunc boundary", "truncates", "--control")["truncates"]
        self.assertStatus(c, "trunc_control", "pass")
        self.assertStatus(c, "trunc_long", "fail", "missing_chapters")
        self.assertTrue(c["trunc_long"]["values"]["marker"])
        self.assertStatus(c, "boundary_found", "fail", "out_of_range")

    def test_one_skipped_chapter_is_only_a_warning(self):
        self.assertStatus(self.bench("trunc", "drops_one")["drops_one"], "trunc_long", "warn", "missing_chapters")

    def test_answer_without_a_list_is_no_conclusion(self):
        self.assertStatus(self.bench("trunc", "no_list")["no_list"], "trunc_long", "none", "unreadable")

    def test_cache_reads_are_judged_by_the_price_of_the_model(self):
        for model, ratio in (("claude-opus-5-5", 0.05), ("claude-opus-5", 0.1), ("claude-sonnet-5", 0.1), ("claude-haiku-4-5-20251001", 0.1)):
            with self.subTest(model):
                c = self.bench("cachebill", {"good": model})["good"]
                self.assertStatus(c, "bill_read", "pass")
                self.assertEqual(c["bill_read"]["values"]["list_ratio"], ratio)
                self.assertStatus(c, "bill_write", "pass")

    def test_wrong_cache_prices_are_caught(self):
        for model in ("claude-opus-5-5", "claude-opus-5"):
            c = self.bench("cachebill", {"reads_at_input_price": model, "writes_double": model})
            self.assertStatus(c["reads_at_input_price"], "bill_read", "fail", "out_of_range")
            self.assertStatus(c["reads_at_input_price"], "bill_write", "pass")
            self.assertStatus(c["writes_double"], "bill_read", "pass")
            self.assertStatus(c["writes_double"], "bill_write", "fail", "out_of_range")

    def test_the_reported_write_duration_is_shown_and_does_not_change_the_limit(self):
        cases = {"good": ("pass", "5m", "reported as a 5-minute write"), "writes_double": ("fail", "5m", "reported as a 5-minute write"),
                 "writes_1h": ("fail", "1h", "reported as a 1-hour write"), "ttl_unstated": ("pass", None, "not reported as a 5-minute or 1-hour write")}
        for lang in ("en", "zh"):
            c = self.bench("cachebill", dict.fromkeys(cases, "claude-opus-5-5"), "--lang", lang)
            rows = [x for x in self.read("verdict.md").splitlines() if "list price 1.25 for 5 minutes, 2 for 1 hour" in x or "官方 5 分钟 1.25，1 小时 2" in x]
            self.assertEqual(len(rows), 1, self.read("verdict.md"))
            for name, (status, ttl, words) in cases.items():
                self.assertStatus(c[name], "bill_write", status, "out_of_range" if status == "fail" else None)
                self.assertEqual(c[name]["bill_write"]["values"]["reported_ttl"], ttl)
                if lang == "en":
                    self.assertIn(words, rows[0])

    def test_minimal_request_names_only_the_limit(self):
        for size, status in ((rb.MINIMAL_LIMIT, "pass"), (rb.MINIMAL_LIMIT + 1, "fail")):
            r = dict(ok=True, stop_reason="end_turn", usage=dict(input_tokens=size))
            (row,) = rb.checks_probe(dict(minimal=r), "claude-opus-5-5", None)
            self.assertEqual((row["status"], row["values"]["input_tokens"]), (status, size))
            self.assertIn("above 40", row["note"].en)
            self.assertNotIn("normal", row["note"].en)

    def test_unknown_model_gets_no_billing_conclusion(self):
        c = self.bench("cachebill", {"good": "claude-next-9"})["good"]
        self.assertStatus(c, "bill_read", "none", "unknown_model")
        self.assertStatus(c, "bill_write", "none", "unknown_model")
        self.assertIn("claude-next-9", self.stdout)

    def test_no_usage_endpoint(self):
        self.assertStatus(self.bench("cachebill", "no_usage_endpoint")["no_usage_endpoint"], "bill", "none", "no_usage_endpoint")

    def test_one_failed_usage_reading_is_not_other_spending(self):
        c = self.bench("cachebill", "usage_drops_out")["usage_drops_out"]
        self.assertStatus(c, "bill", "none", "no_usage_endpoint")

    def test_charges_for_lost_answers_do_not_skew_the_rate(self):
        c = self.bench("longout cache trunc", "breaks_off", "--sizes", "3000,4000,6000")["breaks_off"]
        self.assertStatus(c, "longout_complete", "none", "incomplete")
        self.assertStatus(c, "rate", "pass")
        self.assertEqual(set(c["rate"]["values"]), {"cache", "trunc"})

    def test_part_of_the_questions_is_not_scored(self):
        c = self.bench("iq", "good", "--questions", "Q1,Q2")["good"]
        self.assertStatus(c, "reasoning", "none", "too_few_samples")
        self.assertEqual(c["reasoning"]["values"], dict(correct=2, answered=2, not_answered=0))

    def test_failed_questions_are_not_wrong_answers(self):
        c = self.bench("iq", "patchy")["patchy"]
        self.assertStatus(c, "reasoning", "none", "request_failed")
        self.assertEqual(c["reasoning"]["values"], dict(correct=6, answered=6, not_answered=3))

    def test_weak_model_is_caught(self):
        c = self.bench("iq auth", "weak")["weak"]
        self.assertStatus(c, "reasoning", "fail", "out_of_range")
        self.assertStatus(c, "knowledge", "fail", "out_of_range")

    def test_reasoning_scale(self):
        def status(right, total):
            d = {i: dict(ok=True, stop_reason="end_turn", correct=i < right) for i in range(total)}
            return rb.checks_iq(d, "claude-opus-5-5", None)[0]["status"]
        self.assertEqual([status(n, 10) for n in (10, 9, 8, 7, 6)], ["pass", "pass", "warn", "warn", "fail"])
        self.assertEqual([status(n, 9) for n in (9, 8, 7, 6)], ["pass", "pass", "warn", "fail"])
        self.assertEqual(status(7, 7), "none")

    def test_old_knowledge_only_counts_for_models_that_should_know(self):
        c = self.bench("auth", {"old_facts": "claude-haiku-4-5"})["old_facts"]
        self.assertStatus(c, "knowledge", "none", "no_baseline")

    def test_long_conversation(self):
        self.assertStatus(self.bench("longconv", "forgets")["forgets"], "longconv_recall", "fail", "out_of_range")
        c = self.bench("longconv", "always_wrong")["always_wrong"]
        self.assertStatus(c, "longconv_recall", "none", "no_baseline")
        self.assertEqual(c["longconv_recall"]["values"]["below_correct"], 0)
        self.assertStatus(self.bench("longconv", "good", "--turns", "4")["good"], "longconv_recall", "none", "too_few_samples")

    def test_other_problems_are_caught(self):
        c = self.bench("probe auth effort longout cache", {n: "claude-opus-5-5" for n in
                       ("hidden_prompt", "no_signature", "auto_cache", "never_caches", "flat_effort", "grows")})
        self.assertStatus(c["hidden_prompt"], "hidden_prompt", "fail", "out_of_range")
        self.assertStatus(c["no_signature"], "features", "warn", "feature_missing")
        self.assertStatus(c["auto_cache"], "cache_uninvited", "fail", "out_of_range")
        self.assertStatus(c["never_caches"], "cache_hits", "warn", "out_of_range")
        self.assertStatus(c["flat_effort"], "effort", "warn", "out_of_range")
        self.assertStatus(c["grows"], "longout_input", "fail", "out_of_range")

    def test_tokenizer_reference(self):
        c = self.bench("auth", "good")["good"]
        ref = c["tokenizer"]["values"]["tokens"]
        self.assertStatus(self.bench("auth", "good", fingerprint_ref=ref)["good"], "tokenizer", "pass")
        self.assertStatus(self.bench("auth", "good", fingerprint_ref=ref + 9)["good"], "tokenizer", "fail", "out_of_range")

    def test_budget_stop_is_no_conclusion(self):
        c = self.bench("probe iq", "good", budget_usd_per_site=0)["good"]
        self.assertStatus(c, "probe", "none", "budget")
        self.assertStatus(c, "iq", "none", "budget")

    # ---- Q7 ----
    def sent_q7(self):
        return any(rb.IQ["Q7"][0][:60] in json.dumps(b.get("messages"), ensure_ascii=False) for _, _, b in self.srv.seen)

    def test_model_code_does_not_run_by_default(self):
        with mock.patch.object(rb, "grade_code", side_effect=AssertionError("ran model code")):
            c = self.bench("iq", "good")["good"]
        self.assertStatus(c, "reasoning", "pass")
        self.assertEqual(c["reasoning"]["values"]["answered"], 9)
        self.assertFalse(self.sent_q7())

    def test_model_code_runs_with_the_flag_after_a_warning(self):
        c = self.bench("iq", "good", "--run-model-code")["good"]
        self.assertEqual(c["reasoning"]["values"], dict(correct=10, answered=10, not_answered=0))
        self.assertLess(self.stdout.index("没有沙箱"), self.stdout.index("开始测试 iq"))

    def test_model_code_needs_a_yes(self):
        with self.assertRaises(SystemExit) as e:
            self.main(rb, ["iq", "--run-model-code", "--config", self.config({"good": "claude-opus-5-5"}), "--out", self.dir], stdin="n\n")
        self.assertIn("已取消", str(e.exception))
        self.assertEqual(self.srv.seen, [])

    def test_asking_for_q7_or_an_unknown_question(self):
        for names, text in (("Q7", "--run-model-code"), ("Q1,Q99", "Q99")):
            with self.assertRaises(SystemExit) as e:
                self.main(rb, ["iq", "--questions", names, "--config", self.config({"good": "claude-opus-5-5"})])
            self.assertIn(text, str(e.exception))

    # ---- config ----
    def example(self):
        with open(os.path.join(rb.HERE, "config.example.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["sites"][0]["base_url"], cfg["settle_seconds"] = self.srv.url + "/good", 0
        path = os.path.join(self.dir, "example.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return ["probe", "--config", path, "--out", self.dir]

    def test_example_config_works_with_one_relay_filled_in(self):
        with mock.patch.dict(os.environ, {"RELAY_A_KEY": "k"}):
            os.environ.pop("RELAY_B_KEY", None)
            out = self.main(rb, self.example())
            self.assertIn("跳过：站点 relayB", out)
            self.main(rb, self.example() + ["--sites", "relayA"])
            with self.assertRaises(SystemExit) as e:
                self.main(rb, self.example() + ["--sites", "relayB"])
            self.assertIn("RELAY_B_KEY", str(e.exception))

    def test_no_key_at_all_is_an_error(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("RELAY_A_KEY", None)
            os.environ.pop("RELAY_B_KEY", None)
            with self.assertRaises(SystemExit):
                self.main(rb, self.example())

    # ---- language ----
    def test_english_output_has_no_chinese(self):
        relays = {n: "claude-opus-5-5" for n in ("good", "down", "limit", "truncates", "weak", "never_caches", "no_usage_endpoint", "grows", "always_wrong")}
        self.bench("all --heavy", relays, "--lang", "en", "--control", "--run-model-code")
        for text in (self.stdout, self.read("verdict.md"), self.read("summary.md")):
            # Q8 is asked in Chinese, so the model's answer to it may be Chinese.
            self.assertEqual([x for x in text.splitlines() if CJK.search(x) and not x.startswith("- Q8: ")], [])
        self.bench("cachebill", {"good": "claude-next-9"}, "--lang", "en")
        self.assertIsNone(CJK.search(self.stdout + self.read("verdict.md")))

    def test_json_does_not_depend_on_the_language(self):
        def fields(x):
            return {k: fields(v) for k, v in x.items()} if isinstance(x, dict) else [fields(v) for v in x[:1]] if isinstance(x, list) else type(x).__name__
        relays, got = {"good": "claude-opus-5-5", "limit": "claude-opus-5-5"}, []
        for lang in ("zh", "en"):
            self.srv.cache.clear()
            with mock.patch.object(rb.os, "urandom", lambda n: b"\x01" * n):     # same documents in both runs
                self.bench("probe auth iq cache longout trunc", relays, "--lang", lang, "--control")
            per_test = {t: json.loads(self.read(t + ".json")) for t in self.report["tests"]}
            got.append((self.report["relays"], fields(per_test)))
        self.assertEqual(got[0], got[1])

    def test_english_help_and_errors(self):
        for module in (rb, rp):
            out = io.StringIO()
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(out), mock.patch.object(sys, "argv", ["x", "--lang", "en", "--help"]):
                module.main()
            self.assertIsNone(CJK.search(out.getvalue()))
        for argv in (["nope"], ["iq", "--questions", "Q7"], ["iq", "--questions", "Q99"], ["probe", "--config", "/none"],
                     ["probe", "--sites", "x", "--config", self.config({"good": "m"})]):
            with self.assertRaises(SystemExit) as e:
                self.main(rb, argv + ["--lang", "en"])
            self.assertIsNone(CJK.search(str(e.exception)), e.exception)


class RouteProbe(Case):
    def probe(self, relays, *argv):
        path = os.path.join(self.dir, "route.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(dict(sites=[dict(name=n, base_url=f"{self.srv.url}/{n}", api_key="k", models=m) for n, m in relays.items()]), f)
        self.out = tempfile.mkdtemp(dir=self.dir)
        self.stdout = self.main(rp, ["--config", path, "--out", self.out, "--concurrency", "1"] + list(argv))
        with open(os.path.join(self.out, "verdict.json"), encoding="utf-8") as f:
            return {(r["relay"], r["model"]): {c["id"]: c for c in r["checks"]} for r in json.load(f)["results"]}

    def test_verdicts(self):
        got = self.probe({"good": ["model-a"], "gpt_split": ["model-a"], "gpt_mixed": ["model-a"], "gpt_no_tier": ["model-a"], "down": ["model-a"]})
        self.assertStatus(got["good", "model-a"], "routing", "pass")
        self.assertStatus(got["gpt_split", "model-a"], "routing", "fail", "separate_routing")
        self.assertStatus(got["gpt_mixed", "model-a"], "routing", "warn", "mixed_upstreams")
        self.assertStatus(got["gpt_no_tier", "model-a"], "routing", "none", "no_fingerprint")
        self.assertStatus(got["down", "model-a"], "routing", "none", "request_failed")

    def test_several_models_on_one_relay_are_judged_apart(self):
        got = self.probe({"gpt_per_model": ["model-a", "model-b"]})
        self.assertStatus(got["gpt_per_model", "model-a"], "routing", "pass")
        self.assertStatus(got["gpt_per_model", "model-b"], "routing", "pass")

    def test_one_round_is_too_few(self):
        self.assertStatus(self.probe({"gpt_split": ["m"]}, "--rounds", "1")["gpt_split", "m"], "routing", "none", "too_few_samples")

    def test_inflated_input(self):
        self.assertStatus(self.probe({"gpt_inflated": ["m"]})["gpt_inflated", "m"], "inflated_input", "fail", "inflated_input")

    def test_english_and_report(self):
        relays = {n: ["model-a", "model-b"] for n in ("good", "gpt_split", "gpt_mixed", "gpt_no_tier", "gpt_inflated", "down")}
        self.probe(relays, "--lang", "en")
        raw = os.path.join(self.out, "raw.jsonl")
        again = self.main(rp, ["--report", raw, "--lang", "en"])
        with open(os.path.join(self.out, "verdict.md"), encoding="utf-8") as f:
            md = f.read()
        self.assertIsNone(CJK.search(self.stdout + md + again))
        self.assertIn(again.strip(), md)
        with open(raw, encoding="utf-8") as f:
            self.assertIn("default/零注入", {json.loads(x)["pool"] for x in f})

    def test_relay_without_a_key_is_skipped(self):
        path = os.path.join(self.dir, "r.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(dict(models=["m"], sites=[dict(name="a", base_url=self.srv.url + "/good", api_key="k"), dict(name="b", base_url="http://b.test", api_key_env="NO_SUCH_KEY")]), f)
        self.assertIn("跳过：站点 b", self.main(rp, ["--config", path, "--out", self.dir, "--rounds", "1"]))
        with self.assertRaises(SystemExit):
            self.main(rp, ["--config", path, "--sites", "b"])


if __name__ == "__main__":
    unittest.main()
