"""Discovery tools (ADR-061, B-075): `find_test_coverage`, `find_dead_code`, `verify_candidate_edges`, `find_unabstracted_collection_reads`, `map_module_communities`, with the helpers only they use.

Everything shared reaches this module as `srv.<name>`, looked up when the tool runs, never
`from MCPServer import <name>`: tests replace names on `MCPServer` with monkeypatch, and a name
bound here at import would no longer see the patch. tests/test_mcp_tools_split.py enforces it.
"""
import os
import re

import MCPServer as srv


def _get_test_patterns(source_file: str) -> tuple[list[str], list[str]]:
    """Return ``(suffixes, globs)`` naming test files for the language of source_file,
    or for all languages when it has none."""
    import os as _os
    from adapters import REGISTRY, get_adapter
    ext = _os.path.splitext(source_file)[1].lower()
    adapter = get_adapter(ext)
    if adapter and hasattr(adapter, "test_conventions"):
        tc = adapter.test_conventions()
        if tc:
            return list(tc.file_suffixes), list(tc.file_globs)
    # Fall back to all known test patterns across all adapters
    seen: set[int] = set()
    suffixes: list[str] = []
    globs: list[str] = []
    for a in REGISTRY.values():
        if id(a) not in seen:
            seen.add(id(a))
            tc = a.test_conventions() if hasattr(a, "test_conventions") else None
            if tc:
                suffixes.extend(tc.file_suffixes)
                globs.extend(tc.file_globs)
    return suffixes, globs

# ADR-059 (B-074): folders that hold tests beside their source, or as a top-level tree.
_TEST_DIR_NAMES = ("tests", "test", "__tests__", "spec")


def _test_dir_relates(source_dir: str, test_dir: str) -> bool:
    """Whether a test in ``test_dir`` can be the direct test of a source in ``source_dir``.

    Both are lower-case, ``/``-separated, repo-relative folders ("" is the root). True for
    a test next to the source, in a test folder beside it (``app/orders/__tests__``), or
    under a top-level test tree, flat (``tests/``) or mirroring the source's trailing
    folders (``tests/orders/`` or ``tests/app/orders/`` for ``app/orders``).
    """
    if test_dir == source_dir:
        return True
    head, _, last = test_dir.rpartition('/')
    if last in _TEST_DIR_NAMES and head == source_dir:
        return True
    segs = test_dir.split('/')
    if segs[0] not in _TEST_DIR_NAMES:
        return False
    rest = segs[1:]
    return not rest or source_dir.split('/')[-len(rest):] == rest


@srv._tool()
def find_test_coverage(source_file: str, target_symbol: str = "",
                       format: srv.OutputFormat = "text") -> str:
    """
    Finds unit tests that semantically cover a source file or symbol.

    Adapts to the language of the source file — TypeScript (.test.ts),
    C# (Tests.cs / Test.cs), Python (test_*.py / _test.py), etc.  Falls back to all
    known test file patterns when the language cannot be determined.

    Inputs:
      source_file   — repo-relative path of the source being tested (e.g.
                      'app/orders/page.tsx'), or a bare filename ('auth.ts'). Prefer the
                      path: with a bare name, every test named after it counts as direct,
                      so 'page.tsx' matches every page.test.tsx in a Next.js app.
      target_symbol — optional function/method name to narrow the search

    Output tiers:
      Direct   — test file named after the source (e.g. auth.test.ts, AuthServiceTests.cs);
                 given a path, only one beside it, in a tests folder beside it, or under
                 a top-level tests tree. Same-named tests elsewhere are listed, not counted.
      Semantic — tests describing the same behavior via FAISS + RRF search
      None     — explicit signal that no coverage was found
    """
    print(f"\n[MCP] find_test_coverage: '{source_file}' symbol='{target_symbol}'")
    srv._check_format(format)
    norm_path = source_file.lower().replace('\\', '/')
    while norm_path.startswith('./'):
        norm_path = norm_path[2:]
    if os.path.isabs(source_file):
        try:
            rel = os.path.relpath(source_file, srv._repo_root()).lower().replace('\\', '/')
        except ValueError:          # another drive on Windows: keep the name only
            rel = '..'
        norm_path = norm_path.split('/')[-1] if rel.startswith('..') else rel
    # ADR-059 (B-074): the folder narrows the direct tier; "" (a bare name) doesn't.
    source_dir, _, norm_source = norm_path.rpartition('/')
    source_base = re.sub(r'\.[^.]+$', '', norm_source)

    from fnmatch import fnmatchcase
    suffixes, globs = _get_test_patterns(source_file)
    test_suffixes = [s.lower() for s in suffixes]
    test_globs = [g.lower() for g in globs]
    test_patterns = test_suffixes + test_globs     # for messages

    def is_test_file(fp: str) -> bool:
        name = fp.split('/')[-1]
        return (any(fp.endswith(s) for s in test_suffixes)
                or any(fnmatchcase(name, g) for g in test_globs))

    # Collect one representative doc per test file
    test_doc_by_file: dict[str, dict] = {}
    for doc in srv._index().doc_store.docs.values():
        fp = doc['file'].replace('\\', '/').lower()
        if is_test_file(fp) and fp not in test_doc_by_file:
            test_doc_by_file[fp] = doc

    def as_json(direct, expected, elsewhere, semantic) -> str:
        return srv._json({"source_file": source_file, "symbol": target_symbol or None,
                          "test_files_indexed": len(test_doc_by_file), "direct": direct,
                          "direct_expected": expected, "elsewhere": elsewhere,
                          "semantic": semantic, "patterns": test_patterns})

    if not test_doc_by_file:
        if format == "json":
            return as_json([], [], [], [])
        patterns_str = ", ".join(test_patterns) if test_patterns else "(none)"
        return (
            "--- TEST COVERAGE ANALYSIS ---\n\n"
            f"SOURCE: {source_file}\n\n"
            f"  [No test files found in the index (searched: {patterns_str}) — run reindex first.]\n"
        )

    # --- Tier 1: Direct name match ---
    # Candidate direct test names: source_base + each test suffix, or each glob with `*`
    # as source_base. "auth" + ".test.ts" → "auth.test.ts"; "test_*.py" → "test_auth.py"
    direct_names = ([f"{source_base}{s}" for s in test_suffixes]
                    + [g.replace("*", source_base) for g in test_globs])
    direct_candidates = set(direct_names)
    direct_data: list[str] = []
    direct_fps:  set[str]  = set()
    elsewhere:   list[str] = []
    direct_json: list[dict] = []
    for fp, doc in test_doc_by_file.items():
        if fp.split('/')[-1] in direct_candidates:
            if source_dir and not _test_dir_relates(source_dir, fp.rpartition('/')[0]):
                elsewhere.append(doc['file'])
                continue
            direct_fps.add(fp)
            snippet = doc['text'][:120].replace('\n', ' ').strip() + "..."
            direct_data.append(
                f"- {doc['file']} ({srv.get_clean_scope(doc)})\n  [Snippet]: {snippet}\n\n"
            )
            direct_json.append({"file": doc['file'], "scope": srv.get_clean_scope(doc),
                                "snippet": snippet})

    # --- Tier 2: Semantic match via the shared RTR surface (ADR-023 §1) ---
    query = f"tests for {source_file} {target_symbol}".strip()

    semantic_data: list[str] = []
    seen_semantic: set[str] = set()
    semantic_json: list[dict] = []

    for c in srv._search(query, top_n=30):
        fp = c.file.replace('\\', '/').lower()
        if not is_test_file(fp): continue
        if fp in seen_semantic or fp in direct_fps: continue
        seen_semantic.add(fp)

        symbol_hit = bool(target_symbol and target_symbol in c.text)
        evidence = "Semantic match" + (f" + mentions `{target_symbol}`" if symbol_hit else "")
        snippet = c.text[:120].replace('\n', ' ').strip() + "..."
        scope = srv.get_clean_scope({'scope': c.scope, 'text': c.text, 'file': c.file})
        semantic_data.append(
            f"- {c.file} ({scope})\n"
            f"  [Evidence]: {evidence}\n"
            f"  [Snippet]: {snippet}\n\n"
        )
        semantic_json.append({"file": c.file, "scope": scope,
                              "mentions_symbol": symbol_hit, "snippet": snippet})
        if len(semantic_data) >= 5:
            break

    if format == "json":
        return as_json(direct_json, direct_names, sorted(elsewhere), semantic_json)

    # --- Build output ---
    header = f"SOURCE: {source_file}"
    if target_symbol:
        header += f" | SYMBOL: {target_symbol}"

    direct_label = " | ".join(direct_names[:2])

    context = f"--- TEST COVERAGE ANALYSIS ---\n\n{header}\n\n"
    context += "1. DIRECT COVERAGE (test file named after source):\n"
    context += "".join(direct_data) if direct_data else f"  [No direct test file — expected: {direct_label}]\n\n"
    if elsewhere:
        context += (f"  [Same name in an unrelated folder, not counted: "
                    f"{', '.join(sorted(elsewhere))}]\n\n")
    context += "2. SEMANTIC COVERAGE (tests describing the same behavior):\n"
    context += "".join(semantic_data) if semantic_data else "  [No semantically related tests found]\n\n"

    if not direct_data and not semantic_data:
        context += (
            f"\n⚠️  COVERAGE VERDICT: NO TESTS FOUND\n"
            f"  Neither a direct test file ({direct_label}) nor any semantically related\n"
            f"  test files were found for '{source_file}'.\n"
        )

    context += f"\nNote: Searched for test files named: {', '.join(test_patterns)}\n"
    return context


@srv._tool()
def find_dead_code(symbol: str, anchor_file: str) -> str:
    """
    Given a symbol and its defining file, determines whether anything in the codebase
    depends on it. A symbol with no consumers, callers, or parallel implementations
    is a strong candidate for removal.

    This inverts analyze_blast_radius: instead of cataloguing the blast radius, it
    explicitly reports when the blast radius is empty — with a clear verdict.

    Inputs:
      symbol      — the function, hook, type, or constant being investigated
      anchor_file — the file where the symbol is defined (e.g. 'edit-ticket-items.ts')

    Output: Either a summary of what references the symbol (proving it's alive) or an
    explicit "dead code candidate" verdict with the empty category list as evidence.
    """
    print(f"\n[MCP] find_dead_code: symbol='{symbol}' anchor='{anchor_file}'")
    # Files importing the anchor, computed once (B-037).
    texts = srv._texts_by_file()
    importers, _ = srv._import_relations(anchor_file, texts)

    # Shared RTR surface (ADR-023 §1) instead of raw t1+t2 FAISS: resolved
    # call-graph callers now reach the dead-code scan, so references visible only
    # through the graph are no longer mistaken for absence of a reference.
    _dc_chunks = srv._search(f"Usage and consumption of {symbol}", top_n=30)

    seen_files: set[str] = set()
    callers: list[str] = []      # imports anchor + references symbol
    consumers: list[str] = []    # references symbol without direct import
    parallels: list[str] = []    # imports anchor but doesn't reference symbol

    for c in _dc_chunks:
        file_path = c.file
        if file_path in seen_files: continue
        seen_files.add(file_path)

        if srv._is_anchor_path(anchor_file, file_path): continue   # skip the defining file

        file_full = texts.get(file_path, c.text)

        imports_anchor = file_path in importers
        has_symbol = symbol in file_full

        snippet = c.text[:120].replace('\n', ' ').strip() + "..."
        entry = f"- {file_path} ({srv.get_clean_scope({'scope': c.scope, 'text': c.text, 'file': c.file})})\n  [Snippet]: {snippet}\n\n"

        if imports_anchor and has_symbol:
            callers.append(entry)
        elif has_symbol:
            consumers.append(entry)
        elif imports_anchor:
            parallels.append(entry)

    # Exhaustive import sweep to catch callers FAISS ranking missed
    for file_path in sorted(importers - seen_files):
        if file_path not in texts: continue     # an edge left by a file no longer indexed
        if srv._is_anchor_path(anchor_file, file_path): continue
        seen_files.add(file_path)
        file_full = texts[file_path]
        snippet = file_full[:120].replace('\n', ' ').strip() + "..."
        entry = f"- {file_path}\n  [Snippet]: {snippet}\n\n"
        if symbol in file_full:
            callers.append(entry)
        else:
            parallels.append(entry)

    # --- ADR-017 §7 edge-aware three-state verdict ---
    # Safe direction: deletion is the one verdict whose wrong answer destroys data,
    # so ANY candidate (unresolved) reference BLOCKS "dead" — it downgrades to
    # INSUFFICIENT ("not provably dead"), never a green light.
    verified_callers, candidate_callers = srv._caller_evidence(symbol, anchor_file)
    text_alive = bool(callers or consumers)
    edge_alive = bool(verified_callers)

    context = f"--- DEAD CODE ANALYSIS ---\n\nSYMBOL: {symbol} | ANCHOR: {anchor_file}\n\n"

    if text_alive or edge_alive:
        context += "✅ VERDICT: SYMBOL IS REFERENCED [VERIFIED]\n"
        context += (f"  `{symbol}` has {len(callers)} textual caller(s), "
                    f"{len(consumers)} consumer(s), and {len(verified_callers)} "
                    f"resolved call-graph reference(s).\n\n")
    elif candidate_callers:
        context += "🟡 VERDICT: NOT PROVABLY DEAD [INSUFFICIENT]\n"
        context += (f"  No resolved reference to `{symbol}` was found, but "
                    f"{len(candidate_callers)} unverified (candidate) reference(s) "
                    f"exist — deletion is unsafe until they are checked. Run "
                    f"verify_candidate_edges('{symbol}', '{anchor_file}').\n\n")
    else:
        context += "🔴 VERDICT: DEAD CODE CANDIDATE [VERIFIED]\n"
        context += f"  No callers, consumers, or call-graph references of `{symbol}` were found outside `{anchor_file}`.\n"
        if parallels:
            context += f"  ({len(parallels)} file(s) import the anchor but do not reference `{symbol}`.)\n"
        context += "\n"

    context += f"1. CALLERS (import anchor + reference `{symbol}`):\n"
    context += "".join(callers) if callers else "  [None found]\n\n"

    context += f"2. CONSUMERS (reference `{symbol}` without direct anchor import):\n"
    context += "".join(consumers) if consumers else "  [None found]\n\n"

    context += "3. PARALLEL (import anchor, no symbol reference):\n"
    context += "".join(parallels) if parallels else "  [None found]\n\n"

    context += "4. RESOLVED CALL-GRAPH REFERENCES (verified edges):\n"
    if verified_callers:
        context += "".join(f"- {n.fqn}\n  [File]: {n.file_path}\n" for n in verified_callers) + "\n"
    else:
        context += "  [None found]\n\n"

    if candidate_callers:
        context += "5. UNVERIFIED REFERENCES (candidate edges — block deletion):\n"
        context += "".join(f"- {n.fqn}\n  [File]: {n.file_path}\n" for n in candidate_callers) + "\n"

    return context


@srv._tool()
def verify_candidate_edges(symbol: str, anchor_file: str = "") -> str:
    """
    The second pass behind an ADVISORY / INSUFFICIENT verdict (ADR-017 §7.1).

    When analyze_blast_radius or find_dead_code reports *unverified (candidate)*
    references — name-based edges the resolver could not confirm — call this to get
    the actual code behind each one, so YOU can confirm or dismiss it before any
    irreversible action (e.g. deleting a symbol find_dead_code could not clear).

    This tool does ZERO resolution of its own: it fetches each candidate caller's
    source snippet and hands it to you, the verifier. Advisory evidence is enough
    for estimation; this is the opt-in confirmation step.

    Inputs:
      symbol      — the symbol whose candidate references you want to inspect
      anchor_file — (optional) the defining file, to disambiguate same-named symbols

    Output: one entry per candidate edge — (caller FQN, file:line) + code snippet.
    """
    print(f"\n[MCP] verify_candidate_edges: symbol='{symbol}' anchor='{anchor_file}'")
    db = srv._db()
    verified_callers, candidate_callers = srv._caller_evidence(symbol, anchor_file)

    context = f"--- CANDIDATE EDGE VERIFICATION: {symbol} ---\n\n"
    if not candidate_callers:
        context += ("✅ No candidate (unresolved) references to verify — "
                    f"`{symbol}` has {len(verified_callers)} resolved reference(s).\n")
        return context

    context += (f"{len(candidate_callers)} unverified reference(s). Inspect each snippet "
                f"and decide whether it is a real use of `{symbol}`:\n\n")
    for node in candidate_callers:
        sym = db.get_symbol(node.fqn)
        snippet = (sym.text if sym and sym.text else "").strip()
        if len(snippet) > 400:
            snippet = snippet[:400] + " …"
        loc = f"{node.file_path}:{node.start_line}" if node.start_line else str(node.file_path)
        context += f"- {node.fqn}\n  [Location]: {loc}\n  [Snippet]:\n{snippet or '  <source unavailable>'}\n\n"

    return context


@srv._tool()
def find_unabstracted_collection_reads(collection_name: str, canonical_symbols_csv: str) -> str:
    """
    Given a Firestore collection name, finds every place it is READ without going through
    the canonical abstraction layer.

    Use this to enforce "all reads of X must go through Y" rules. It is more precise than
    manually chaining trace_data_flow + detect_pattern_violations: it focuses on reads only
    and cross-references the approved abstraction entry points automatically.

    Inputs:
      collection_name       — Firestore collection (e.g. 'aggregatedInventory')
      canonical_symbols_csv — comma-separated approved abstraction entry points
                              (e.g. 'useAggregatedInventory, getAggregatedInventory')

    Output tiers:
      Compliant  — reads through a canonical symbol
      Violation  — direct Firestore reads bypassing abstraction (flagged with layer label)
      Ambiguous  — reads through an intermediate variable that can't be statically resolved
    """
    print(f"\n[MCP] find_unabstracted_collection_reads: collection='{collection_name}'")
    canonical_symbols = [s.strip() for s in canonical_symbols_csv.split(',') if s.strip()]

    # Warn if caller supplied write-path symbols instead of read-path abstractions.
    # This tool enforces "reads must go through Y" — canonical symbols should be hooks or
    # getters (e.g. useAggregatedInventory, getAggregatedInventory), not writers.
    _WRITE_VERB_PREFIXES = ('write', 'set', 'update', 'delete', 'add', 'save', 'commit', 'put')
    _write_canon = [s for s in canonical_symbols if s.lower().startswith(_WRITE_VERB_PREFIXES)]
    _canon_warning = ""
    if _write_canon:
        _canon_warning = (
            f"⚠️  INPUT WARNING: canonical symbol(s) [{', '.join(_write_canon)}] appear to be "
            f"write-path functions, not read-path abstractions.\n"
            f"   This tool enforces 'reads must go through Y'. Canonical symbols should be hooks "
            f"or getters (e.g. 'useAggregatedInventory', 'getAggregatedInventory').\n"
            f"   Results below may be misleading — cloud functions that write to the collection "
            f"will appear as violations even though they are the canonical write path.\n\n"
        )

    # Direct Firestore read patterns referencing this specific collection
    _DIRECT_READ_RE = re.compile(
        rf"collection\s*\([^)]*['\"]{{0,1}}{re.escape(collection_name)}['\"]{{0,1}}"
        rf"|getDocs\s*\([^)]*{re.escape(collection_name)}"
        rf"|getDoc\s*\([^)]*{re.escape(collection_name)}"
        rf"|query\s*\([^)]*{re.escape(collection_name)}"
        rf"|onSnapshot\s*\([^)]*{re.escape(collection_name)}",
        re.IGNORECASE,
    )
    # Indirect: variable assigned a collection() call (static resolution not possible)
    _INDIRECT_READ_RE = re.compile(
        r"(?:const|let|var)\s+\w+\s*=\s*collection\s*\(",
        re.IGNORECASE,
    )
    # Write detection to filter out write-only files
    _WRITE_RE = re.compile(
        r"(\w*(?:transaction|batch|db|firestore|admin|ref|tx))\.(set|add|update)\(",
        re.IGNORECASE,
    )

    # Shared RTR surface (ADR-023 §1) instead of raw t1+t2 FAISS.
    _ur_chunks = srv._search(
        f"reading from {collection_name} collection Firestore query get", top_n=40
    )

    seen_files: set[str] = set()
    compliant_data: list[str] = []
    violation_data: list[str] = []
    ambiguous_data: list[str] = []

    for c in _ur_chunks:
        if collection_name not in c.text: continue

        file_path = c.file
        if file_path in seen_files: continue
        seen_files.add(file_path)

        file_full = "".join(d['text'] + "\n" for d in srv._index().doc_store.docs.values() if d['file'] == file_path)
        if collection_name not in file_full: continue

        layer = srv._detect_layer(file_path, file_full)
        has_canonical = any(sym in file_full for sym in canonical_symbols)
        used_canonical = [sym for sym in canonical_symbols if sym in file_full]
        has_direct_read = bool(_DIRECT_READ_RE.search(file_full))
        has_indirect = bool(_INDIRECT_READ_RE.search(file_full))
        # Skip write-only producers — they're not reads
        is_write_only = bool(_WRITE_RE.search(file_full)) and not has_direct_read and not has_canonical and not has_indirect

        if is_write_only:
            continue

        snippet = c.text[:120].replace('\n', ' ').strip() + "..."
        clean_scope = srv.get_clean_scope({'scope': c.scope, 'text': c.text, 'file': c.file})

        if has_canonical and not has_direct_read:
            compliant_data.append(
                f"- [{layer}] {file_path} ({clean_scope})\n"
                f"  [Via]: {', '.join(used_canonical)}\n"
                f"  [Snippet]: {snippet}\n\n"
            )
        elif has_direct_read and has_canonical:
            # Both present — partial compliance, flag it
            violation_data.append(
                f"- [{layer}] {file_path} ({clean_scope})\n"
                f"  [Reason]: Direct read AND canonical symbol both present — partial compliance\n"
                f"  [Via canonical]: {', '.join(used_canonical)}\n"
                f"  [Snippet]: {snippet}\n\n"
            )
        elif has_direct_read:
            violation_data.append(
                f"- [{layer}] {file_path} ({clean_scope})\n"
                f"  [Reason]: Direct Firestore read of `{collection_name}` without canonical symbol\n"
                f"  [Snippet]: {snippet}\n\n"
            )
        elif has_indirect and not has_canonical:
            ambiguous_data.append(
                f"- [{layer}] {file_path} ({clean_scope})\n"
                f"  [Reason]: Reads via intermediate variable — abstraction compliance unverifiable\n"
                f"  [Snippet]: {snippet}\n\n"
            )

    context = (
        f"--- UNABSTRACTED COLLECTION READ ANALYSIS ---\n\n"
        f"COLLECTION: {collection_name}\n"
        f"CANONICAL:  {canonical_symbols_csv}\n\n"
        f"{_canon_warning}"
    )
    context += "1. COMPLIANT (reads through canonical abstraction):\n"
    context += "".join(compliant_data) if compliant_data else "  [None found]\n\n"
    context += "2. VIOLATIONS (direct reads bypassing abstraction):\n"
    context += "".join(violation_data) if violation_data else "  [None — no violations detected]\n\n"
    context += "3. AMBIGUOUS (indirect reads — compliance unverifiable):\n"
    context += "".join(ambiguous_data) if ambiguous_data else "  [None]\n\n"

    return context


@srv._tool()
def map_module_communities(target_path: str = "", min_community_size: int = 3,
                           suggest_splits: bool = False) -> str:
    """Map the codebase into natural module communities and flag god-objects.

    WHEN TO CALL: the user asks how the codebase is *structured*, which classes
    have grown too large, where to split a module, or what the high-coupling
    chokepoints are. Complements analyze_blast_radius (single-symbol impact) and
    investigate_architecture (narrative) with a whole-graph structural view.

    By default returns a DESCRIPTIVE report: community map (labeled, raw cohesion)
    and god-objects (betweenness + fan-in/out + communities spanned). Pass
    suggest_splits=True to ALSO emit proposed module decompositions — each stamped
    '[HEURISTIC — unverified]'. Also writes the DSM view to
    .code-index/architecture_matrix.html when the visualization layer is available.

    Nodes are this repo's symbols and files only; calls and imports that resolve
    outside the repo are left out.

    Inputs:
      target_path        — optional subtree to scope analysis to (e.g. 'src/'); empty = whole graph.
      min_community_size — communities smaller than this are omitted from the body (still counted).
      suggest_splits     — when True, also emit heuristic module-split proposals.

    NOTE: this is an EXPLORATORY structural view, not a verified accuracy claim.
    A measured quality bar for this output is deferred to ADR-008.
    """
    print(f"\n[MCP] map_module_communities: path='{target_path}' "
          f"min_size={min_community_size} splits={suggest_splits}")
    import os
    from db import CodeDB
    import graph_analytics
    from graph_report import render_report

    INDEX_DIR = srv._require_built_index("map_module_communities")
    db_path = os.path.join(INDEX_DIR, "graph.db")

    with CodeDB(db_path) as db:
        analysis = graph_analytics.analyze(
            db, target_path=target_path, include_splits=suggest_splits
        )
        report = render_report(
            analysis, target_path=target_path, min_community_size=min_community_size
        )
        # DSM visualization is a side-effect (ADR-006 §3, Phase 3). Guard the import
        # so this tool is fully functional before the viz layer lands, and lights up
        # automatically once src/graph_viz.py exists.
        try:
            from graph_viz import render_dsm
            dsm_path = render_dsm(
                analysis, db,
                out_path=os.path.join(INDEX_DIR, "architecture_matrix.html"),
            )
            report += (
                "\n---\n\n**Design Structure Matrix** written to "
                f"`{dsm_path}` — open in a browser for the interactive coupling matrix.\n"
            )
        except ImportError:
            report += "\n---\n\n_DSM visualization pending (ADR-006 Phase 3)._\n"

    return report
