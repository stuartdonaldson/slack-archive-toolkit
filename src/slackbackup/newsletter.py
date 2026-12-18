"""Regional newsletter command (docs/DESIGN-newsletter.md section 2.3).

`main(argv) -> int` wires config + digests (newsletter_logic) to one LLM call (llmcall) and writes the outputs
atomically. `register(groups)` adds `newsletter build` to the slackbackup CLI; it is unused until W5.
Exit codes: 0 written, 1 failure, 2 output rejected by the link check.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from llmcall import LlmError, call_text, resolve_spec
from slackbackup import newsletter_logic as nl
from slackbackup.export_logic import atomic_write_text, expand_job_path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "newsletter-regions.json"
LLM_ENV = "SLACKBACKUP_LLM"
# (input, output) USD per million tokens; anthropic only, others print "unknown".
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0)}


def _add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--region", required=True, help="region key from the config (e.g. kirkland)")
    p.add_argument("--llm", help="provider:model, e.g. anthropic:claude-sonnet-5-5, openai:<model>, fake:echo")
    p.add_argument("--days", type=int, help="window length (default: config window_days)")
    p.add_argument("--to", help="window end YYYY-MM-DD (default: date of the newest post)")
    p.add_argument("--effort", choices=nl.EFFORTS, help="anthropic only (default: config llm.effort)")
    p.add_argument("--budget-tokens", type=int, help="input token budget (default: config budget_tokens)")
    p.add_argument("--exports-dir")
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    p.add_argument("--out-dir")
    p.add_argument("--dry-run", action="store_true", help="write package + system prompt + report; no LLM call")
    p.add_argument("--force", action="store_true", help="overwrite an existing newsletter for the region/date")
    p.add_argument("--allow-link-strip", action="store_true",
                   help="de-link unknown URLs and publish instead of rejecting")


def register(groups: argparse._SubParsersAction) -> None:
    group = groups.add_parser("newsletter", help="generate a regional newsletter from the digests")
    sub = group.add_subparsers(dest="command", required=True)
    p = sub.add_parser("build", help="build one regional newsletter")
    _add_args(p)
    p.set_defaults(func=lambda args: _run(args))


def _cost_line(spec, est_tokens: int, max_out: int) -> str:
    price = PRICES.get(spec.model) if spec.provider == "anthropic" else None
    cost = "unknown"
    if price:
        cost = f"${(est_tokens * price[0] + max_out * price[1]) / 1e6:.2f} worst case"
    return f"calling {spec.provider}:{spec.model}; ~{est_tokens} input tokens; cost {cost}"


def _write_report(path: Path, report: dict, exit_code: int) -> None:
    report["exit_code"] = exit_code
    atomic_write_text(path, json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _run(args: argparse.Namespace) -> int:
    """Any write failure (unwritable --out-dir, disk full) is exit 1 with a message, not a traceback."""
    try:
        return _build(args)
    except OSError as e:
        print(f"newsletter: cannot write output: {e}", file=sys.stderr)
        return 1


def _build(args: argparse.Namespace) -> int:
    err = lambda m: print(m, file=sys.stderr)  # noqa: E731
    try:
        cfg = nl.load_config(Path(args.config))
        to = date.fromisoformat(args.to) if args.to else None
        days = cfg["window_days"] if args.days is None else args.days
        if days < 1:
            raise ValueError(f"--days must be at least 1, got {days}")
        exports = expand_job_path(args.exports_dir or cfg["exports_dir"])
        out_dir = expand_job_path(args.out_dir) if args.out_dir else exports / "newsletters"
        template = nl.resolve_prompt_path(cfg, REPO_ROOT).read_text(encoding="utf-8")
        ds = nl.load_digests(exports, cfg["digest_prefix"], days, to)
        system = nl.render_system_prompt(template, cfg, args.region, ds.window_from, ds.window_to)
        package, report = nl.build_package(ds, cfg, args.region)
        budget = args.budget_tokens or cfg["budget_tokens"]
        package, trimmed = nl.fit_budget(package, system, budget)
        spec = resolve_spec(args.llm, LLM_ENV, cfg["llm"]["default"])
    except (nl.NewsletterError, OSError, ValueError) as e:
        err(f"newsletter: {e}")
        return 1

    label = package["region"]["label"]
    base = f"newsletter-{args.region}-{ds.window_to.isoformat()}"
    md = out_dir / f"{base}.md"
    est = nl.estimate_tokens(nl.package_json(package), system)
    report.update({"region": args.region, "window": package["window"], "llm": f"{spec.provider}:{spec.model}",
                   "trimmed": trimmed, "estimate_input_tokens": est, "budget_tokens": budget,
                   "bucket_counts": nl.bucket_counts(package), "validation": [], "structure_warnings": []})
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        atomic_write_text(out_dir / f"{base}.input.json", nl.package_json(package) + "\n")
        atomic_write_text(out_dir / f"{base}.system.md", system)
        _write_report(out_dir / f"{base}.report.json", report, 0)
        print(f"dry run: ~{est} input tokens (budget {budget}); wrote {base}.input.json, .system.md, .report.json")
        return 0
    if md.exists() and not args.force:
        err(f"newsletter: {md} exists; use --force to overwrite")
        return 1

    effort = args.effort or cfg["llm"]["effort"]
    print(_cost_line(spec, est, cfg["max_output_tokens"]), file=sys.stderr)
    try:
        result = call_text(spec, system=system, user=nl.render_user_turn(package), purpose="newsletter",
                           max_output_tokens=cfg["max_output_tokens"], effort=effort,
                           log_path=out_dir / "llm-calls.jsonl")
    except LlmError as e:
        err(f"newsletter: {e}")
        return 1
    report["actual_input_tokens"] = result.input_tokens
    report["actual_output_tokens"] = result.output_tokens
    rpt = out_dir / f"{base}.report.json"
    if result.truncated:
        atomic_write_text(out_dir / f"{base}.partial.md", result.text)
        _write_report(rpt, report, 1)
        err(f"newsletter: reply truncated at max_output_tokens; kept {base}.partial.md")
        return 1

    text, allowed = result.text, nl.allowed_urls(package)
    findings = nl.validate_output(text, allowed)
    code, target = 0, md
    if findings and args.allow_link_strip:
        text, residual = nl.strip_links(text, allowed)
        report["validation"] = findings
        if residual:
            findings, code, target = residual, 2, out_dir / f"{base}.rejected.md"
    elif findings:
        code, target = 2, out_dir / f"{base}.rejected.md"
    if code == 2:
        report["validation"] = findings
    if findings:
        for f in findings:
            err(f"newsletter: link check: {f['kind']} {f['value']}")
    report["structure_warnings"] = nl.check_structure(text, label)
    for w in report["structure_warnings"]:
        err(f"newsletter: warning: {w}")
    atomic_write_text(target, text)
    _write_report(rpt, report, code)
    print(f"wrote {target}" + (" (REJECTED: unknown links)" if code == 2 else ""))
    return code


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="newsletter", description="Generate a regional F3 newsletter from the digests.")
    _add_args(p)
    return _run(p.parse_args(argv))
