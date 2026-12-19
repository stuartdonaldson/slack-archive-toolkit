"""Regional newsletter command (docs/DESIGN-newsletter.md section 2.3).

`main(argv) -> int` wires config + digests (newsletter_logic) to one LLM call (llmcall) and writes the outputs
atomically. `register(groups)` adds `newsletter build` to the slackbackup CLI. Model ids, prices, keys and the
estimate/summary report lines all come from llmcall (registry: config/llm-models.json).
Exit codes: 0 written, 1 failure, 2 output rejected by the link or personal-details check.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

from llmcall import (LlmError, call_text, chars_per_token, estimate, format_models, load_key_file, load_registry,
                     model_for, resolve_spec)
from slackbackup import newsletter_logic as nl
from slackbackup.export_logic import atomic_write_text, expand_job_path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "newsletter-regions.json"
LLM_ENV = "SLACKBACKUP_LLM"


def _add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--region", help="region key from the config (e.g. kirkland); required unless --list-models")
    p.add_argument("--llm", help="provider:model or a registry id/alias (see --list-models), e.g. "
                                 "anthropic:claude-sonnet-5-5, gpt6.1-terra, gemini-neon, fake:echo")
    p.add_argument("--list-models", action="store_true",
                   help="print the model registry (prices, flags, key set/missing) and exit")
    p.add_argument("--tag", help="suffix for output names (newsletter-<region>-<date>.<tag>.md); "
                                 "'model' = the model slug, for per-model comparisons")
    p.add_argument("--days", type=int, help="window length (default: config window_days)")
    p.add_argument("--to", help="window end YYYY-MM-DD (default: date of the newest post)")
    p.add_argument("--effort", choices=nl.EFFORTS,
                   help="models flagged 'effort' in the registry only; ignored otherwise (default: config llm.effort)")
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
    p.set_defaults(handler=lambda args: _run(args))


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9.]+", "-", text).strip("-.")[:60] or "x"


def _write_report(path: Path, report: dict, exit_code: int) -> None:
    report["exit_code"] = exit_code
    atomic_write_text(path, json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _effective_budget(requested: int, model, max_output: int) -> tuple[int, str]:
    """Input budget the call can actually take: min(requested, 80% of the registry context window, window minus
    max_output_tokens). Returns (budget, note); note is '' unless the window lowered it (or no window known)."""
    ctx = model.context if model else None
    if not ctx:
        return requested, ""
    cap = min(int(ctx * 0.8), ctx - max_output)
    if cap >= requested:
        return requested, ""
    return cap, f"budget capped to {cap:,} tokens by {model.id} context window {ctx:,} (requested {requested:,})"


def _run(args: argparse.Namespace) -> int:
    """Any write failure (unwritable --out-dir, disk full) is exit 1 with a message, not a traceback."""
    if args.list_models:
        load_key_file()
        print(format_models(load_registry()))
        return 0
    if not args.region:
        print("newsletter: --region is required", file=sys.stderr)
        return 1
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
        package, report, redacted = nl.build_package(ds, cfg, args.region)
        spec = resolve_spec(args.llm, LLM_ENV, cfg["llm"]["default"])
        model = model_for(spec)                          # ValueError on a model the registry lacks
        cpt = chars_per_token(spec)
        requested = args.budget_tokens or cfg["budget_tokens"]
        budget, cap_note = _effective_budget(requested, model, cfg["max_output_tokens"])
        if cap_note:
            err(f"newsletter: {cap_note}")
        try:
            package, trimmed = nl.fit_budget(package, system, budget, cpt)
        except nl.BudgetError as e:
            raise nl.BudgetError(f"{e}" + (f" ({cap_note}; pick a larger-context model)" if cap_note else "")) from e
        est = nl.estimate_tokens(nl.render_user_turn(package), system, chars_per_token=cpt)
        cost = estimate(spec, est, cfg["max_output_tokens"])
    except (nl.NewsletterError, OSError, ValueError) as e:
        err(f"newsletter: {e}")
        return 1

    label = package["region"]["label"]
    tag = _slug(spec.model) if args.tag == "model" else _slug(args.tag) if args.tag else ""
    base = f"newsletter-{args.region}-{ds.window_to.isoformat()}" + (f".{tag}" if tag else "")
    md = out_dir / f"{base}.md"
    print(cost["line"], file=sys.stderr)
    report.update({"region": args.region, "window": package["window"], "llm": f"{spec.provider}:{spec.model}",
                   "estimate": {k: v for k, v in cost.items() if k != "line"},
                   "trimmed": trimmed, "estimate_input_tokens": est, "budget_tokens": budget,
                   "budget_requested": requested, "chars_per_token": cpt,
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
    try:
        result = call_text(spec, system=system, user=nl.render_user_turn(package), purpose="newsletter",
                           max_output_tokens=cfg["max_output_tokens"], effort=effort,
                           log_path=out_dir / "llm-calls.jsonl", est_input_tokens=est)
    except LlmError as e:
        err(f"newsletter: {e}")
        return 1
    print(result.summary["line"], file=sys.stderr)
    report["call"] = {k: v for k, v in result.summary.items() if k not in ("line", "record")}
    report["actual_input_tokens"] = result.input_tokens
    report["actual_output_tokens"] = result.output_tokens
    rpt = out_dir / f"{base}.report.json"
    if result.truncated:
        atomic_write_text(out_dir / f"{base}.partial.md", result.text)
        _write_report(rpt, report, 1)
        err(f"newsletter: reply truncated at max_output_tokens; kept {base}.partial.md")
        return 1

    text, allowed = result.text, nl.allowed_urls(package)
    findings = nl.validate_output(text, allowed, redacted)
    code, target = 0, md
    if findings and args.allow_link_strip:
        text, residual = nl.strip_links(text, allowed, redacted)
        report["validation"] = findings
        if residual:
            findings, code, target = residual, 2, out_dir / f"{base}.rejected.md"
    elif findings:
        code, target = 2, out_dir / f"{base}.rejected.md"
    if code == 2:
        report["validation"] = findings
    if findings:
        for f in findings:
            err(f"newsletter: output check: {f['kind']} {f['value']}")
    report["structure_warnings"] = nl.check_structure(text, label)
    for w in report["structure_warnings"]:
        err(f"newsletter: warning: {w}")
    atomic_write_text(target, text)
    _write_report(rpt, report, code)
    print(f"wrote {target}" + (" (REJECTED: unknown links or personal details)" if code == 2 else ""))
    return code


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="newsletter", description="Generate a regional F3 newsletter from the digests.")
    _add_args(p)
    return _run(p.parse_args(argv))
