"""Impact tools (ADR-061, B-075): `analyze_blast_radius`, `detect_pattern_violations`, with the helpers only they use.

Everything shared reaches this module as `srv.<name>`, looked up when the tool runs, never
`from MCPServer import <name>`: tests replace names on `MCPServer` with monkeypatch, and a name
bound here at import would no longer see the patch. tests/test_mcp_tools_split.py enforces it.
"""
import os
import re

import MCPServer as srv
from change_scan import last_part, name_in_text

_FAILURES_LISTED = 50        # parse failures named in an answer at a commit


def _anchor_paths(anchor_file: str, same_name: set[str]) -> set[str]:
    """Of the indexed files with the anchor's file name, those ``anchor_file`` names: the
    folders it gives have to match (ADR-067 §2)."""
    root = srv._repo_root().replace("\\", "/").rstrip("/").lower() + "/"
    want = anchor_file.strip().replace("\\", "/").lower().removeprefix(root).removeprefix("./")
    paths = {p: p.replace("\\", "/").lower() for p in same_name}
    hits = {p for p, low in paths.items() if low == want or low.endswith("/" + want)}
    if not hits:    # a longer path than the indexed one: another worktree's, say
        absolute = os.path.isabs(want)
        hits = {p for p, low in paths.items()
                if (absolute or "/" in low) and want.endswith("/" + low)}
    return hits


def _not_in_index(anchor_file: str, target_symbol: str, texts: dict[str, str]) -> str | None:
    """The answer when the indexed anchor has no symbol or text called ``target_symbol``,
    else None (ADR-067 §2). Its importers are not dependents of a name it does not have."""
    db = srv._db()
    base = anchor_file.replace("\\", "/").rsplit("/", 1)[-1]
    same_name = {f for f in texts if srv._is_anchor_path(anchor_file, f)}
    same_name.update(db.find_file_paths(base, limit=1000))
    paths = _anchor_paths(anchor_file, same_name)
    name = last_part(target_symbol)
    if any(name_in_text(target_symbol, texts.get(p, ""))
           or any(loc["name"] == name for loc in db.get_file_symbol_locations(p))
           for p in paths):
        return None
    out = ["--- BLAST RADIUS ANALYSIS ---",
           f"ANCHOR: {anchor_file} | SYMBOL: {target_symbol}", ""]
    if paths:
        out.append(f"`{target_symbol}` not found in the index: {', '.join(sorted(paths))} has no "
                   "symbol or text by that name.")
    else:
        out.append(f"'{anchor_file}' not found in the index: no indexed file has that path.")
        stem = srv._module_stem(anchor_file)
        near = sorted(f for f in texts if srv._module_stem(f) == stem)[:5]
        if near:
            out.append("Indexed files with a similar name: " + ", ".join(near))
    label, commit = srv._index_source(db)
    out.append(f"Indexed commit: {commit} ({label})" if commit else "Indexed commit: none recorded")
    out.append("No dependents are listed. If this is on a later branch or commit, call again with "
               "ref=<branch, tag or commit>.")
    return "\n".join(out)


def _at_commit(anchor_file: str, target_symbol: str, ref: str) -> str:
    """The radius from one commit's parsed graph (ADR-067). The shared index is not read."""
    from commit_graph import open_commit_graph     # lazy: only a ref call needs it
    with open_commit_graph(srv._repo_root(), ref) as graph:
        path = graph.find_file(anchor_file)
        out = [f"--- BLAST RADIUS ANALYSIS AT COMMIT {graph.sha[:10]} ---",
               f"ANCHOR: {path or anchor_file} | SYMBOL: {target_symbol}",
               f"COMMIT: {graph.sha} (ref {ref.strip()})",
               (f"Parsed {graph.files} files in {graph.seconds:.1f} s." if graph.built
                else f"Reused the stored graph of {graph.files} files."),
               "Semantic matches (parallel implementations) are not covered: nothing is "
               "embedded at this commit.", ""]
        symbols = graph.symbols_named(path, target_symbol) if path else []
        if path is None:
            out.append(f"'{anchor_file}' not found in the index of commit {graph.sha}: "
                       + ("it failed to parse." if any(f["file"].endswith(anchor_file)
                                                       for f in graph.failed)
                          else "no parsed file has that path."))
            out.append("No dependents are listed.")
        elif not symbols and not name_in_text(target_symbol, graph.source.read(path)):
            out.append(f"`{target_symbol}` not found in the index of commit {graph.sha}: {path} "
                       "has no symbol or text by that name.")
            out.append("No dependents are listed.")
        else:
            out += _radius_at_commit(graph, path, target_symbol, symbols)
        if graph.failed:
            names = [f["file"] for f in graph.failed]
            out.append(f"\n⚠️ {len(names)} file(s) failed to parse at this commit, so their symbols, "
                       "calls and imports are missing: " + ", ".join(names[:_FAILURES_LISTED])
                       + (f" (+{len(names) - _FAILURES_LISTED} more)"
                          if len(names) > _FAILURES_LISTED else ""))
    return "\n".join(out)


def _radius_at_commit(graph, path: str, target_symbol: str, symbols: list[dict]) -> list[str]:
    """Origin, call-graph callers and importers, as separate groups."""
    out = ["1. ORIGIN POINT:", f"- {path}"]
    out += ([f"  [Symbol]: {s['fqn']} (lines {s['start_line']}-{s['end_line']})" for s in symbols]
            or [f"  `{target_symbol}` is not a symbol defined here; it is in the file's text."])
    own = {s["fqn"] for s in symbols}
    verified, unverified = {}, {}
    for fqn in own:
        sure, unsure = graph.callers(fqn)
        verified.update((n.fqn, n) for n in sure if n.fqn not in own)
        unverified.update((n.fqn, n) for n in unsure if n.fqn not in own)
    for fqn in verified:
        unverified.pop(fqn, None)

    def rows(nodes: dict) -> list[str]:
        return [f"- {fqn}\n  [File]: {nodes[fqn].file_path or fqn.split('::', 1)[0]}"
                for fqn in sorted(nodes)]

    out += ["", "2. CALL-GRAPH CALLERS (resolved edges — verified):"]
    out += rows(verified) or ["  [None detected]"]
    importers = graph.importers(path)
    out += ["", "3. IMPORTERS (files that import the anchor):"]
    out += [f"- {f}" for f in importers] or ["  [None detected]"]
    if unverified:
        out += ["", "4. UNVERIFIED NEIGHBOURS (candidate edges — review separately):"]
        out += rows(unverified)
    return out


@srv._tool(unbound_with="ref")
def analyze_blast_radius(anchor_file: str, target_symbol: str, ref: str | None = None) -> str:
    """
    Use this tool when planning a refactor or reviewing a change.
    It requires TWO inputs to ground the search:
    1. anchor_file (e.g., 'inventory-list.tsx') - The file where the change originates.
    2. target_symbol (e.g., 'activeView') - The specific concept, state, or interface being changed.
    Pass ref (branch, tag or commit) for code the index doesn't have, such as a branch under
    review: callers and importers then come from that commit's parsed code, with no semantic
    matches. The first call for a commit parses the whole repo.
    """
    print(f"\n[MCP] Analyzing blast radius anchored at '{anchor_file}' for '{target_symbol}'")
    if ref is not None:
        return _at_commit(anchor_file, target_symbol, ref)
    anchor_base = srv._module_stem(anchor_file)

    # Who imports the anchor, and what the anchor imports (the "Primitive Directional
    # Filter"), computed once up front instead of re-scanning text per file (B-037).
    texts = srv._texts_by_file()
    missing = _not_in_index(anchor_file, target_symbol, texts)
    if missing is not None:
        return missing
    importers, anchor_imports = srv._import_relations(anchor_file, texts)
    anchor_found = any(srv._is_anchor_path(anchor_file, f) for f in texts)

    query_text = f"Implementation, definition, or usage of {target_symbol}"
    # Shared RTR surface (ADR-023 §1) instead of raw t1+t2 FAISS: resolved
    # call-graph neighbours of the anchor join the candidate pool, so dependents
    # reachable only through the graph (not FAISS similarity) enter the radius.
    _blast_chunks = srv._search(query_text, top_n=30)

    seen_files = set()
    anchor_data = []
    primitives_data = []
    dependents_data = []
    parallel_data = []

    for c in _blast_chunks:
        doc = {'file': c.file, 'scope': c.scope, 'text': c.text}

        file_path = doc['file']
        if file_path in seen_files: continue
        seen_files.add(file_path)

        file_base = srv._module_stem(file_path)
        doc_text = doc['text']

        # --- STRUCTURAL & SEMANTIC CHECKS ---
        is_anchor = srv._is_anchor_path(anchor_file, file_path)
        has_symbol = target_symbol in doc_text

        # Structural: Does this file import the anchor? (downstream — true dependent)
        imports_anchor = file_path in importers

        # Structural: Does the anchor import this file? (upstream — primitive/dependency)
        is_imported_by_anchor = file_base in anchor_imports

        evidence = []
        if has_symbol: evidence.append(f"Contains symbol `{target_symbol}`")
        snippet = doc_text[:150].replace('\n', ' ').strip() + "..."

        # --- CATEGORY-SPECIFIC VALIDATION FUNNEL ---

        if is_anchor:
            evidence.append("Origin Anchor")
            evidence_str = " + ".join(evidence)
            anchor_data.append(f"- {file_path}\n  [Evidence]: {evidence_str}\n  [Snippet]: {snippet}\n\n")

        elif imports_anchor:
            # DIRECT DEPENDENTS: files that import the anchor (downstream callers)
            evidence.append(f"Imports `{anchor_base}`")
            evidence_str = " + ".join(evidence)
            dependents_data.append(f"- {file_path}\n  [Evidence]: {evidence_str}\n  [Snippet]: {snippet}\n\n")

        elif is_imported_by_anchor:
            # UNDERLYING PRIMITIVES: files the anchor imports from (upstream dependencies)
            evidence.append(f"Anchor imports `{file_base}`")
            evidence_str = " + ".join(evidence)
            primitives_data.append(f"- {file_path}\n  [Evidence]: {evidence_str}\n  [Snippet]: {snippet}\n\n")

        else:
            # PARALLEL IMPLEMENTATIONS: Semantic Filter (No imports required)
            if len(parallel_data) < 10:
                evidence.append("Semantic Pattern Match (No direct imports)")
                evidence_str = " + ".join(evidence)
                parallel_data.append(f"- {file_path}\n  [Evidence]: {evidence_str}\n  [Snippet]: {snippet}\n\n")

    # Exhaustive import sweep: catches callers that FAISS ranking missed
    for file_path in sorted(importers - seen_files):
        if file_path not in texts: continue     # an edge left by a file no longer indexed
        seen_files.add(file_path)
        file_full_text = texts[file_path]
        has_symbol = target_symbol in file_full_text
        snippet = file_full_text[:150].replace('\n', ' ').strip() + "..."
        evidence = [f"Imports `{anchor_base}`"]
        if has_symbol: evidence.append(f"Contains symbol `{target_symbol}`")
        dependents_data.append(f"- {file_path}\n  [Evidence]: {' + '.join(evidence)}\n  [Snippet]: {snippet}\n\n")

    # Fallback to force anchor if FAISS missed it
    if not anchor_data and anchor_found:
        anchor_data.append(f"- {anchor_file}\n  [Evidence]: Origin Anchor (Forced via Metadata)\n\n")

    # --- PAYLOAD GENERATION ---
    context = "--- BLAST RADIUS ANALYSIS ---\n"
    context += f"ANCHOR: {anchor_file} | SYMBOL: {target_symbol}\n\n"

    context += "1. ORIGIN POINT:\n"
    context += "".join(anchor_data) if anchor_data else "  [Anchor file not found]\n"

    context += "2. DIRECT DEPENDENTS (Import Graph Validated):\n"
    context += "".join(dependents_data) if dependents_data else "  [No dependents detected]\n"

    context += "3. PARALLEL IMPLEMENTATIONS (Semantic/Pattern Matches):\n"
    context += "".join(parallel_data) if parallel_data else "  [No parallel patterns detected]\n"

    context += "4. UNDERLYING PRIMITIVES (Directionally Validated):\n"
    context += "".join(primitives_data) if primitives_data else "  [No anchor-imported primitives detected]\n"

    # --- ADR-017 §7 edge-aware radius (safe direction: candidate neighbours EXPAND
    # the radius into a separate UNVERIFIED bucket, never merged into the verified
    # dependents count). ---
    verified_deps, candidate_deps = srv._caller_evidence(target_symbol, anchor_file)
    context += "\n5. CALL-GRAPH DEPENDENTS (resolved edges — verified):\n"
    context += ("".join(f"- {n.fqn}\n  [File]: {n.file_path}\n" for n in verified_deps)
                if verified_deps else "  [None detected]\n")
    if candidate_deps:
        context += "\n6. UNVERIFIED NEIGHBOURS (candidate edges — expand radius, review separately):\n"
        context += "".join(f"- {n.fqn}\n  [File]: {n.file_path}\n" for n in candidate_deps)

    context += """
    INSTRUCTIONS FOR AI AGENT:
    Review the categories and [Evidence] tags.
    1. For Direct Dependents, explain how a change to the anchor might break them.
    2. For Parallel Implementations, point out if they use the same pattern and should be refactored to match.
    3. For Primitives, explain if the core UI components need to be adjusted to support the change.
    """

    return context


@srv._tool()
def detect_pattern_violations(canonical_snippet: str, enforced_symbols_csv: str, ignore_regex: str = "") -> str:
    """
    Finds code that SHOULD follow a pattern but deviates.
    - enforced_symbols_csv: Comma-separated valid symbols (e.g., 'writeTransactionLogTx, writeTransactionLog').
    - ignore_regex: Regex to skip files (e.g., '^on[-A-Z]' for triggers).
    """
    print(f"\n[MCP] Scanning for violations missing '{enforced_symbols_csv}'...")
    enforced_symbols = [s.strip() for s in enforced_symbols_csv.split(',') if s.strip()]
    # Shared RTR surface (ADR-023 §1) instead of raw t1+t2 FAISS: structural
    # neighbours + import-corroboration enter the pattern-scan pool. Each candidate
    # keeps its RTR ranking score for the relative relevance gate below.
    _pv_chunks = srv._search(canonical_snippet, top_n=60)
    _pv_items: dict[str, dict] = {}
    for _c in _pv_chunks:
        _key = f"{_c.file}::{_c.scope}"
        if _key not in _pv_items:
            _pv_items[_key] = {'file': _c.file, 'scope': _c.scope, 'text': _c.text, 'score': _c.score}

    violations_data, possible_violations_data, compliant_data, exempt_data = [], [], [], []
    seen_scopes = set()
    seen_violation_files = set()
    compliant_files: set[str] = set()

    # --- 1. OPERATIONAL PROFILING (Reader vs Writer) ---
    READ_VERBS = {'get', 'fetch', 'query', 'where', 'onsnapshot', 'subscribe', 'use', 'read'}

    def get_op_profile(text):
        text_lower = text.lower()
        # Require a Firestore object before .set/.update/.add so useState/setState
        # don't register as writes. Keep bare verb checks for unambiguous write ops.
        has_firestore_write = bool(re.search(
            r"(\w*(?:transaction|batch|db|firestore|admin|ref|tx))\.(set|add|update)\(",
            text, re.IGNORECASE
        ))
        has_other_write = any(v in text_lower for v in {'commit', 'write', 'delete', 'mutate'})
        has_read = any(v in text_lower for v in READ_VERBS)
        return (has_firestore_write or has_other_write), has_read

    anchor_writes, anchor_reads = get_op_profile(canonical_snippet)

    stopwords = {'const', 'let', 'var', 'function', 'return', 'import', 'export', 'async', 'await'}
    words = set(re.findall(r'[a-zA-Z_]\w{3,}', canonical_snippet))
    strong_keywords = [w for w in words if (w not in stopwords) and (re.search(r'[A-Z]', w) or '_' in w)]

    top_score = max((d['score'] for d in _pv_items.values()), default=1.0)

    # --- KEYWORD SWEEP: Secondary retrieval for files missed by the RTR pool ---
    # Files may be semantically distant from the canonical snippet (low cosine score)
    # but still use the same Firestore collection or domain objects. Sweep every indexed
    # document for any that share 2+ domain-specific terms with the snippet and weren't
    # surfaced by cosine similarity. Floor score keeps them below the 0.65 threshold so
    # they only pass the existing len(shared_strong) >= 2 relevance gate.
    if strong_keywords:
        for _kw_doc in srv._index().doc_store.docs.values():
            _kw_key = f"{_kw_doc['file']}::{_kw_doc['scope']}"
            if _kw_key in _pv_items:
                continue
            _kw_words = set(re.findall(r'[a-zA-Z_]\w{3,}', _kw_doc['text']))
            if sum(1 for w in strong_keywords if w in _kw_words) >= 2:
                _pv_items[_kw_key] = {'file': _kw_doc['file'], 'scope': _kw_doc['scope'],
                                      'text': _kw_doc['text'], 'score': top_score * 0.45}
    _pv_sorted = sorted(_pv_items.values(), key=lambda d: d['score'], reverse=True)

    # ADR-017 §7 safe direction: a file reaching an enforced symbol only through a
    # candidate (unresolved) edge might actually comply — soften its accusation to
    # "possible violation" rather than assert a hard finding.
    _soft_files: set[str] = set()
    for _sym in enforced_symbols:
        _, _cand = srv._caller_evidence(_sym)
        for _n in _cand:
            if _n.file_path:
                _soft_files.add(_n.file_path.replace('\\', '/'))

    for doc in _pv_sorted:
        score = doc['score']

        unique_key = f"{doc['file']}::{doc['scope']}"
        if unique_key in seen_scopes: continue
        seen_scopes.add(unique_key)

        file_path, doc_text = doc['file'], doc['text']
        file_name = file_path.split('/')[-1].split('\\')[-1]

        # --- 2. ARCHITECTURAL EXEMPTIONS ---
        if ignore_regex and re.search(ignore_regex, file_name):
            exempt_data.append(f"- {file_path} ({doc['scope']}) [Regex Exemption]\n")
            continue

        is_compliant = any(sym in doc_text for sym in enforced_symbols)
        cand_writes, cand_reads = get_op_profile(doc_text)

        # --- 3. THE READER FILTER ---
        # If the anchor is a writer, but the candidate only reads, it is NOT a violation.
        is_pure_reader = anchor_writes and not anchor_reads and cand_reads and not cand_writes
        if is_pure_reader and not is_compliant:
            continue

        # --- 4. THE INERT-FILE FILTER ---
        # Files with no read or write verbs are type definitions, display components, or test
        # helpers — they are never expected to call the enforced symbol.
        is_inert = not cand_writes and not cand_reads
        if is_inert and not is_compliant:
            continue

        # --- 4. CONTEXT VALIDATION ---
        doc_words = set(re.findall(r'[a-zA-Z_]\w{3,}', doc_text))
        clean_scope = srv.get_clean_scope(doc)
        shared_strong = [w for w in strong_keywords if w in doc_words]

        # Keep if compliant OR mathematically relevant OR semantically identical
        is_relevant = is_compliant or (score >= top_score * 0.65) or (len(shared_strong) >= 2)

        if not is_relevant:
            continue

        snippet_preview = doc_text[:150].replace('\n', ' ').strip() + "..."

        if is_compliant:
            matched = [s for s in enforced_symbols if s in doc_text]
            compliant_files.add(file_path)
            compliant_data.append(f"- {file_path} ({clean_scope}) [Uses: {', '.join(matched)}]\n")
        else:
            if file_path not in seen_violation_files:
                seen_violation_files.add(file_path)
                evidence = f"Shares context ({', '.join(shared_strong)}) but lacks compliant symbols."
                entry = f"- {file_path} ({clean_scope})\n  [Reason]: {evidence}\n  [Snippet]: {snippet_preview}\n\n"
                if file_path.replace('\\', '/') in _soft_files:
                    possible_violations_data.append(entry)
                else:
                    violations_data.append(entry)

    # --- PRE-OUTPUT: Remove violations for files that are also compliant in another chunk ---
    violations_data = [v for v in violations_data if not any(cp in v for cp in compliant_files)]
    possible_violations_data = [v for v in possible_violations_data if not any(cp in v for cp in compliant_files)]

    # --- OUTPUT ---
    context = "--- PATTERN VIOLATION ANALYSIS ---\n\n"
    context += f"RULES: Must use [{enforced_symbols_csv}]\n"
    context += f"IGNORE REGEX: {ignore_regex if ignore_regex else 'None'}\n\n"
    context += "1. DETECTED VIOLATIONS:\n" + ("".join(violations_data) if violations_data else "  [None!]\n") + "\n"
    if possible_violations_data:
        # ADR-017 §7: softened — reached via candidate (unresolved) edges, so
        # compliance can't be ruled out. Review, don't treat as a hard finding.
        context += ("1b. POSSIBLE VIOLATIONS (unverified — candidate edges, review):\n"
                    + "".join(possible_violations_data) + "\n")
    context += "2. COMPLIANT FILES:\n" + ("".join(compliant_data) if compliant_data else "  [None]\n") + "\n"
    if exempt_data:
        context += "3. EXEMPTED (Regex):\n" + "".join(exempt_data) + "\n"

    return context
