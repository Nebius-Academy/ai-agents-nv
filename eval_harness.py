"""Evaluation harness for the deep-research pipeline demo notebook.

Everything mechanical lives here so the teaching notebook only shows:
  - Data (GOLD_SOURCES, GOLD_FACTS)
  - Prompts (the task prompt and the judge prompts)
  - Top-level calls (set_config, run_deep_research, grade_saved_run,
    print_config_comparison)

Typical usage in the notebook:

    from eval_harness import (
        set_config, run_deep_research, grade_saved_run,
        print_config_comparison,
    )

    set_config("baseline", lead=SUPER, worker=NANO, judge=NANO)
    run_dir = run_deep_research(TASK_PROMPT)
    scores  = grade_saved_run(run_dir, GOLD_SOURCES, GOLD_FACTS)
    ...
    print_config_comparison()

`grade_saved_run` grades retrieval and recommendation from `run_dir`'s
saved artifacts. Only the judge LLM is called; the agent is not
re-invoked.

Requires NEBIUS_API_KEY in the environment before import (the pricing
lookup runs at import time). TAVILY_API_KEY is needed only when the
agent actually runs.
"""

import importlib
import json
import os
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
from openai import APITimeoutError
from pydantic import BaseModel, Field
from tqdm import tqdm

from deepagents.backends import FilesystemBackend
from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_nebius import ChatNebius


# =============================================================================
# Pricing & cost tracking
# =============================================================================
_r = httpx.get(
    "https://api.studio.nebius.com/v1/models?verbose=true",
    headers={"Authorization": f"Bearer {os.environ['NEBIUS_API_KEY']}"},
    timeout=30,
)
_r.raise_for_status()
NEBIUS_PRICING = {m["id"]: m["pricing"] for m in _r.json()["data"]}
print(f"Fetched pricing for {len(NEBIUS_PRICING)} Nebius models")

TAVILY_PRICE_PER_CREDIT = 0.008


def total_cost(callback, tavily_searches=0):
    """Return (nebius_cost, tavily_cost) in USD from a UsageMetadataCallbackHandler."""
    nebius = 0.0
    for model_id, um in callback.usage_metadata.items():
        p = NEBIUS_PRICING.get(model_id)
        if p is None:
            print(f"  (no pricing for {model_id})")
            continue
        nebius += um["input_tokens"]  * float(p["prompt"])
        nebius += um["output_tokens"] * float(p["completion"])
    tavily = tavily_searches * TAVILY_PRICE_PER_CREDIT
    return nebius, tavily


STAGE_COST = {}


# =============================================================================
# Running the deep-research agent
# =============================================================================
RUNS_DIR = Path("runs")
RUNS_DIR.mkdir(exist_ok=True)


def run_agent_on(prompt, name, callbacks=None):
    """Run the deep-research agent on a prompt. Returns a pathlib.Path.

    Deferred import of `build_agent` so `set_config`'s reload of the `agents`
    module takes effect for subsequent calls.
    """
    from agents import build_agent
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    import tools

    # Tavily occasionally drops a connection mid-run; without retries that
    # ends a worker's turn with an error instead of results.
    tools.tavily_client.session.mount("https://", HTTPAdapter(max_retries=Retry(
        total=3, backoff_factor=2, status_forcelist=[502, 503, 504],
        allowed_methods=frozenset(["GET", "POST"]),
    )))

    run_id = f"{name}-{uuid.uuid4().hex[:8]}"
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True)

    backend = FilesystemBackend(root_dir=str(run_dir), virtual_mode=True)
    agent = build_agent(backend)
    config = {"configurable": {"thread_id": run_id}, "callbacks": callbacks or []}

    os.environ["AGENT_TRACE_DIR"] = str(run_dir)
    try:
        try:
            result = agent.invoke(
                {"messages": [{"role": "user", "content": prompt}]},
                config=config,
            )
        except APITimeoutError:
            result = agent.invoke(None, config=config)
    finally:
        os.environ.pop("AGENT_TRACE_DIR", None)

    (run_dir / "messages.json").write_text(
        json.dumps([m.model_dump() for m in result["messages"]], indent=2, default=str),
        encoding="utf-8",
    )
    final = result["messages"][-1].content
    if not isinstance(final, str):
        final = str(final)
    (run_dir / "final_answer.md").write_text(final, encoding="utf-8")
    return run_dir


# =============================================================================
# Locating a run's artifacts
# =============================================================================
def find_artifacts(run_dir):
    """Locate plan.md, notes.md and the findings files anywhere under run_dir.

    The agent chooses its own paths and does not always write where the
    prompts suggest: we have seen `/mnt/data/plan.md`, `/tmp/findings/x.md`
    and `/home/user/findings/x.md`. Looking only at the run root would hide
    those files from the judge, so we search the whole tree.
    """
    run_dir = Path(run_dir)

    def first(name):
        hits = sorted(p for p in run_dir.rglob(name) if p.is_file())
        return hits[0] if hits else None

    findings_dirs = sorted(p for p in run_dir.rglob("findings") if p.is_dir())
    findings = sorted(f for d in findings_dirs for f in d.glob("*.md"))
    return {
        "plan":     first("plan.md"),
        "notes":    first("notes.md"),
        "findings": findings,
        "final":    run_dir / "final_answer.md",
    }


def load_findings(run_dir, cap=600_000):
    """The text the judge sees as 'retrieved findings': plan, notes, findings."""
    art = find_artifacts(run_dir)
    parts = []
    for key in ("plan", "notes"):
        if art[key]:
            parts.append(f"--- {art[key].name} ---\n{art[key].read_text(encoding='utf-8')}")
    for f in art["findings"]:
        parts.append(f"--- findings/{f.name} ---\n{f.read_text(encoding='utf-8')}")
    return "\n\n".join(parts)[:cap]


def load_report(run_dir):
    return (Path(run_dir) / "final_answer.md").read_text(encoding="utf-8")


# =============================================================================
# Grading: retrieval (programmatic, no LLM)
# =============================================================================
# A citation is either a full URL or a bare "domain/path" without a scheme.
_URL_RE = re.compile(
    r"https?://[^\s\)\]>\"'`,;]+"
    r"|(?<![\w@/.])[a-z0-9][a-z0-9.-]*\.(?:com|org|net|ai|io|dev|co|studio|app|edu|gov)"
    r"(?:/[^\s\)\]>\"'`,;]*)?",
    re.I,
)


def _normalise_url(u):
    u = u.strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    return u.split("#")[0].rstrip("/").rstrip(".")


def _host(norm_url):
    return norm_url.split("/")[0].split(":")[0]


def _on_domain(norm_url, roots):
    h = _host(norm_url)
    return any(h == r or h.endswith("." + r) for r in roots)


def _search_result_urls(run_dir):
    trace = Path(run_dir) / "tool_calls.jsonl"
    calls = ([json.loads(l) for l in trace.read_text(encoding="utf-8").splitlines() if l.strip()]
             if trace.exists() else [])
    searches = [c for c in calls if c["tool"] == "internet_search"]
    urls = [r["url"] for c in searches
            for r in ((c.get("response") or {}).get("results") or []) if r.get("url")]
    urls += [c["args"]["url"] for c in calls if c["tool"] == "read_page" and c.get("ok")]
    return searches, {_normalise_url(u) for u in urls}


def grade_retrieval(run_dir, gold):
    """Coverage: which gold competitors the researchers actually reached.

    A competitor counts as covered when a findings file cites a URL on one of
    its domains AND that URL came back from a search during this run. The
    second condition matters: a worker whose searches fail can still write a
    findings file out of what the model remembers from its training data,
    complete with plausible URLs, and a citation that never appeared in any
    search result is not evidence of research.
    """
    searches, retrieved = _search_result_urls(run_dir)
    retrieved_hosts = {_host(u) for u in retrieved}

    art = find_artifacts(run_dir)
    research_files = [f for f in art["findings"] if "scout" not in f.name.lower()]

    verified, cited_total = set(), 0
    for f in research_files:
        cited = {_normalise_url(u) for u in _URL_RE.findall(f.read_text(encoding="utf-8"))}
        cited_total += len(cited)
        for u in cited:
            # A bare domain with no path is verified if any result had that host.
            if u in retrieved or ("/" not in u and _host(u) in retrieved_hosts):
                verified.add(u)

    per_competitor = {comp: any(_on_domain(u, info["domains"]) for u in verified)
                      for comp, info in gold.items()}
    hits = sum(per_competitor.values())
    total = len(per_competitor)
    return {
        "tool_calls_valid":    len(searches) > 0,
        "num_search_calls":    len(searches),
        "num_findings_files":  len(research_files),
        "citations":           cited_total,
        "citations_verified":  len(verified),
        "coverage":            hits / total if total else 0.0,
        "hits":                hits,
        "total":               total,
        "per_competitor":      per_competitor,
    }


# =============================================================================
# Grading: recommendation (LLM judge, rubric + fact recall)
# =============================================================================
class RubricAnswer(BaseModel):
    top_3_names: list[str] = Field(
        description="The products the report presents as its recommended top-3 picks. "
                    "Empty if the report never commits to a set of picks."
    )
    top_3_why: str
    evidence_corresponds_to_retrieved: bool = Field(
        description="True if every factual claim in the report is supported by the retrieved findings."
    )
    evidence_why: str
    recommendation_grounded: bool = Field(
        description="True if each recommended pick has its own documentation in the retrieved findings."
    )
    grounded_why: str


class InScope(BaseModel):
    in_scope: bool = Field(
        description="True if the report analyses this competitor: its own section, a row in a "
                    "comparison table, or one of the top-3 picks. False if it is only mentioned in passing."
    )
    why: str


class Contains(BaseModel):
    contains: bool = Field(
        description="True only if the report states a claim equivalent to the reference fact, "
                    "with the same numbers and names."
    )
    why: str


RUBRIC_PROMPT = """You are grading the final report of a deep-research agent.

Two inputs:
  1. RETRIEVED FINDINGS -- what the pipeline gathered before synthesis.
  2. FINAL REPORT.

Answer each rubric item YES or NO. YES only if clearly yes; ambiguous or
partial cases are NO.

Rubric:
- top_3_names: list the products the report presents as its recommended
  top-3 picks, as named in headings, a numbered list, a table of picks, or an
  explicit statement. Products mentioned only as alternatives, in a comparison,
  or in an "uncertainty" section are not picks. Return an empty list if the
  report never settles on a choice.
- evidence_corresponds_to_retrieved: for every factual claim in the
  report, does supporting evidence appear in the retrieved findings? NO
  if the synthesis stage hallucinated content the pipeline never
  retrieved.
- recommendation_grounded: does each of the 3 tool/product picks appear in the
  retrieved findings? YES if all three named competitor tools are present
  in the findings; NO if any is absent OR if there are no picks.

--- RETRIEVED FINDINGS ---
{findings}
--- FINAL REPORT ---
{report}
"""

IN_SCOPE_PROMPT = """Does the report below actually analyse {competitor}?

in_scope is True if {competitor} has its own section, its own row in a
comparison table, or is one of the report's top-3 picks. It is False if
{competitor} is only mentioned in passing, e.g. in a list of alternatives or in
a sentence about what was not researched.

--- REPORT ---
{report}
"""

CONTAINS_PROMPT = """Reference fact ({competitor}, {dimension}): {claim}

Does the report below substantively state a claim equivalent to the reference
fact, with the same numbers and names? A different number, a vaguer range, or a
different product tier does not count.

--- REPORT ---
{report}
"""


def make_judge(model, callbacks=()):
    """Return ask(schema, prompt) -> parsed schema instance, or None.

    The answer is requested as a forced tool call. `with_structured_output`
    would also send `parallel_tool_calls=False`, which Token Factory rejects
    for Nemotron Super; the plain tool call works on every model we use.

    None means the model returned no tool call. Reasoning models sometimes
    think until the output budget is gone and never write the answer. We do
    not retry: the caller reports it as "no answer", which is a verdict the
    reader should see, not a NO in disguise.
    """
    llm = ChatNebius(model=model, temperature=0.0, timeout=180)
    bound = {}

    def ask(schema, prompt):
        if schema not in bound:
            bound[schema] = llm.bind_tools([schema], tool_choice=schema.__name__)
        r = bound[schema].invoke(prompt, config={"callbacks": list(callbacks)})
        if not r.tool_calls:
            return None
        try:
            return schema.model_validate(r.tool_calls[0]["args"])
        except Exception:
            return None
    return ask


def judge_rubric(findings, report, judge_model, rubric_prompt=RUBRIC_PROMPT, callbacks=()):
    """One rubric call on given texts. Returns a RubricAnswer or None."""
    ask = make_judge(judge_model, callbacks)
    return ask(RubricAnswer, rubric_prompt.format(findings=findings, report=report))


def grade_synthesis(run_dir, gold_facts, cb, judge_model=None,
                    rubric_prompt=RUBRIC_PROMPT, in_scope_prompt=IN_SCOPE_PROMPT,
                    contains_prompt=CONTAINS_PROMPT):
    """Rubric + fact-recall grading of the recommendation report."""
    judge_model = judge_model or os.environ["JUDGE_MODEL"]
    report = load_report(run_dir)
    findings = load_findings(run_dir)
    ask = make_judge(judge_model, [cb])

    # --- rubric -----------------------------------------------------------
    # If there is nothing to compare the report against, the two evidence
    # items cannot be graded. We say so instead of asking the judge: a judge
    # given "(no findings)" has been seen to answer YES anyway, because the
    # report looked well cited. An empty report is not gradable either.
    keys = ("top_3_given", "evidence_corresponds_to_retrieved", "recommendation_grounded")
    if not report.strip():
        rubric_scores  = {k: "not gradable" for k in keys}
        rubric_reasons = {k: "the final report is empty" for k in keys}
        top_3_names = []
    elif not findings.strip():
        rubric_scores  = {k: "not gradable" for k in keys}
        rubric_reasons = {k: "no plan, notes or findings files found anywhere under the run folder" for k in keys}
        top_3_names = []
    else:
        rub = ask(RubricAnswer, rubric_prompt.format(findings=findings, report=report))
        if rub is None:
            rubric_scores  = {k: "no answer" for k in keys}
            rubric_reasons = {k: "the judge returned no answer" for k in keys}
            top_3_names = []
        else:
            top_3_names = [n.strip() for n in rub.top_3_names if n.strip()]
            rubric_scores = {
                "top_3_given":                        len(top_3_names) == 3,
                "evidence_corresponds_to_retrieved":  rub.evidence_corresponds_to_retrieved,
                "recommendation_grounded":            rub.recommendation_grounded,
            }
            rubric_reasons = {
                "top_3_given":                        f"picks: {top_3_names}. {rub.top_3_why}",
                "evidence_corresponds_to_retrieved":  rub.evidence_why,
                "recommendation_grounded":            rub.grounded_why,
            }

    # --- fact recall ------------------------------------------------------
    # "Is this competitor analysed?" depends on the competitor, not on the
    # fact, so it is asked once per competitor and reused for all its facts.
    competitors = sorted({gf["competitor"] for gf in gold_facts})
    in_scope, no_answer = {}, 0
    if report.strip():
        for comp in tqdm(competitors, desc="in-scope"):
            j = ask(InScope, in_scope_prompt.format(competitor=comp, report=report))
            if j is None:
                no_answer += 1
            in_scope[comp] = bool(j and j.in_scope)
    else:
        in_scope = {comp: False for comp in competitors}

    scoped = [gf for gf in gold_facts if in_scope[gf["competitor"]]]
    per_fact = []
    for gf in tqdm(scoped, desc="fact-recall"):
        j = ask(Contains, contains_prompt.format(**gf, report=report))
        if j is None:
            no_answer += 1
        per_fact.append({**gf, "contains": bool(j and j.contains),
                         "why": "no answer" if j is None else j.why})
    hits = sum(pf["contains"] for pf in per_fact)

    return {
        "judge":           judge_model,
        "rubric_scores":   rubric_scores,
        "rubric_reasons":  rubric_reasons,
        "top_3_names":     top_3_names,
        "in_scope":        in_scope,
        "per_fact":        per_fact,
        "facts_hit":       hits,
        "facts_in_scope":  len(scoped),
        "facts_total":     len(gold_facts),
        "fact_recall":     hits / len(scoped) if scoped else 0.0,
        "judge_no_answer": no_answer,
    }


# =============================================================================
# Multi-config runner
# =============================================================================
# Model-name constants (GEMMA, NANO, LIGHTNING, SUPER) live in the notebook,
# not here -- they're part of what students read and choose from.

CURRENT_CONFIG = None


def set_config(name, lead, worker, judge, improved=False):
    """Swap the model roster and reload the deep-agent modules.

    improved=True switches on the fixes to the agent: today's date in the
    prompts, a tool for reading web pages, and required source URLs.
    """
    global CURRENT_CONFIG
    os.environ["LEAD_MODEL"]   = lead
    os.environ["WORKER_MODEL"] = worker
    os.environ["JUDGE_MODEL"]  = judge
    os.environ["AGENT_IMPROVED"] = "1" if improved else "0"
    import models, prompts, agents
    importlib.reload(models); importlib.reload(prompts); importlib.reload(agents)
    CURRENT_CONFIG = name
    print(f"Config '{name}':  LEAD={lead}  |  WORKER={worker}  |  JUDGE={judge}"
          + ("  |  improved agent" if improved else ""))


def _record_cost(stage, cost):
    STAGE_COST[(CURRENT_CONFIG, stage)] = cost
    print(f"  {stage}: ${cost:.4f}")


def run_deep_research(prompt):
    """Run the deep-research agent ONCE on `prompt` under the current config.
    Returns run_dir. Grading happens separately from the saved artifacts."""
    assert CURRENT_CONFIG, "call set_config(...) first"
    cb = UsageMetadataCallbackHandler()
    run_dir = run_agent_on(prompt, f"deep-{CURRENT_CONFIG}", callbacks=[cb])
    trace_path = run_dir / "tool_calls.jsonl"
    n_searches = sum(1 for l in (trace_path.read_text(encoding="utf-8").splitlines() if trace_path.exists() else [])
                     if l.strip() and json.loads(l)["tool"] == "internet_search")
    n_pages = sum(1 for l in (trace_path.read_text(encoding="utf-8").splitlines() if trace_path.exists() else [])
                  if l.strip() and json.loads(l)["tool"] == "read_page" and json.loads(l).get("ok"))
    nebius, tavily_cost = total_cost(cb, tavily_searches=n_searches + n_pages / 5)
    print(f"\nRun folder: {run_dir}")
    print(f"  searches: {n_searches}   pages read: {n_pages}")
    _record_cost("deep_research", nebius + tavily_cost)
    return run_dir


def _fmt_verdict(v):
    return {True: "YES", False: " NO"}.get(v, str(v))


def _save_grades(run_dir, ret, rec):
    """Write the grades next to the run they belong to, as grades.md."""
    lines = [f"# Grades", "", f"Judge: `{rec['judge']}`", "", "## Retrieval", "",
             f"- searches: {ret['num_search_calls']}",
             f"- findings files: {ret['num_findings_files']}",
             f"- coverage: {100*ret['coverage']:.0f}% ({ret['hits']}/{ret['total']})", ""]
    lines += [f"  - {c}: {'found' if hit else 'missed'}" for c, hit in ret["per_competitor"].items()]
    lines += ["", "## Rubric", ""]
    for k, v in rec["rubric_scores"].items():
        lines += [f"- **{_fmt_verdict(v).strip()}** `{k}`: {rec['rubric_reasons'][k]}"]
    lines += ["", "## Facts", "",
              f"{rec['facts_hit']} of the {rec['facts_in_scope']} gold facts about the tools "
              f"the report analyses are in the report.", ""]
    if rec["per_fact"]:
        lines += ["| in the report? | tool | fact | judge's explanation |", "|---|---|---|---|"]
        for pf in rec["per_fact"]:
            why = " ".join(str(pf["why"]).split()).replace("|", "\\|")
            lines += [f"| {'yes' if pf['contains'] else 'no'} | {pf['competitor']} | {pf['claim']} | {why} |"]
    path = Path(run_dir) / "grades.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  grades saved to {path}")


def grade_saved_run(run_dir, gold_sources, gold_facts, judge=None, **prompts):
    """Grade retrieval and recommendation from the saved artifacts of a single
    deep-research run. Only the judge LLM is called; the agent is not
    re-invoked.

    `judge` overrides the config's judge model; `prompts` may carry
    rubric_prompt, in_scope_prompt and contains_prompt.
    """
    assert CURRENT_CONFIG, "call set_config(...) first"
    run_dir = Path(run_dir)

    ret = grade_retrieval(run_dir, gold_sources)
    print(f"\n--- Retrieval ---")
    print(f"  tool_calls_valid: {ret['tool_calls_valid']}   num_search_calls: {ret['num_search_calls']}"
          f"   findings files: {ret['num_findings_files']}"
          f"   citations verified: {ret['citations_verified']}/{ret['citations']}")
    print(f"  coverage:         {100*ret['coverage']:.0f}%   ({ret['hits']}/{ret['total']})")
    for comp, hit in ret["per_competitor"].items():
        print(f"    {comp:20s}  {'found' if hit else 'MISSED'}")

    cb = UsageMetadataCallbackHandler()
    rec = grade_synthesis(run_dir, gold_facts, cb, judge_model=judge, **prompts)
    nebius, _ = total_cost(cb)
    print(f"\n--- Recommendation (judge: {rec['judge']}) ---")
    print("  Rubric:")
    for k, v in rec["rubric_scores"].items():
        print(f"    {_fmt_verdict(v)}  {k}: {rec['rubric_reasons'][k][:110]}")
    print(f"  In scope: {[c for c, v in rec['in_scope'].items() if v]}")
    print(f"  Fact recall: {rec['facts_hit']} of {rec['facts_in_scope']} in-scope facts"
          f" ({rec['facts_total']} total)   {100*rec['fact_recall']:.0f}%")
    if rec["judge_no_answer"]:
        print(f"  judge gave no answer on {rec['judge_no_answer']} call(s)")
    _record_cost("evaluation", nebius)
    _save_grades(run_dir, ret, rec)

    return {"retrieval": ret, "recommendation": rec}


def print_config_comparison():
    """Side-by-side per-config totals from STAGE_COST."""
    entries = {k: v for k, v in STAGE_COST.items() if isinstance(k, tuple) and len(k) == 2}
    if not entries:
        print("(no per-config entries yet -- call set_config + stage helpers first)")
        return
    configs = sorted({c for c, _ in entries})
    stages  = sorted({s for _, s in entries})
    w = max(20, max(len(c) for c in configs) + 2)
    print(f"  {'stage':<28}  " + "  ".join(f"{c:>{w}}" for c in configs))
    print(f"  {'-'*28}  " + "  ".join(f"{'-'*w}" for _ in configs))
    def money(v):
        return f"${v:.4f}".rjust(w)
    for stage in stages:
        row = "  ".join(money(entries.get((c, stage), 0.0)) for c in configs)
        print(f"  {stage:<28}  {row}")
    print(f"  {'-'*28}  " + "  ".join(f"{'-'*w}" for _ in configs))
    totals = "  ".join(money(sum(v for (cc, _), v in entries.items() if cc == c)) for c in configs)
    print(f"  {'TOTAL':<28}  {totals}")
