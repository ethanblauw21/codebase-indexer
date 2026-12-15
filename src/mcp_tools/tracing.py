"""Tracing tools (ADR-061, B-075): `trace_data_flow`, `investigate_architecture`, with the helpers only they use.

Everything shared reaches this module as `srv.<name>`, looked up when the tool runs, never
`from MCPServer import <name>`: tests replace names on `MCPServer` with monkeypatch, and a name
bound here at import would no longer see the patch. tests/test_mcp_tools_split.py enforces it.
"""
import os
import re
from hybrid_retriever import RetrievedChunk
from iterative_retriever import RetrievalSession  # noqa: F401 — named in a string annotation

import MCPServer as srv


_QUERY_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "into", "that", "this", "does", "what", "where",
    "when", "which", "how", "are", "its", "not", "off", "out", "all", "any", "each",
})
_SNIPPET_LINES = 14          # lines of code shown per evidence block
_SNIPPET_LINE_CHARS = 200    # longer lines are cut, so one minified line cannot flood it


def _query_terms(query: str) -> set[str]:
    """Lower-case words of the query, identifiers split at camelCase and underscores."""
    words = re.findall(r"[A-Za-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", query))
    return {w.lower() for w in words if len(w) >= 3 and w.lower() not in _QUERY_STOPWORDS}


def _line_score(line: str, terms: set[str]) -> int:
    low = line.lower()
    # A 5-letter stem catches "decrement" in "decremented", "writes" in "writer".
    return sum(1 for t in terms if t in low or (len(t) >= 6 and t[:5] in low))


def _focused_snippet(text: str, query: str) -> tuple[str, tuple[int, int] | None]:
    """The part of a chunk worth showing for this query, and its source line span.

    A preview of a chunk's first few hundred characters shows its header and signature,
    and the line that answers the question is usually further down. Instead: the first
    line of code (the signature), then the run of lines that mentions the most query
    terms. Tier-1 chunks record their source lines (``Lines: a-b``), so their lines are
    numbered as in the file; window chunks (tiers 2 and 3) have none, and neither does
    a class outline, whose elided bodies shift its lines; those are shown unnumbered.
    The span is the whole chunk's, for a targeted Read.
    """
    head, sep, code = text.partition("\nCode:\n")
    if not sep:
        head, code = "", text
    m = srv._CHUNK_LINES_RE.search(head)
    first = int(m.group(1)) if m and int(m.group(1)) > 0 else None
    span = (first, int(m.group(2))) if first else None

    src = code.strip("\n").split("\n")
    if span and len(src) != span[1] - span[0] + 1:
        first = None        # a class outline with elided bodies: the span holds, numbers drift
    if len(src) <= _SNIPPET_LINES:
        shown = list(range(len(src)))
    else:
        terms = _query_terms(query)
        scores = [_line_score(line, terms) for line in src]
        width = _SNIPPET_LINES - 1              # one line is kept for the signature
        best_start, best = 1, -1
        for start in range(1, len(src) - width + 1):
            total = sum(scores[start:start + width])
            if total > best:
                best_start, best = start, total
        if best <= 0:
            best_start = 1                      # no term found: show the opening lines
        shown = [0] + list(range(best_start, best_start + width))

    out: list[str] = []
    prev = -1
    for i in shown:
        if prev >= 0 and i != prev + 1:
            out.append("  ⋮")
        line = src[i].rstrip()
        if len(line) > _SNIPPET_LINE_CHARS:
            line = line[:_SNIPPET_LINE_CHARS] + " …"
        out.append(f"  {first + i:>5}  {line}" if first else f"  {line}")
        prev = i
    if shown and shown[-1] < len(src) - 1:
        out.append("  ⋮")
    return "\n".join(out), span


# ADR-053: trace_data_flow's per-language rules come from the adapters. Firestore and
# Next.js stay inline in the tool, as they were.
def _trace_layer(file_path: str, doc_text: str) -> str:
    """trace_data_flow's layer label (path tests; unchanged by ADR-053)."""
    is_client = "'use client'" in doc_text or ".tsx" in file_path.lower()
    if any(x in file_path.lower() for x in ["firebase/admin", "lib/admin"]):
        layer = "DATABASE (Admin SDK)"
    elif "firebase/functions" in file_path.lower() or "functions/src" in file_path.lower():
        layer = "CLOUD FUNCTION"
    elif is_client:
        layer = "CLIENT COMPONENT (UI)"
        if "app/" in file_path.lower() and "page.tsx" in file_path.lower() and "'use client'" not in doc_text:
            layer = "SERVER COMPONENT"
    elif any(x in file_path.lower() for x in ["lib/", "types/", "models/"]):
        layer = "CORE LOGIC / LIB"
    else:
        layer = "UTILITY"
    return layer


def _layer_tag(file_path: str, layer: str) -> str:
    """``"[LAYER] "`` for a TS/JS file, else ``""``.

    The layer path tests are Next.js/Firestore conventions, so on a Python or C# file
    they say nothing true (ADR-053 open question 1). The bucket carries the role.
    """
    from adapters import get_adapter
    from adapters.ts_adapter import _WebAdapter
    adapter = get_adapter(os.path.splitext(file_path)[1].lower())
    if adapter is not None and not isinstance(adapter, _WebAdapter):
        return ""
    return f"[{layer}] "


def _data_flow_rules(names: list[str], file_texts: dict[str, str]) -> dict[str, tuple[list, list]]:
    """``{file: (definition_patterns, producer_patterns)}`` for every file whose adapter
    has ``data_flow_rules()`` and whose text passes the rules' ``file_marker`` gate.

    ``{name}`` in a rule stands for any of ``names``.
    """
    from adapters import get_adapter
    alt = "(?:" + "|".join(re.escape(n) for n in dict.fromkeys(names)) + ")"
    compiled: dict[int, tuple[list, list, list]] = {}
    out: dict[str, tuple[list, list]] = {}
    for fp, text in file_texts.items():
        adapter = get_adapter(os.path.splitext(fp)[1].lower())
        if not hasattr(adapter, "data_flow_rules"):
            continue
        if id(adapter) not in compiled:
            r = adapter.data_flow_rules()
            compiled[id(adapter)] = (
                [re.compile(m) for m in r.get("file_marker", [])],
                [re.compile(p.replace("{name}", alt)) for p in r.get("definition", [])],
                [re.compile(p.replace("{name}", alt)) for p in r.get("producer", [])],
            )
        markers, defs, prods = compiled[id(adapter)]
        if markers and not any(m.search(text) for m in markers):
            continue
        out[fp] = (defs, prods)
    return out


def _rule_match(patterns: list, text: str):
    """The first match of any pattern in ``text``, or None."""
    for p in patterns:
        m = p.search(text)
        if m:
            return m
    return None


def _rule_entry(layer: str, file_path: str, doc: dict, match, tag: str = "") -> str:
    """A trace entry whose snippet is centred on the rule's match, not the chunk's start."""
    text = doc['text']
    start = max(0, match.start() - 40)
    snippet = text[start:start + 140].replace('\n', ' ').strip() + "..."
    return f"- {_layer_tag(file_path, layer)}{file_path}\n  [Scope]: {srv.get_clean_scope(doc)}\n{tag}  [Snippet]: {snippet}\n\n"


@srv._tool()
def trace_data_flow(target_symbol: str) -> str:
    """Trace one piece of data through the code: where it is defined, who writes it,
    who transforms it and who reads it.

    WHEN TO CALL: before changing a table, collection, type, sheet or stored property,
    to find its schema and its writers. For a PLC tag call what_writes instead: it is
    exact, this is not.

    target_symbol — the data's name as the code spells it (`chunk_summaries`, `orders`).

    Definitions and writers come from per-language rules: SQL CREATE/INSERT/UPDATE/DELETE,
    Python classes and attribute/collection writes, Firestore writes, Apps Script
    setValue(s)/appendRow/setProperty, EF Core. Rule hits are searched across the whole
    index; the other buckets come from ranked search. Exploratory: verify before acting.
    """
    if not target_symbol.strip():
        raise ValueError("trace_data_flow: target_symbol is empty; pass the data's name.")
    srv._require_built_index("trace_data_flow")
    print(f"\n[MCP] Running v11.0 trace for '{target_symbol}'...")
    query_text = f"Definition, usage, and fetching of {target_symbol} get{target_symbol} fetch{target_symbol}"
    # Shared RTR surface (ADR-023 §1) instead of raw t1+t2 FAISS: resolved
    # call-graph neighbours join the trace pool, so producers/consumers reached
    # only through the call graph are no longer invisible to the trace.
    _trace_chunks = srv._search(query_text, top_n=80)

    # PascalCase variant for type/interface definition matching (e.g. aggregatedInventory → AggregatedInventory)
    pascal_symbol = target_symbol[0].upper() + target_symbol[1:] if target_symbol else target_symbol

    # --- PRE-PASS: File-level producer detection ---
    # Per-chunk detection misses writes that land in a different chunk than the FAISS hit.
    # We aggregate full file text once and mark any file that writes to this collection.
    _db_write_re = re.compile(
        r"(\w*(?:transaction|batch|db|firestore|admin|ref|tx))\.(set|add|update)\(", re.IGNORECASE
    )
    _file_texts: dict[str, str] = {}
    for _d in srv._index().doc_store.docs.values():
        _fp = _d['file'].replace('\\', '/')
        _file_texts[_fp] = _file_texts.get(_fp, '') + _d['text'] + '\n'

    producer_files: set[str] = set()
    # Catches chained writes: db.collection('x').doc(id).set(data) where the write
    # lands on an unnamed result of a method chain, not a named Firestore variable.
    _chained_write_re = re.compile(r"\)\.(set|add|update)\(", re.IGNORECASE)
    for _fp, _full in _file_texts.items():
        if target_symbol not in _full:
            continue
        if not (_db_write_re.search(_full) or _chained_write_re.search(_full)):
            continue
        _fp_lower = _fp.lower()
        if any(x in _fp_lower for x in ["firebase/admin", "lib/admin"]):
            producer_files.add(_fp)
        elif "firebase/functions" in _fp_lower or "functions/src" in _fp_lower:
            producer_files.add(_fp)

    # ADR-053: the per-language rules of every file that mentions the name.
    _names = [target_symbol, pascal_symbol]
    _rules = _data_flow_rules(
        _names, {fp: t for fp, t in _file_texts.items() if any(n in t for n in _names)})

    seen_scopes = set()
    # Tracks files that received any bucket entry from a tier-1 chunk.
    # Tier-2/3 chunks are skipped for files already covered, preventing duplicate
    # file entries caused by the component-level "Full File" scopes tier-2 produces.
    seen_files_any_bucket: set[str] = set()
    buckets = {"DEFINITIONS": [], "PRODUCERS": [], "TRANSFORMERS": [], "CONSUMERS": []}

    for c in _trace_chunks:
        if not (target_symbol in c.text or f"get{target_symbol}" in c.text):
            continue

        file_path = c.file.replace('\\', '/')

        # Tier-2/3 chunks provide component-level context; skip them for files that
        # tier-1 already covered so we don't add redundant "Full File" scope entries.
        if c.tier != 'tier1_surgical':
            if file_path in seen_files_any_bucket:
                continue

        unique_key = f"{file_path}::{c.scope}"
        if unique_key in seen_scopes: continue
        seen_scopes.add(unique_key)

        doc_text = c.text

        # --- LAYER DETECTION ---
        layer = _trace_layer(file_path, doc_text)

        # --- FIX 3: DYNAMIC PRODUCER DETECTION ---
        # We broaden the anchors to catch 'aggRef.set' or 'customBatch.update'
        has_db_write = bool(re.search(
            r"(\w*(?:transaction|batch|db|firestore|admin|ref|tx))\.(set|add|update)\(",
            doc_text,
            re.IGNORECASE
        ))

        is_def = bool(re.search(rf"export\s+(interface|type|class)\s+({re.escape(target_symbol)}|{re.escape(pascal_symbol)})", doc_text))
        is_producer = file_path in producer_files
        # ADR-053: the file's language rules, matched in this chunk.
        rule_hit = None
        if file_path in _rules:
            _defs, _prods = _rules[file_path]
            if not is_def:
                rule_hit = _rule_match(_defs, doc_text)
                is_def = rule_hit is not None
            if not is_def and not is_producer:
                rule_hit = _rule_match(_prods, doc_text)
                is_producer = rule_hit is not None
        is_transformer = any(op in doc_text for op in [".filter(", ".map(", ".sort(", "useMemo("])

        violation_tag = ""
        if has_db_write and layer == "CLIENT COMPONENT (UI)" and target_symbol in doc_text:
            violation_tag = "  [⚠️ ARCHITECTURAL VIOLATION]: Client-side Firestore write detected.\n"

        # FIX 1 applied here (Scope Cleanup)
        clean_scope = srv.get_clean_scope({'scope': c.scope, 'text': c.text, 'file': c.file})
        snippet = doc_text[:140].replace('\n', ' ').strip() + "..."
        entry = f"- {_layer_tag(file_path, layer)}{file_path}\n  [Scope]: {clean_scope}\n{violation_tag}  [Snippet]: {snippet}\n\n"
        if rule_hit is not None:
            entry = _rule_entry(layer, file_path, {'scope': c.scope, 'text': c.text, 'file': c.file},
                                rule_hit, violation_tag)

        seen_files_any_bucket.add(file_path)

        if is_def and layer == "CORE LOGIC / LIB":
            buckets["DEFINITIONS"].insert(0, entry)
        elif is_def:
            buckets["DEFINITIONS"].append(entry)
        elif is_producer:
            buckets["PRODUCERS"].append(entry)
        elif is_transformer:
            if len(buckets["TRANSFORMERS"]) < 12:
                buckets["TRANSFORMERS"].append(entry)
        else:
            if len(buckets["CONSUMERS"]) < 15:
                buckets["CONSUMERS"].append(entry)

    # --- FIX 2: GENERALIZED DEFINITION LOOKUP ---
    if not buckets["DEFINITIONS"]:
        for _, doc in srv._index().doc_store.docs.items():
            norm_path = doc['file'].replace('\\', '/')
            # Scan all lib, types, and models folders; match both camelCase and PascalCase type names
            if any(x in norm_path for x in ["lib/", "types/", "models/"]) and \
               re.search(rf"export\s+(interface|type)\s+({re.escape(target_symbol)}|{re.escape(pascal_symbol)})", doc['text']):
                clean_scope = srv.get_clean_scope(doc)
                entry = f"- [CORE LOGIC / LIB] {doc['file']}\n  [Scope]: {clean_scope}\n  [Snippet]: {doc['text'][:140].strip()}...\n\n"
                buckets["DEFINITIONS"].append(entry)
                break

    # --- ADR-053: RULE SWEEPS over the whole index ---
    # Ranking decides only the order of the loop above. A rule hit the search missed
    # (a CREATE TABLE in a tier-2 window of a file whose tier-1 chunk was already seen,
    # a writer ranked below 80) is still a definition or a producer.
    if _rules:
        _docs = sorted(srv._index().doc_store.docs.values(), key=lambda d: d['tier'])
        if not buckets["DEFINITIONS"]:
            for doc in _docs:
                fp = doc['file'].replace('\\', '/')
                if fp not in _rules or not any(n in doc['text'] for n in _names):
                    continue
                key = f"{fp}::{doc['scope']}"
                m = _rule_match(_rules[fp][0], doc['text'])
                if m is None or key in seen_scopes:
                    continue
                seen_scopes.add(key)
                buckets["DEFINITIONS"].append(_rule_entry(_trace_layer(fp, doc['text']), fp, doc, m))
                if len(buckets["DEFINITIONS"]) >= 3:
                    break
        swept = 0
        for doc in _docs:
            if doc['tier'] != 'tier1_surgical' or swept >= 15:
                continue
            fp = doc['file'].replace('\\', '/')
            if fp not in _rules or target_symbol not in doc['text']:
                continue
            key = f"{fp}::{doc['scope']}"
            if key in seen_scopes or _rule_match(_rules[fp][0], doc['text']):
                continue
            m = _rule_match(_rules[fp][1], doc['text'])
            if m is None:
                continue
            seen_scopes.add(key)
            buckets["PRODUCERS"].append(_rule_entry(_trace_layer(fp, doc['text']), fp, doc, m))
            swept += 1

    context = f"--- DATA FLOW TRACE: {target_symbol} ---\n\n"
    for cat, items in buckets.items():
        context += f"### {cat}\n"
        context += "".join(items) if items else "  [No entries detected]\n"
        context += "\n"

    return context


def _get_iterative_retriever() -> srv.IterativeRetriever:
    return srv._index().iterative()

_DB_WRITE_RE = re.compile(
    r"(\w*(?:transaction|batch|db|firestore|admin|ref|tx))\.(set|add|update)\(",
    re.IGNORECASE,
)


def _classify_relationship(chunk: RetrievedChunk, concept: str) -> str:
    text, esc = chunk.text, re.escape(concept)
    if re.search(rf"export\s+(interface|type|class)\s+{esc}", text):
        return "definition"
    if re.search(rf"(:\s*{esc}\s*=\s*\{{|{esc}\.create\b)", text):
        return "definition"
    if _DB_WRITE_RE.search(text) and concept in text:
        layer = srv._detect_layer(chunk.file, text)
        if layer in ("CLOUD_FUNCTION", "DATABASE"):
            return "producer"
    if chunk.source == "structural":
        return "caller"
    if any(op in text for op in (".filter(", ".map(", ".sort(", "useMemo(")):
        return "transformer"
    if concept in text:
        return "consumer"
    return "semantic_match"


def _load_rules(rules_path: str | None = None) -> list[dict]:
    """Load risk rules from a rules.yaml file.

    Looks for rules.yaml in the current working directory if no path is given.
    Returns an empty list when no file is found (engine produces no violations).

    Ship examples/firebase-rules.yaml to your repo root as rules.yaml to
    re-enable the Firebase/Firestore rule set.
    """
    if rules_path is None:
        candidate = os.path.join(srv._repo_root(), "rules.yaml")
        rules_path = candidate if os.path.exists(candidate) else None
    if rules_path is None:
        return []
    try:
        import yaml  # pyyaml — listed in pyproject.toml dependencies
        with open(rules_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        return data.get("rules", []) if isinstance(data, dict) else []
    except Exception as exc:
        print(f"[rules] Could not load {rules_path}: {exc}")
        return []


def _analyze_risks(chunks: list[RetrievedChunk], concept: str) -> list[str]:
    """
    Apply per-project risk rules to the retrieved evidence chunks.

    Rules are loaded from rules.yaml in the repo root (H6).  When no rules
    file is present, no violations are reported — install rules.yaml from
    examples/firebase-rules.yaml to enable risk analysis.

    Each rule specifies:
      layer           — layer classification where it applies (optional)
      pattern         — regex applied to chunk text (required)
      require_concept — if true, concept name must appear in text
      severity        — CRITICAL | HIGH | MEDIUM | LOW | HINT
      message         — finding description (supports {concept} placeholder)

    Returns a list of formatted Markdown risk blocks (### headings).
    """
    rules = _load_rules()
    if not rules:
        return []

    risks: list[str] = []
    for chunk in chunks:
        layer = srv._detect_layer(chunk.file, chunk.text)
        text  = chunk.text

        for rule in rules:
            rule_layer = rule.get("layer")
            if rule_layer and rule_layer != layer:
                continue

            pattern = rule.get("pattern", "")
            if pattern and not re.search(pattern, text, re.IGNORECASE):
                continue

            if rule.get("require_concept") and concept not in text:
                continue

            rule_id  = rule.get("id", "UNKNOWN").upper()
            severity = rule.get("severity", "MEDIUM")
            message  = rule.get("message", "").strip().format(concept=concept)

            risks.append(
                f"### ⚠️  {rule_id}\n"
                f"**Severity**: {severity}  \n"
                f"**File**: `{chunk.file}`  \n"
                f"**FQN**: `{chunk.scope}`  \n"
                f"**Finding**: {message}\n"
            )

    seen: set[str] = set()
    deduped: list[str] = []
    for risk in risks:
        key = risk.split("\n")[0]
        if key not in seen:
            seen.add(key)
            deduped.append(risk)
    return deduped


@srv._tool()
def investigate_architecture(target_concept: str, deep: bool = False,
                             ref: str | None = None) -> str:
    """
    PREFERRED ENTRY POINT for all architectural investigations.
    Replaces raw `semantic_code_search` when you want a complete picture of how a
    concept, feature, data type, or function flows through the system: semantic
    search plus one hop of the call graph around the best hits.

    deep=True runs up to 3 retrieval rounds, each enriched by the last; slower, for
    when one round comes back thin.

    On a branch, pass ref (your branch, tag or commit) instead of skipping the index:
    evidence in files it changed is marked, and changed files with no hit are listed.
    Read those at that ref.

    Returns a Markdown report with:
      - <evidence> XML tags (source, lines, fqn, type) for each retrieved chunk, showing
        its signature and the lines that best match the concept. Read the `lines`
        span for the rest.
      - Programmatic Architectural Risk Analysis flagging layer/privilege mismatches.
    """
    print(f"\n[MCP] investigate_architecture: '{target_concept}' deep={deep}")
    session: "RetrievalSession | None" = None
    # ADR-063: refuse a bad ref before any retrieval runs, never answer it unmarked.
    branch = srv._branch_changed_files(ref) if ref is not None else None

    if deep:
        iter_retriever = _get_iterative_retriever()
        chunks, session = iter_retriever.retrieve(target_concept, max_iterations=3)
    else:
        retriever = srv._get_hybrid_retriever()
        chunks = retriever.retrieve(target_concept)

    if not chunks:
        empty = f"# Architectural Investigation: `{target_concept}`\n\n> No evidence found in the index. Run the indexer first.\n"
        if branch is not None:
            empty += "\n" + srv._branch_line(branch) + "\n\n" + "".join(srv._no_hit_lines(branch, chunks))
        return empty

    # --- Classify chunks into report sections ---
    sections: dict[str, list[RetrievedChunk]] = {
        "Definitions":             [],
        "Producers (Writers)":     [],
        "Callers (Structural)":    [],
        "Transformers":            [],
        "Consumers & Readers":     [],
        "Semantic Matches":        [],
    }
    rel_map = {
        "definition":    "Definitions",
        "producer":      "Producers (Writers)",
        "caller":        "Callers (Structural)",
        "transformer":   "Transformers",
        "consumer":      "Consumers & Readers",
        "semantic_match": "Semantic Matches",
    }

    for chunk in chunks:
        rel = _classify_relationship(chunk, target_concept)
        sections[rel_map[rel]].append(chunk)

    # --- Build Markdown report ---
    # Say what actually ranked the results: reranking is off by default (ADR-007),
    # and an enabled reranker that fails to load falls back to RRF.
    retriever = srv._get_hybrid_retriever()
    reranked = retriever._reranker_enabled and not retriever._reranker_failed
    rank_step = f"Reranking ({retriever._reranker_model_id})" if reranked else "RRF Fusion"
    pipeline_label = (
        f"{'Iterative ' if deep else ''}Semantic Search → Graph Expansion → {rank_step}"
    )
    header_lines: list[str] = [
        f"# Architectural Investigation: `{target_concept}`",
        "",
        f"> **Pipeline**: {pipeline_label}  ",
        f"> **Results**: {len(chunks)} candidates retrieved and {'reranked' if reranked else 'ranked'}.",
    ]
    if session is not None:
        header_lines.append(
            f"> **Iterations**: {session.iteration} | **Confidence**: {session.confidence:.2f}"
        )
    if branch is not None:
        header_lines.append(f"> {srv._branch_line(branch)}  ")
    header_lines += ["", "---"]
    lines: list[str] = header_lines + [
        "",
        "## Evidence Corpus",
        "",
    ]

    section_order = [
        "Definitions",
        "Producers (Writers)",
        "Callers (Structural)",
        "Transformers",
        "Consumers & Readers",
        "Semantic Matches",
    ]

    ref_attr = branch[0].replace('"', "'") if branch is not None else ""
    for section_name in section_order:
        section_chunks = sections[section_name]
        if not section_chunks:
            continue

        rel_type = next(k for k, v in rel_map.items() if v == section_name)
        lines.append(f"### {section_name}")
        lines.append("")

        for chunk in section_chunks:
            layer = srv._detect_layer(chunk.file, chunk.text)
            # Derive a clean FQN: prefer scope when it's a real FQN (contains ::)
            fqn = chunk.scope if "::" in chunk.scope else srv.get_clean_scope(
                {"scope": chunk.scope, "text": chunk.text, "file": chunk.file}
            )
            snippet, span = _focused_snippet(chunk.text, target_concept)
            where = f' lines="{span[0]}-{span[1]}"' if span else ""
            changed = srv._is_changed(branch, chunk.file)       # ADR-063
            on_ref = f' changed_on="{ref_attr}"' if changed else ""

            lines.append(
                f'<evidence source="{chunk.file}"{where} fqn="{fqn}" '
                f'type="{rel_type}" layer="{layer}" '
                f'retrieval="{chunk.source}" score="{chunk.score:.4f}"{on_ref}>'
            )
            lines.append("")
            if changed:
                lines.append(srv._changed_mark(branch[0]))
                lines.append("")
            lines.append(snippet)
            lines.append("")
            lines.append("</evidence>")
            lines.append("")

    if branch is not None:
        no_hit = srv._no_hit_files(branch, chunks)
        if no_hit:
            lines.append(f"### Changed on `{branch[0]}`, no hit ({len(no_hit)})")
            lines.append("")
            lines.append("Read these at that ref:")
            lines.append("")
            lines += [f"- {p}" for p in no_hit[:srv._NO_HIT_LIST_MAX]]
            if len(no_hit) > srv._NO_HIT_LIST_MAX:
                lines.append(f"- … {len(no_hit) - srv._NO_HIT_LIST_MAX} more")
            lines.append("")

    # --- Architectural Risk Analysis ---
    lines.append("---")
    lines.append("")
    lines.append("## Architectural Risk Analysis")
    lines.append("")

    risks = _analyze_risks(chunks, target_concept)
    if risks:
        for risk in risks:
            lines.append(risk)
            lines.append("")
    else:
        lines.append("✅ **No architectural violations detected** in the retrieved evidence corpus.")
        lines.append("")
        lines.append(
            "> _Note: This analysis is scoped to the top-10 reranked chunks. "
            "Run `detect_pattern_violations` for an exhaustive audit._"
        )
        lines.append("")

    return "\n".join(lines)
