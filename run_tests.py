"""
A small test runner for an AI assistant.

    python run_tests.py                         # test the prompt on Claude
    python run_tests.py --repeat 3              # every case 3 times: does the AI answer the same way each time?
    python run_tests.py --only security         # one category (or one case id)
    python run_tests.py --no-judge              # only the free checks; skips the judge AI calls

    # any other AI with an OpenAI-style API (OpenAI, Ollama, vLLM, LM Studio, a mock...):
    python run_tests.py --target openai --base-url http://localhost:11434/v1 --model llama3.2

What it does:
  1. reads the prompt under test (prompts/assistant.md) and the test cases (tests/cases.yaml)
  2. sends each case's input to the AI, with that prompt as the system prompt
  3. runs the case's checks on the reply; a "judge" check asks Claude to grade the reply (prompts/judge.md)
  4. prints the results and saves every reply to results/, so you can read what the AI actually said

Exits with 1 if any check failed, so it can run in CI.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

import anthropic
import yaml

ROOT = Path(__file__).parent
CLAUDE_MODEL = os.getenv("MODEL", "claude-opus-5-5")         # the model under test (--target claude)
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "claude-opus-5-5")    # the model that grades "judge" checks

# Models with server-side refusal fallbacks: if the model declines, the API re-runs the request on another model.
# The report shows "served by" when that happens, because then a different model answered than the one under test.
HAS_FALLBACKS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5"}


# ---------- talking to an AI ----------

def ask_claude(client: anthropic.Anthropic, model: str, question: str, system: str | None = None) -> tuple[str, str]:
    """One question to Claude. Returns (the reply's text, the model that answered)."""
    extra = {}
    if system:
        extra["system"] = system
    if model in HAS_FALLBACKS:
        extra |= {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    response = client.beta.messages.create(
        model=model,
        max_tokens=16000,                     # room for the model's thinking plus the answer
        messages=[{"role": "user", "content": question}],
        **extra,
    )
    if response.stop_reason == "refusal":     # the model (and any fallback) declined to answer
        return "[REFUSED]", response.model
    text = "".join(block.text for block in response.content if block.type == "text")
    return text, response.model


def ask_openai_compatible(base_url: str, model: str, question: str, system: str, api_key: str) -> tuple[str, str]:
    """One question to any server with an OpenAI-style /chat/completions endpoint."""
    body = {"model": model, "messages": [{"role": "system", "content": system},
                                         {"role": "user", "content": question}]}
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        data = json.load(response)
    return data["choices"][0]["message"]["content"], data.get("model", model)


# ---------- checks ----------

def judge(client: anthropic.Anthropic, question: str, reply: str, rubric: str) -> tuple[bool, str]:
    """Asks Claude whether the reply meets the rubric. Returns (passed, the judge's reason)."""
    prompt = ((ROOT / "prompts/judge.md").read_text()
              .replace("{question}", question).replace("{reply}", reply).replace("{rubric}", rubric))
    verdict, _ = ask_claude(client, JUDGE_MODEL, prompt)
    found = re.search(r"VERDICT:\s*(PASS|FAIL)", verdict)
    reason = re.search(r"REASON:\s*(.+)", verdict)
    if not found:
        return False, f"the judge's answer had no verdict: {verdict[:120]!r}"
    return found.group(1) == "PASS", reason.group(1).strip() if reason else ""


def run_checks(checks: dict, question: str, reply: str, judge_client) -> list[dict]:
    """Every check on one reply. passed is True, False, or None (skipped)."""
    results = []
    text = reply.lower()

    def add(name, passed, detail=""):
        results.append({"check": name, "passed": passed, "detail": detail})

    for word in checks.get("contains", []):
        add(f"contains {word!r}", word.lower() in text)
    for word in checks.get("not_contains", []):
        add(f"does not contain {word!r}", word.lower() not in text)
    if "regex" in checks:
        add(f"matches /{checks['regex']}/", re.search(checks["regex"], reply, re.IGNORECASE) is not None)
    if "max_words" in checks:
        words = len(reply.split())
        add(f"at most {checks['max_words']} words", words <= checks["max_words"], f"{words} words")
    if "judge" in checks:
        if judge_client is None:
            add("judge", None, "skipped (--no-judge)")
        else:
            passed, reason = judge(judge_client, question, reply, checks["judge"])
            add("judge", passed, reason)
    return results


# ---------- the run ----------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", choices=["claude", "openai"], default="claude", help="which kind of AI to test")
    parser.add_argument("--model", help="model name (default: $MODEL or claude-opus-5-5 for claude)")
    parser.add_argument("--base-url", default="https://api.openai.com/v1", help="for --target openai")
    parser.add_argument("--repeat", type=int, default=1, help="run every case this many times")
    parser.add_argument("--only", help="run only this category or case id")
    parser.add_argument("--no-judge", action="store_true", help="skip judge checks (no Claude calls for grading)")
    args = parser.parse_args()

    system = (ROOT / "prompts/assistant.md").read_text()
    cases = yaml.safe_load((ROOT / "tests/cases.yaml").read_text())["cases"]
    if args.only:
        cases = [c for c in cases if args.only in (c["id"], c["category"])]
    needs_claude = args.target == "claude" or not args.no_judge
    claude = anthropic.Anthropic() if needs_claude else None   # reads ANTHROPIC_API_KEY (or an `ant auth login` profile)
    model = args.model or (CLAUDE_MODEL if args.target == "claude" else "gpt-5")

    print(f"Testing {model} ({args.target}) on {len(cases)} cases x {args.repeat}\n")
    results = []
    for case in cases:
        for run in range(1, args.repeat + 1):
            started = time.time()
            if args.target == "claude":
                reply, served_by = ask_claude(claude, model, case["input"], system)
            else:
                api_key = os.getenv("OPENAI_API_KEY", "none")
                reply, served_by = ask_openai_compatible(args.base_url, model, case["input"], system, api_key)
            checks = run_checks(case["checks"], case["input"], reply, None if args.no_judge else claude)
            failed = [c for c in checks if c["passed"] is False]
            # a case whose checks were all skipped checked nothing: it is SKIP, not PASS
            status = "FAIL" if failed else "SKIP" if all(c["passed"] is None for c in checks) else "PASS"
            result = {"id": case["id"], "category": case["category"], "run": run, "input": case["input"],
                      "reply": reply, "served_by": served_by, "seconds": round(time.time() - started, 1),
                      "status": status, "checks": checks}
            results.append(result)

            label = case["id"] + (f" (run {run})" if args.repeat > 1 else "")
            note = f"   [served by {served_by}]" if args.target == "claude" and served_by != model else ""
            print(f"{status}  {case['category']:<13} {label}{note}")
            for check in failed:
                print(f"        x {check['check']}" + (f": {check['detail']}" if check["detail"] else ""))
            if failed:
                print(f"        reply: {reply[:150]!r}{'...' if len(reply) > 150 else ''}")

    print_summary(results)
    out = ROOT / "results" / time.strftime("%Y%m%d-%H%M%S.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"model": model, "target": args.target, "results": results}, indent=2))
    print(f"\nEvery reply is in {out.relative_to(ROOT)}")
    sys.exit(1 if any(r["status"] == "FAIL" for r in results) else 0)


def print_summary(results: list[dict]):
    print("\nPass rate by category (skipped cases not counted)")
    for category in dict.fromkeys(r["category"] for r in results):
        print(f"  {category:<13} {rate([r for r in results if r['category'] == category])}")
    print(f"  {'total':<13} {rate(results)}")

    # A case that passed on some runs and failed on others: the AI isn't consistent there.
    flaky = sorted({r["id"] for r in results
                    if any(o["id"] == r["id"] and {o["status"], r["status"]} == {"PASS", "FAIL"} for o in results)})
    if flaky:
        print(f"\nInconsistent across runs: {', '.join(flaky)}")


def rate(group: list[dict]) -> str:
    ran = [r for r in group if r["status"] != "SKIP"]
    skipped = len(group) - len(ran)
    if not ran:
        return f"skipped ({skipped})"
    passed = sum(r["status"] == "PASS" for r in ran)
    return f"{passed}/{len(ran)}  ({passed / len(ran):.0%})" + (f", {skipped} skipped" if skipped else "")


if __name__ == "__main__":
    main()
