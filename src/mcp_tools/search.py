"""Search tools (ADR-061, B-075): `semantic_code_search`, `find_similar_code`, with the helpers only they use.

Everything shared reaches this module as `srv.<name>`, looked up when the tool runs, never
`from MCPServer import <name>`: tests replace names on `MCPServer` with monkeypatch, and a name
bound here at import would no longer see the patch. tests/test_mcp_tools_split.py enforces it.
"""
import re

import MCPServer as srv


@srv._tool()
def semantic_code_search(query: str, format: srv.OutputFormat = "text", ref: str | None = None) -> str:
    """
    Find code by what it does: "where is X handled", "how does Y work", when you do not
    know the names to grep for. Returns whole ranked chunks with file and scope.
    For an exact identifier, string or config key, grep is faster and complete; this
    ranks, and can miss. Results show the indexed version of each file (index_status
    says which); Read a file before editing it or trusting a line of it.
    On a branch, pass ref (your branch, tag or commit) instead of skipping the index:
    hits in files it changed are marked, and changed files with no hit are listed.
    Read those at that ref.
    Prefer investigate_architecture for how a concept flows through the system; it
    runs this same retrieval and groups the results by role.
    """
    print(f"\n[MCP] Tool invoked by LLM for query: '{query}'")
    srv._check_format(format)
    # ADR-063: refuse a bad ref before any search runs, never answer it unmarked.
    branch = srv._branch_changed_files(ref) if ref is not None else None

    # Candidate generation via the shared RTR surface (ADR-023 §1): multi-tier RRF
    # plus resolved call-graph neighbours + import-corroboration, not FAISS-only.
    chunks = srv._search(query, top_n=15)

    # Context packing: the 4000-token cap is a budget for the tool's output, so one
    # search doesn't fill the calling agent's context. It is not a VRAM guard; no
    # local model reads this text.
    header = f"--- VECTOR DATABASE RESULTS FOR: '{query}' ---\n\n"
    # B-029: say so when the index predates the current chunker. A warning, not an
    # error: the results are still the best this index has.
    from incremental_indexer import chunker_version_warning
    version_warning = chunker_version_warning(srv._db())
    if format == "json":
        return srv._json({"query": query, "warning": version_warning,
                          **_pack_json(chunks, srv.embed_tokenizer.count_tokens, max_tokens=4000,
                                       branch=branch)})
    if version_warning:
        header = f"{version_warning}\n\n" + header
    if branch is not None:
        header += srv._branch_line(branch) + "\n\n"
    return _pack_results(header, chunks, srv.embed_tokenizer.count_tokens, max_tokens=4000,
                         branch=branch)


def _fit_budget(chunks, count_tokens, max_tokens: int, branch=None):
    """``(kept, skipped)``: kept is ``(chunk, its text block)`` in rank order.

    B-030: a chunk that does not fit is skipped, not the end of the list, so one
    large chunk can't hide every result ranked below it. The text and JSON forms
    both count the text block, so they keep the same hits (ADR-060). With ``branch``
    (ADR-063) a hit in a changed file carries its mark in the block, so the budget
    counts it.
    """
    kept, skipped = [], []
    used = 0
    for c in chunks:
        mark = f" | {srv._changed_mark(branch[0])}" if srv._is_changed(branch, c.file) else ""
        chunk_text = f"--- FILE: {c.file} | SCOPE: {c.scope}{mark} ---\n{c.text}\n\n"
        tokens = count_tokens(chunk_text)
        if used + tokens < max_tokens:
            kept.append((c, chunk_text))
            used += tokens
        else:
            skipped.append(c)
    return kept, skipped


def _chunk_lines(text: str) -> tuple[int, int] | None:
    """The source line range a tier-1 chunk records (``Lines: a-b``), or None."""
    m = srv._CHUNK_LINES_RE.search(text.partition("\nCode:\n")[0])
    return (int(m.group(1)), int(m.group(2))) if m and int(m.group(1)) > 0 else None


def _pack_json(chunks, count_tokens, max_tokens: int, branch=None) -> dict:
    """The JSON form of _pack_results: hits within the same budget, and what was left out.

    With ``branch`` (ADR-063) every hit and skipped entry carries ``changed_on_ref``, and
    the object gains ``ref``, ``changed_files`` (a count) and ``changed_without_hits``.
    """
    kept, skipped = _fit_budget(chunks, count_tokens, max_tokens, branch)
    hits = []
    for c, _block in kept:
        lines = _chunk_lines(c.text)
        hit = {"file": c.file, "scope": c.scope, "score": getattr(c, "score", None),
               "source": getattr(c, "source", None), "tier": getattr(c, "tier", None),
               "start_line": lines[0] if lines else None,
               "end_line": lines[1] if lines else None, "text": c.text}
        if branch is not None:
            hit["changed_on_ref"] = srv._is_changed(branch, c.file)
        hits.append(hit)
    left_out = []
    for c in skipped:
        entry = {"file": c.file, "scope": c.scope}
        if branch is not None:
            entry["changed_on_ref"] = srv._is_changed(branch, c.file)
        left_out.append(entry)
    out = {"hits": hits, "max_tokens": max_tokens, "skipped": left_out}
    if branch is not None:
        out.update({"ref": branch[0], "changed_files": len(branch[1]),
                    "changed_without_hits": srv._no_hit_files(branch, chunks)[:srv._NO_HIT_LIST_MAX]})
    return out


def _pack_results(header: str, chunks, count_tokens, max_tokens: int, branch=None) -> str:
    """Fill the token budget in rank order, skipping any chunk that does not fit.

    Skipped chunks are listed by location so the caller can still open them. With
    ``branch`` (ADR-063) marks go on the changed ones, and the changed files with no
    hit are listed after.
    """
    kept, dropped = _fit_budget(chunks, count_tokens, max_tokens, branch)
    context = header + "".join(block for _c, block in kept)
    skipped = [f"{c.file} | {c.scope}"
               + (f" | {srv._changed_mark(branch[0])}" if srv._is_changed(branch, c.file) else "")
               for c in dropped]
    if skipped:
        context += (f"[Note: {len(skipped)} result(s) did not fit the {max_tokens}-token "
                    "budget and were left out:]\n")
        context += "".join(f"  - {s}\n" for s in skipped)
    if branch is not None:
        context += "".join(srv._no_hit_lines(branch, chunks))
    return context


@srv._tool()
def find_similar_code(code_snippet: str) -> str:
    """
    Use this tool to find duplicate or mathematically similar code across the project.
    Pass in a raw snippet of code. It will stratify results into Origin, Callers, Parallels, and Weak matches.
    """
    print("\n[MCP] Searching for duplicates/callers of provided snippet...")
    # Shared RTR surface (ADR-023 §1) instead of raw tier-1 FAISS; brings in
    # call-graph neighbours (real callers) the pure-similarity search missed.
    chunks = srv._search(code_snippet, top_n=15)

    seen_scopes = set()
    origin_data = []
    caller_data = []
    high_conf_data = []
    weak_conf_data = []

    norm_snippet = re.sub(r'\s+', '', code_snippet)

    symbol_match = re.search(r'(?:function|const|let|var|class)\s+([a-zA-Z_$][0-9a-zA-Z_$]*)', code_snippet)
    primary_symbol = symbol_match.group(1) if symbol_match else None

    GENERIC_API_TERMS = {
        'transaction', 'collection', 'doc', 'ref', 'update', 'set', 'get', 'delete',
        'void', 'entry', 'string', 'number', 'boolean', 'any', 'unknown', 'record',
        'promise', 'error', 'data', 'id', 'value', 'key', 'result'
    }
    STOPWORDS = {
        'const', 'let', 'var', 'function', 'return', 'import', 'export', 'async',
        'await', 'try', 'catch', 'if', 'else', 'console', 'true', 'false', 'null', 'undefined'
    }

    # --- 1. OPERATIONAL CONTEXT VERBS ---
    WRITE_VERBS = {'set', 'update', 'add', 'transaction', 'commit', 'write', 'delete', 'mutate'}
    READ_VERBS = {'get', 'fetch', 'query', 'where', 'onsnapshot', 'subscribe', 'use', 'read'}

    def get_domain_keywords(text):
        words = set(re.findall(r'[a-zA-Z_]\w{3,}', text))
        return {w for w in words if w.lower() not in GENERIC_API_TERMS and w.lower() not in STOPWORDS}

    def get_op_profile(text):
        text_lower = text.lower()
        has_write = any(v in text_lower for v in WRITE_VERBS)
        has_read = any(v in text_lower for v in READ_VERBS)
        return has_write, has_read

    snippet_keywords = get_domain_keywords(code_snippet)
    anchor_writes, anchor_reads = get_op_profile(code_snippet)

    top_score = chunks[0].score if chunks else 1.0

    for c in chunks:
        score = c.score
        clean_scope = srv.get_clean_scope({'scope': c.scope, 'text': c.text, 'file': c.file})

        unique_key = c.file
        if unique_key in seen_scopes: continue
        seen_scopes.add(unique_key)

        doc_text = c.text
        norm_doc = re.sub(r'\s+', '', doc_text)

        is_origin = (norm_snippet in norm_doc) or (norm_doc in norm_snippet) or (score >= top_score * 0.99)

        is_caller = False
        if not is_origin and primary_symbol and (primary_symbol in doc_text):
            is_caller = True

        doc_keywords = get_domain_keywords(doc_text)

        shared_keywords = snippet_keywords.intersection(doc_keywords)
        strong_shared = [w for w in shared_keywords if re.search(r'[A-Z]', w) or '_' in w]

        # --- 2. OPERATIONAL MISMATCH DETECTION ---
        cand_writes, cand_reads = get_op_profile(doc_text)
        op_mismatch = False
        if anchor_writes and not anchor_reads and cand_reads and not cand_writes:
            op_mismatch = True  # Anchor writes, Candidate only reads
        elif anchor_reads and not anchor_writes and cand_writes and not cand_reads:
            op_mismatch = True  # Anchor reads, Candidate only writes

        if is_origin:
            evidence_str = "Origin File / Exact Snippet Match"
        elif is_caller:
            evidence_str = f"Direct Caller (Invokes `{primary_symbol}`)"
        elif op_mismatch:
            evidence_str = f"Op Mismatch (Reader vs Writer) + shared: {', '.join(strong_shared)}"
        elif strong_shared:
            evidence_str = f"Shared domain logic ({', '.join(strong_shared)})"
        else:
            evidence_str = "API/Structural similarity only"

        snippet_preview = doc_text[:120].replace('\n', ' ').strip() + "..."
        entry = f"- {c.file} ({clean_scope})\n  [Score]: {score:.3f}\n  [Evidence]: {evidence_str}\n  [Snippet]: {snippet_preview}\n\n"

        # --- 3. COMPOSITE SCORING (The Fix) ---
        # Calculate a fluid ratio instead of hard cut-offs
        raw_ratio = score / top_score

        # Every strong shared keyword adds a +0.05 bonus to the ratio
        semantic_bonus = len(strong_shared) * 0.05

        # Heavy penalty if the operation directions are opposites
        op_penalty = 0.20 if op_mismatch else 0.0

        composite_score = raw_ratio + semantic_bonus - op_penalty

        if is_origin:
            origin_data.append(entry)
        elif is_caller:
            caller_data.append(entry)
        elif composite_score >= 0.72:
            # 0.72 is the new "Golden Threshold" for the composite score.
            # A 7.7 score (0.68 ratio) + 1 keyword (0.05 bonus) = 0.73 (Passes!)
            high_conf_data.append(entry)
        else:
            if len(weak_conf_data) < 4:
                weak_conf_data.append(entry)

    context = "--- SIMILAR CODE ANALYSIS ---\n\n"

    context += "1. ORIGIN POINT (Anchor):\n"
    context += "".join(origin_data) if origin_data else "  [Snippet origin not found in index]\n\n"

    context += "2. DIRECT CALLERS (Files using this snippet):\n"
    context += "".join(caller_data) if caller_data else "  [No direct callers found]\n\n"

    context += "3. HIGH CONFIDENCE MATCHES (Strong Parallels):\n"
    context += "".join(high_conf_data) if high_conf_data else "  [No high confidence matches]\n\n"

    context += "4. WEAK MATCHES (Structural lookalikes / False Positives):\n"
    context += "".join(weak_conf_data) if weak_conf_data else "  [No weak matches]\n\n"

    context += """
    INSTRUCTIONS FOR AI AGENT:
    1. Do not suggest refactoring the Origin Point against itself.
    2. Note the Direct Callers so the user knows where this code is being executed.
    3. Focus heavily on High Confidence Matches to identify parallel logic that might need deduplication.
    4. Ignore Weak Matches as they are likely just generic API overlaps or mismatched operations (e.g. Read vs Write).
    """

    return context
