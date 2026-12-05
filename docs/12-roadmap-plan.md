# 12 — Roadmap & Implementation Plan

## 1. Tổng quan 5 phase / 8 tuần

| Phase | Tuần | Deliverable | Exit criteria |
|---|---|---|---|
| **0 — Scaffold (giants-first)** | 0 | Repo structure, CI, docker-compose chạy SearXNG+crawl4ai+PG+Redis (dựng giants trước), health endpoints | `docker compose up` → `/readyz` 200; `GET searxng/search?format=json` trả JSON |
| **1 — MVP Search** | 1–2 | `/v1/search` + `/v1/answer` (JSON+SSE), SearXNG adapter (1 call), merge+score, scrape trafilatura→crawl4ai, CLI | Quick answer p50 ≤ 8s, có citation |
| **2 — Quality & UI** | 3–4 | Reranker, cache 2 tầng, engine health + hot config, Web UI Next.js, SSE `engine_done` | Raw p95 ≤ 2.5s, cache hit ≥ 30%, UI demo được |
| **3 — Deep Research & MCP** | 5–6 | Deep research loop, `/v1/research`, MCP server 4 tools, auth + API keys, rate limit | Deep report 30–180s có 10+ citation; MCP chạy với Claude Desktop |
| **4 — Hardening** | 7–8 | SSRF suite, k6 load test, observability (OTel+Prometheus+Langfuse), eval harness, docs hoàn thiện | KPI đạt (bảng §3), security checklist pass |
| **5 — Institutional Release (v1.0.0)** | 9 | 5-Wave Deep Audit, BCTC Forensics theo ngành (CAMELS/Margin/BĐS), Quantitative Technicals, 19 Engines, 40 Golden Evals | 333 unit tests pass, 0 ruff/bandit issues, Next.js build clean |
| **6 — Readiness cho hệ thống bên ngoài** | Xong phần repo này (v2.0.0); còn tích hợp thật ở phía hệ thống gọi tới và đo trên Postgres, Linux | Bảo mật, liêm chính dữ liệu, tải, quan sát, vận hành và CI trước khi một hệ thống bên ngoài dùng thật; hợp đồng ở [15-integration-guide.md](15-integration-guide.md) |
| **7 — Web UI Tin tức + TTS tiếng Việt (v2.2.0)** | ✅ Hoàn tất 2026-11-11 | Tab Tin tức 6 mục (google_news + `when:Nd` thật) + đọc máy vi-VN (Web Speech API), `safeHref` mọi href từ payload; plan ở [16-web-ui-news-tts.md](16-web-ui-news-tts.md) | `npm run typecheck` + `build` PASS; backend suite 100%; audit vòng 5 (QA + AI/TTS) PASS |
| **9 — v2.4.0 Global Deep Search (docs/19)** | ✅ Hoàn tất 2026-11-12 | 7 engine toàn cầu keyless mới (HN, StackExchange, Bluesky, OpenAlex, Crossref, Europe PMC, GDELT) + searxng bật thêm 16 engine + lang EN end-to-end + `deep` fan-out mọi engine; plan ở [19-global-deep-search-v2.4.md](19-global-deep-search-v2.4.md) | full pytest xanh; 25 test mới; frontend typecheck/build xanh; self-audit 8-lens clean |
| **8 — v2.3.0 feature roadmap (docs/18)** | ✅ Hoàn tất 2026-11-12 | dictation vi-VN + tab Deep Research (SSE) + `POST /v1/fa/compare` + `POST /v1/market/ohlcv` (biểu đồ nến lightweight-charts@5.3.0) + watchlist/alerts poll-on-demand + podcast bản tin VoiceStudio; plan ở [18-feature-roadmap-v2.3.md](18-feature-roadmap-v2.3.md) | full pytest xanh; ruff/bandit/mypy sạch; frontend 49 vitest + tsc + build xanh; 3 vòng audit 8-lens PASS, hết P0/P1/P2 (docs/18 §8) |
| **10 — Research landscape + wave P0 retrieval quality (docs/20, docs/21)** | ✅ v2.5.0 Hoàn tất 2026-11-13 | Nghiên cứu công trình search/RAG 2026 + open-source + sản phẩm thương mại; đề xuất P0 (v2.5: RRF fusion, BGE reranker local, query expansion, citation entailment, follow-ups, custom boosts, agent API fields, eval v2) → P1 (v2.6: IRCoT loop, adaptive router, late chunking, hybrid sparse, memory, Spaces, map/crawl, freshness decay) → P2 (v3: ColPali, KG, vi-first NLP, online eval, voice, structured output, source tiers); P0 đã triển khai thành v2.5.0: RRF fusion + BGE reranker local + query expansion + claim-level citation check + follow-ups + per-key boosts + agent extras + eval v2 (docs/21); P1 thành v2.6.0 (docs/22); P2 thành v3.0.0 (docs/24); còn backlog P3 ở [20-research-landscape-and-future-roadmap.md](20-research-landscape-and-future-roadmap.md) | full pytest xanh (37 test v2.5 mới); ruff/bandit/mypy clean; frontend 49 vitest + tsc + build xanh |

## 2. Task breakdown chi tiết

### Phase 0 — Scaffold (tuần 0) — ✅ HOÀN TẤT
- [x] Monorepo: `api/` (FastAPI), `frontend/` (Next.js), `deploy/`, `docs/`
- [x] docker-compose (searxng + crawl4ai + pg + redis, mem_limits dev 16GB) + searxng settings (formats json) + .env.example
- [x] CI: lint + unit + security scan
- [x] `/healthz`, `/readyz`, cấu trúc settings (pydantic-settings)
- [x] Alembic init + schema v1 (bảng engines, queries, search_results)

**Trạng thái verify (local, không có Docker):**

| Hạng mục | Lệnh | Kết quả |
|---|---|---|
| Unit test | `pytest -q` | 23 passed |
| Lint | `ruff check .` | All checks passed |
| Format | `ruff format --check .` | 31 files already formatted |
| Security scan | `bandit -q -r app -x tests` | 0 issue (exit 0) |
| Frontend typecheck | `npm run typecheck` | exit 0 |
| Frontend build | `npm run build` | exit 0 (Next.js 15, 4 static pages) |

> Exit criteria `docker compose up` → `/readyz` 200 chưa verify được trên máy dev (không có Docker Desktop);
> sẽ được xác nhận qua CI và trên máy có Docker. Phần `GET searxng/search?format=json` đã cấu hình sẵn
> trong `deploy/searxng/settings.yml` (`formats: [html, json]`).

### Phase 1 — MVP (tuần 1–2) — ✅ HOÀN TẤT
- [x] SearXNG adapter (async httpx, timeout 3s, retry 1; 403 = config error không retry)
- [x] Engine registry (config từ DB + env) — Phase 1: env-based, interface sẵn sàng cắm DB ở Phase 2
- [x] Merger: canonicalize, dedupe, consensus, diversity cap
- [x] Scoring v1: keyword (BM25-lite prefix-match) + consensus + engine_weight + freshness + snippet_quality
- [x] Scraper: trafilatura in-process → crawl4ai service fallback → jina reader (nếu có key), SSRF guard v1 (scheme/userinfo/DNS/private-IP/IPv4-mapped-IPv6), robots.txt, cap 5MB, redirect re-check mỗi hop
- [x] Chunking 512/64 heading-aware + LLM answer với citation prompt + post-validate citations
- [x] `/v1/search`, `/v1/answer` (JSON + SSE: status/engine_done/sources/token/citations/done), error model RFC 7807-ish
- [x] CLI: `metasearch search "query"`, `metasearch answer "query" [--stream]` (gọi REST API)
- [x] Unit tests core modules

**Trạng thái verify (local, không có Docker):**

| Hạng mục | Lệnh | Kết quả |
|---|---|---|
| Unit test | `pytest -q` | 91 passed (từ 23 ở Phase 0) |
| Lint | `ruff check .` + `ruff format --check .` | All checks passed, 60 files formatted |
| Security scan | `bandit -q -r app -x tests` | 0 issue (exit 0) |
| Smoke test live | uvicorn + curl /healthz, /v1/meta, /v1/engines, /v1/search, /v1/answer SSE | Graceful degradation đúng: 503 `no_results` + `engines_status` khi SearXNG vắng mặt; SSE event `status`/`error` đúng format; error model chuẩn |

> Ghi chú triển khai: LLM gateway streaming qua httpx thuần (OpenAI-compatible + Anthropic), không thêm SDK; persist best-effort fire-and-forget (không bao giờ fail request); rerank heuristic-first để sẵn trong `scoring.heuristic_chunk_score`.

### Phase 2 — Quality & UI (tuần 3–4) — ✅ HOÀN TẤT
- [x] Rerank heuristic-first (0ms) + tuỳ chọn int8 ONNX (`RERANKER=onnx`, lazy-load, `ONNX_RERANKER_DIR`) + tuỳ chọn Jina API (`RERANKER=api`) + fallback giữ thứ tự heuristic khi lỗi/thiếu dependency
- [x] Cache L1 Redis (exact): `sr:` search 30m (news 15m), `an:` answer 2h, `pg:` page 12h + L2 semantic (pgvector, cosine > 0.92, chỉ answer, replay có citation) + negative cache Redis (fallback in-memory khi Redis chết)
- [x] Engine health tracking (window/phút) + auto-disable sau 3 lỗi liên tiếp + recovery probe mỗi 5 phút (worker) + `PATCH /v1/engines/{id}` hot config (Postgres-backed, fallback in-memory khi DB chết) + `GET /v1/engines/health`
- [x] SSE events đầy đủ (`status`, `engine_done`, `sources`, `token`, `citations`, `done`) — có từ Phase 1, kiểm chứng thêm event `cached`
- [x] Web UI Next.js: search box, 2 mode (Trả lời AI stream / Tìm kiếm raw), streaming answer, sources panel, citations hover + click, engine chips, cached badge
- [x] SimHash near-duplicate filter (64-bit, Hamming ≤ 3, fold engines signals vào bản chính)
- [x] Tavily adapter (fallback khi SearXNG bị block — recommendation) + `/v1/queries/{id}` debug endpoint
- [x] Integration tests với compose — script chuẩn bị sẵn (`METASEARCH_INTEGRATION=1 pytest tests/integration`), chạy trên máy có Docker

**Trạng thái verify (local, không có Docker):**

| Hạng mục | Lệnh | Kết quả |
|---|---|---|
| Unit test | `pytest -q` | 138 passed (từ 91 ở Phase 1) |
| Lint | `ruff check .` + `ruff format --check .` | All checks passed |
| Security scan | `bandit -q -r app -x tests` | 0 issue (exit 0) |
| Frontend | `npm run typecheck` + `npm run build` | exit 0, First Load JS 105 kB |
| Smoke test live | uvicorn + curl engines/PATCH/health/search | Hot config hiệu lực ngay (PATCH weight 1.5), health tracking ghi nhận failure thực (failures=1, success_rate=0), PATCH engine lạ → 404, DB chết → fallback in-memory vẫn chạy |

> Recommendation đã xử lý: Tavily adapter ✓ · negative cache Redis ✓ · SSE client dùng fetch-stream (EventSource không hỗ trợ POST) ✓ · compose env fix `NEXT_PUBLIC_API_BASE_URL` ✓.
> **Recommendation bổ sung (đã xử lý sau Phase 2):**
> - ✅ **Pin-IP connector** (đẩy từ Phase 4 lên sớm): `app/extraction/pinning.py` — mỗi hop fetch scrape/robots connect thẳng vào IP đã validate qua SSRF guard, giữ `Host` header + TLS SNI (`sni_hostname` extension của httpcore) → đóng cửa sổ DNS rebinding. Redirect hop nào cũng re-resolve + re-pin.
> - ✅ **tiktoken token counting** (tuỳ chọn): `app/llm/tokens.py` + `CONTEXT_TOKENIZER=tiktoken` + `pip install '.[tokens]'`; budget context đổi tên `ANSWER_CONTEXT_BUDGET` (đơn vị words hoặc tokens theo tokenizer); fallback words tự động khi thiếu package/offline.
> - ⏳ Verify Docker: máy dev không có Docker (`docker: command not found`); 8 integration tests sẵn sàng chạy khi có stack (`METASEARCH_INTEGRATION=1 pytest tests/integration`).
> **Audit chuyên sâu 3 góc nhìn (sau recommendation):**
> - 🔒 Security: **CORS thiếu hoàn toàn** (Web UI browser bị block cross-origin) → thêm `CORSMiddleware` + `CORS_ORIGINS`; crawl4ai/jina response chưa cap → `_cap()` theo `max_scrape_bytes`; robots fail-open verified an toàn (main fetch chặn riêng).
> - ⚡ Concurrency: answer JSON path delay ~3s khi DB chết (persist awaited vì FK) → persist + semantic-cache viết trong **1 background task có thứ tự** (FK đúng, client không chờ); LLMGateway dùng lại shared HTTP pool; DB pool 5+5 → 10+10 chống cạn khi fan-out + persist chạy đồng thời.
> - 📐 Correctness: answer cache key thiếu search params (spec: `an:{sha1(query+model+params)}`) → thêm k/categories/freshness; frontend SSE flush frame cuối; README fix `language` → `lang`.
> - Tests: 151 → **174 passed** (+23: CORS ×4, RobotsCache ×8, page-cache roundtrip, negative-cache qua Redis flag, worker probe ×4, queries 400, cache-key semantics ×4).

### Bổ sung sau audit: observability + common error + performance (không thuộc phase)

- **Grafana + Prometheus thật** (trước đây chỉ 2 service rỗng trong compose): `deploy/prometheus/prometheus.yml` scrape `api:8000/metrics`; `deploy/grafana/` provisioning datasource + dashboard 8 panel (readiness, RPS, error %, cache-hit % theo KPI ≥ 40, HTTP p50/p95 theo KPI search p95 ≤ 2.5s, engine calls/latency, LLM tokens + cost). Bật: `docker compose --profile observability up -d` → `localhost:3001`.
- **Common error phía client**: `frontend/lib/api.ts` thêm class `ApiError {code, status}` map 1-1 với error model backend (`core/errors.py`); `page.tsx` hiển thị `[code] message`; SSE `error` event truyền cả code.
- **Performance test thật** (`api/scripts/perf_load.py`, không cần Docker — fake SearXNG local + uvicorn in-process):

| Scenario | p50 | p95 | p99 | errors |
|---|---|---|---|---|
| Micro: merge+score 500 raws | 57.8ms | — | — | — |
| Micro: SimHash ×300 | 14.7ms | — | — | — |
| Micro: canonicalize ×5000 | 39.1ms | — | — | — |
| GET /healthz (c=20, n=400) | 69ms | 224ms | 618ms | 0 |
| POST /v1/search c=1 | **131ms** | 193ms | 199ms | 0 |
| POST /v1/search c=5 | 677ms | 724ms | 732ms | 0 |
| POST /v1/search c=25 | 3.5s* | 4.3s* | 5.2s* | 0 |

  \* c=25 bị giới hạn bởi fake ThreadingHTTPServer (~7 rps × 25 concurrent = 3.5s queue — client-side queuing, không phải app); SearXNG thật (Go) sẽ không có trần này. k6 script cho stack thật: `deploy/k6/load-test.js` (thresholds theo KPI docs/12 §3).

- **Performance test tìm ra 1 bug resilience thật**: Postgres partition (connect bị DROP, không refused) → `record_result` awaited trong critical path chờ asyncpg timeout 3s → pending connects bão hòa pool → **pool timeout 30s, p50 30s, 132/200 requests lỗi**. Fixes: (1) mọi DB op của `DbEngineStore` bounded bởi `ENGINE_STORE_DB_TIMEOUT_S=0.5` → fallback in-memory; (2) `pool_timeout=5` thay 30s; (3) setting `ENGINE_STORE_BACKEND=memory` cho dev/perf không DB. Sau fix: 0 errors, không còn treo.
- Repo hygiene: `git status` sạch, `.gitignore` phủ đủ (`__pycache__/`, `.next/`, `*.tsbuildinfo`, `.venv/`...), không artifact nào bị track.

### Phase 3 — Deep Research & MCP (tuần 5–6) — ✅ HOÀN TẤT (v0.5.0)
- [x] Planner (tách sub-queries, JSON schema, heuristic fallback khi LLM lỗi), Executor (thuần async: search+scrape+rerank → ContextPack), Synthesizer (report streaming có citation)
- [x] `/v1/research` async job (202 + in-memory job store, cap 5 job đồng thời) + `GET /v1/research/{id}` + `GET /v1/research/{id}/events` SSE (plan/iteration_start/engine_done/learnings/report_token/citations/done); report persist Answer(kind="research"); budget hard-cap (iterations/time/tokens, `truncated: true` khi dừng sớm)
- [x] LLM Gateway: `complete()` non-streaming + retry 3 lần exponential backoff + task routing (planner/extractor → quick model, report → report model) + cost metering per job
- [x] MCP server (docs/07, layer mỏng gọi REST): 4 tools `web_search` / `web_scrape` / `web_search_and_scrape` / `deep_research` (async, trả research_id + poll_hint) — stdio (`python -m app.mcp`) + streamable HTTP (mount `/mcp` khi `MCP_ENABLED=true`); optional dep `.[mcp]`; tool logic tách `app/mcp/client.py` test được không cần SDK
- [x] Auth: API key `msk_*` (sha256 hash + prefix, cache 60s, fail-closed khi DB chết), sliding-window rate limit Redis ZSET (429 + Retry-After + X-RateLimit-*), role admin/user, CLI `metasearch keys create/list`, migration 0003; `AUTH_ENABLED=true` để bật (mặc định off cho local + Web UI)
- [x] Vertical engines: arXiv (Atom API, defusedxml) + Wikipedia (MediaWiki, theo lang) — chỉ vào fan-out khi request chứa category tương ứng; `engines[]` explicit override

**Trạng thái verify (local, không có Docker):**

| Hạng mục | Lệnh | Kết quả |
|---|---|---|
| Unit test | `pytest -q` | 215 passed + 8 integration (từ 182) |
| Lint | `ruff check` + `ruff format --check` | All clean |
| Security | `bandit -q -r app -x tests` | 0 issue (defusedxml cho arXiv Atom) |
| Smoke live | uvicorn: auth bật → 401 chuẩn; research 202 → job running → SSE events; LLM none → planner fallback + error event đúng format | ✓ |

### Phase 4 — Hardening & AI SOTA Upgrades — ✅ v0.7.0 hoàn tất
- [x] Eval harness: `api/evals/golden.json` (mở rộng 40 query đa miền EN+VI: developer, academic, social, reference, financial, fengshui, security) + `api/scripts/eval_run.py` (hit@5, answer_rate, citation_accuracy, `--judge-faithfulness`, `--concurrency`)
- [x] Dream-RSI Offline Replay Simulator (`app/orchestration/simulator.py` + `eval_run.py --replay-from-db`): mô phỏng replay world model không tốn chi phí API/mạng ngoài từ lịch sử DB
- [x] Harness² Domain Scaffolding (`app/orchestration/research.py`): adaptive domain-specific research profiles (`developer`, `academic`, `comparative`, `financial`, `news`, `fengshui`, `health`, `general`) + contrastive gap follow-ups
- [x] 14/14 Vertical engines hoàn tất (tổng 19 engines): arXiv, Wikipedia, StackOverflow, Reddit, GitHub, PubMed, HuggingFace, SemanticScholar, Yahoo Finance, SEC EDGAR, Google News, FengShui, VietStock, Stooq
- [x] Durable research job recovery: tự động nạp lại kết quả hoàn thành từ DB khi server restart (`job.id == research_id`)
- [x] MCP Ecosystem Support (OpenAI Codex, Claude Code, Cursor, Windsurf, Claude Desktop)
- [x] Langfuse LLM tracing (optional, httpx thuần không SDK): `LANGFUSE_HOST`/`PUBLIC_KEY`/`SECRET_KEY` → trace per LLM call fire-and-forget
- [x] OTel tracing (optional `.[otel]`): FastAPI + httpx instrumentation, `OTEL_ENABLED=true` + `OTEL_*` env
- [x] SSRF suite hoàn chỉnh: pin-IP (`Connection: close`) cho direct fetch + re-check SSRF `resolve_and_check(target_url)` trước khi leo thang sang crawl4ai/jina service tier + Wikipedia `_LANG_RE` guard
- [x] k6 script chuẩn bị sẵn (`deploy/k6/load-test.js`, thresholds theo KPI) — **cần chạy trên máy có Docker** (`docker compose up` + `k6 run`)

### Phase 5 — Institutional Financial Forensics, Quantitative Technicals & 5-Wave Deep Audit (v1.0.0) — ✅ HOÀN TẤT
- [x] **Wave 1 — Core Infrastructure, Security, Persistence & Resilience**:
  - Sửa lỗi đệ quy MCP tools (`app/mcp/server.py` ủy quyền sang `mcp_client`).
  - Bảo mật RBAC `Depends(require_admin)` cho `PATCH /v1/engines/{id}` và `POST /v1/digests/scan`; bounded `_key_cache`, Redis sliding-window TTL `window_s + 1`, trả `X-RateLimit-Remaining`, ghi nhận `HTTP_REQUESTS` & `HTTP_LATENCY`.
  - Đồng bộ `DbEngineStore._record_db` (`consecutive_failures` + `_fallback`), sửa lỗi FK `persist_report` (`job.id == research_id` + `_resolve_valid_chunk_ids`), gộp transaction `_persist_search_all`, chống nhân bản `ChunkRow`, in-memory fallback `_memory_posts` cho `AutomatedScanner`.
- [x] **Wave 2 — Retrieval Pipeline, Smart Category Routing, Merger, Scoring & Deep Research**:
  - Tự động suy luận chuyên ngành `infer_categories_from_query` khi `categories == ["general"]`.
  - Điền bảng `_TRUSTED_DOMAINS` (`domain_authority`) và nâng `snippet_quality = 0.95` cho báo cáo bảng/số liệu định lượng; `diversity_cap` cấp tối đa 4 kết quả/domain cho `viet_stock`, `stooq`, `fengshui`, `sec_edgar`.
  - Bảo toàn dữ liệu định lượng trong `AnswerPipeline._score_chunks`; song song hóa `ResearchPipeline._execute_iteration` bằng `asyncio.gather`, giữ tối đa 3 chunks/URL mới trong `ContextPack.merge`.
- [x] **Wave 3 — Institutional Financial Forensics & Quantitative Technical Analysis**:
  - Phân nhánh mô hình pháp y BCTC theo đặc thù ngành (`banking`, `securities`, `real_estate`, `manufacturing`):
    - **Ngân hàng (CAMELS / Basel II-III)**: CAR, NPL, Nợ nhóm 2, LLR, NIM, CASA, LDR, CIR (`VCB`, `TCB`, `MBB`, `ACB`).
    - **Chứng khoán**: Margin/VCSH (so với trần 200%), danh mục FVTPL/HTM/AFS, tỷ lệ an toàn tài chính (`SSI`).
    - **Bất động sản & KCN**: Người mua trả tiền trước / Doanh thu chưa thực hiện, Tồn kho/Tổng tài sản, Tiền mặt/Nợ ngắn hạn (`IDC`, `VHM`).
  - Công thức tường minh `calc_altman_z_score`, `calc_beneish_m_score`, `calc_piotroski_f_score`.
  - Nâng cấp `technical_analysis.py`: `parse_custom_indicator_params` (đọc tham số tùy chỉnh `RSI 9`, `MACD 8 21 5`, `Bollinger 15 2.5`, `ATR 10`, `Stoch 14 3`), **True EMA-based MACD**, **Wilder's RSI**, **Wilder's ATR Trailing Stop (2x)**, **Stochastic (%K, %D)**, **Multi-EMA Ribbon (20/50/200)**, **Fibonacci Golden Pocket (61.8%-65.0%) & Extensions (127.2%, 261.8%)**, **Ichimoku Chikou Span signal**, **Linear Regression Channel ($\pm 2\sigma$, $R^2$)**, và 8 mẫu hình giá/nến nâng cao.
- [x] **Wave 4 — Multi-Engine Adapters Hardening**:
  - Word-boundary regex `\b` cho `viet_stock._extract_tickers` và `stooq._extract_stooq_symbol` (loại bỏ hoàn toàn false positive trên từ tiếng Anh thông thường).
  - Mở rộng `VIET_STOCKS_DB` (14 doanh nghiệp đầu ngành) với chuỗi OHLCV riêng biệt theo từng mã cổ phiếu `_build_stock_ohlcv_series`.
  - Nâng cấp `fengshui.py` với công thức Cung Phi vạn niên `_digital_root`, Tam Hợp / Tứ Hành Xung và tra cứu theo tên Can Chi.
- [x] **Wave 5 — Frontend UX/UI & Eval Harness (40 Golden Queries + Faithfulness Judge)**:
  - Bổ sung hệ thống CSS đầy đủ trong `frontend/app/globals.css`, thanh chọn chuyên ngành `CATEGORY_CHIPS`, render bảng biểu Markdown `<table>` và tiêu đề `<h2>`-`<h4>`.
  - Nâng cấp `eval_run.py` (`--judge-faithfulness`, `--concurrency`) và mở rộng `golden.json` lên 40 golden queries.

**Trạng thái verify mới nhất (v2.6.0; số tại v1.0.0 là 333 passed):**

| Hạng mục | Lệnh | Kết quả |
|---|---|---|
| Backend tests | `pytest -q` | **881 passed** (integration gated bằng `METASEARCH_INTEGRATION=1`) |
| Lint & Format | `ruff check` + `ruff format --check` | **All checks passed** |
| Security scan | `bandit -q -r app -x tests` | **0 issues** (exit 0) |
| Frontend | `npm run test` + `npm run typecheck` + `npm run build` | **vitest 49/49 PASS**, `tsc` exit 0, Next.js build clean |
| Dependency audit | `npm audit --audit-level=high` (cả dev deps) | **0 vulnerabilities** |
| CI | GitHub Actions matrix 3 OS | **13/13 jobs success** (backend ×3, frontend ×3, pipeline gate ×3, gitleaks, promtool, docker smoke, windows scripts) |

## 3. KPI nghiệm thu (từ [01](01-product-requirements.md))

| KPI | Target | Đo bằng |
|---|---|---|
| Quick answer p50 / p95 | ≤ 6s / ≤ 12s | Prometheus histogram |
| Raw search p95 | ≤ 2.5s | Prometheus |
| Citation accuracy | ≥ 90% | Eval harness |
| Faithfulness (RAGAS) | ≥ 0.85 | Eval harness (`--judge-faithfulness`) |
| Cache hit rate | ≥ 40% | Counter |
| Engine success rate | ≥ 95% | Engine health |
| Cost / quick query | ≤ $0.005 | LLM metering |
| RAM stack (dev 16GB) | ≤ 4GB trong WSL2 6GB | `docker stats` |

### Bổ sung sau v2.0.0: Multi-source FA (v2.1.0 — 2026-11-11)

- [x] Thẩm định 21 nguồn FA Việt Nam, plan tích hợp ([15-fa-sources-plan.md](15-fa-sources-plan.md)).
- [x] Adapter trực tiếp (không qua vnstock): SSI (OHLCV), TCBS (ratios), FireAnt (BCTC, JWT) + `FAAggregator` breaker-gated, cross-validate 0.5%, provenance từng field.
- [x] Fallback đồng thời trong `VietStockAdapter`: VNDIRECT chết → SSI; Simplize chết → TCBS/FireAnt; provenance kết quả ghi đúng nguồn thật.
- [ ] Wave 3: cache TTL field-level, batch fetch, FA snapshot; CafeF/VietStock scraper sau khi probe HTML schema thật.

### Bổ sung sau v2.1.0: Web UI Tin tức + TTS tiếng Việt (v2.2.0 — 2026-11-11)

- [x] Tab Tin tức 6 mục preset qua `google_news` + `news: true`; **cửa sổ thời gian do backend map `freshness_days` → `when:{n}d` server-side** (guard end-anchored ASCII; client chỉ gửi param có cấu trúc) — [16-web-ui-news-tts.md](16-web-ui-news-tts.md).
- [x] TTS vi-VN qua Web Speech API (voice stack của OS, free, không egress backend): đọc câu trả lời + cả bản tin/từng tin; UI công khai đúng giọng đang dùng là local hay online (riêng tư); strip markdown/URL/`[n]`, chunk ≤220 ký tự, một speaker tại một thời điểm, generation guard.
- [x] `safeHref()` cho mọi href từ payload; toolbar trung thực về cửa sổ thời gian (phát hiện `when:` nhúng trong truy vấn tự do); `age_s` fallback `published_at` cho tin (/v1/search + /v1/context).
- [x] Process: pre-commit gate kiểm tra `api/uv.lock` khớp version (fail-closed, parser neo đúng section); `clean_workspace` không xoá dữ liệu runtime local (`api/*.db*`, `*.retention`, `api/.env.*`) và skip file bị lock thay vì crash; CI `npm audit` cả dev deps; vitest (16 test) vào frontend matrix 3 OS.
- [x] Audit đối kháng 2 vòng (mỗi vòng 3 expert: perf / quality / data-sec): vòng 1 phát hiện 2 P2 + các P3 → fix hết; vòng 2 xác nhận 8/8 FIXED, verdict **PASS ×3**, không P1/P2 mới. Backend 881 tests + frontend 21 tests xanh; CI 13/13 jobs success.

### VoiceStudio server-side TTS — ✅ đã release trong v2.2.0 (docs/17)

- [x] So sánh VoiceStudio (AGPL-3.0, local OpenAI-compatible `:3900`) với Web Speech API; quyết định: Web Speech giữ mặc định, VoiceStudio là engine tuỳ chọn server-side (full profile, profile `tts` trong compose).
- [x] Backend `/v1/tts/capabilities` + `/v1/tts/synthesize` (proxy, SSRF-safe URL từ env, cap audio, ETag/304); frontend engine picker + `ttsSpeakRemote` (chunk tuần tự, một speaker); 30 backend test + vitest 21.

### v2.3.0 feature roadmap (docs/18 — 2026-11-12) — ✅ HOÀN TẤT

- [x] **A1 dictation vi-VN** (Web Speech SpeechRecognition, mic ở ô tìm kiếm + ô lọc tin; không hỗ trợ → ẩn nút) — `frontend/lib/dictation.ts` + vitest.
- [x] **A2 tab 🔬 Deep Research**: `ResearchPanel.tsx` tiêu thụ `POST /v1/research` + SSE `/events` (re-attach khi rớt kết nối, không nhân đôi report), đọc theo section qua `sectionTTS.ts`.
- [x] **B1 `POST /v1/fa/compare`** (≤5 mã qua FAAggregator chung, per-field provenance, 504 khi hết deadline, per-symbol partial) + tab ⚖️ So sánh mã.
- [x] **B2 `POST /v1/market/ohlcv`** (VNDIRECT primary + SSI fallback; một parser strict dùng chung với search — không bao giờ bịa OHLC/time; thiếu times → 503) + `ChartPanel` bằng `lightweight-charts@5.3.0` pinned (API v5 `addSeries`).
- [x] **C watchlist + alerts poll-on-demand**: model `WatchlistItem` (alembic 0006), CRUD `/v1/watchlist` (per-owner lock + upsert, cap 20), `GET /v1/watchlist/alerts` (Semaphore(4) + cap 30s + partial, baseline không advance khi outcome incomplete); **bỏ background poller** (docs/18 §7.1); memory fallback có re-probe DB throttle 30s.
- [x] **D podcast bản tin** (VoiceStudio only): `POST /v1/podcast/briefing` idempotent theo ngày + single-flight, `/status`, `/latest`, `/feed.xml` (RSS sau auth, enclosure không nhận scheme lạ); file `api/podcast_data/` retention 7 ngày, dọn orphan tmp chỉ khi già >1h.
- [x] **3 vòng audit đối kháng 8 lens** (finance, technical/SA, AI/LLM, QA, auditor/security, data-engineer, dream-rsi, perf): hết P0/P1, mọi P2 đã fix + test (docs/18 §8); full pytest xanh, ruff/bandit/mypy sạch, 49 vitest + tsc + next build xanh, OpenAPI snapshot regen.

### v2.4.0 Global Deep Search (docs/19 — 2026-11-12) — ✅ HOÀN TẤT

- [x] **W1 7 adapter keyless mới** + seed/registry/config (`global_search_mailto`): hackernews, stackexchange, bluesky, openalex, crossref, europepmc, gdelt — helper chung `_http.fetch_json`, `published_at` thật từ payload.
- [x] **W2 SearXNG**: 15 engine thật (audit vòng 9 bỏ 4 tên không tồn tại) trong `deploy/searxng/settings.yml`, `default_lang: auto`, `map_categories` trong adapter (news/social media/it/science).
- [x] **W3 lang end-to-end**: google_news hl/gl/ceid theo lang, gdelt `sourcelang:`, openalex `language:` filter; UI chọn Auto/VI/EN.
- [x] **W4 `deep: true`** trên /v1/search + /v1/answer — fan-out mọi engine; cache key gồm deep; inference thêm social/academic/global-fin terms.
- [x] **W5 UI**: language selector + nút 🌐 Deep.
- [x] **W6 tests**: 25 test `test_global_adapters.py` (parse/filter/lang/freshness/error-kind từng adapter, deep fan-out, inference, searxng map, upgrade-path seed), OpenAPI regen.
- [x] Gates xanh: full pytest, ruff/format/bandit/mypy, vitest 49, tsc, next build.

### Backlog — nghiên cứu & đề xuất (docs/20) — ✅ WAVE P0 (v2.5.0, docs/21) + P1 (v2.6.0, docs/22) + P2 (v3.0.0, docs/24) XONG

- [ ] docs/20 tổng hợp: bài học công trình (late chunking, HyDE, RRF, ColBERT/ColPali, BGE-M3, Self-RAG/Adaptive-RAG, Deep-RAG survey 2026, GraphRAG-Bench, RAGTruth/HHEM, BEIR/MTEB/MIRACL, EACL'26 Vietnamese gap, online eval), open-source (Qdrant/Vespa/Meilisearch/Marqo, RAGFlow/Dify/Onyx, BGE/jina/Voyage/NeMo NIMs, Graphiti/Mem0, Tavily/Exa APIs) và sản phẩm (Perplexity Spaces, Kagi Lenses, Brave Goggles, Exa highlights, OpenAI Deep Research).
- [x] Wave P0 (v2.5.0 — đã triển khai, xem docs/21): P0-1 RRF fusion ở merger.py · P0-2 bge-reranker-v2-m3 local ONNX · P0-3 query expansion + RRF · P0-4 claim-level NLI citation check · P0-5 follow-up suggestions · P0-6 custom boosts theo key (Goggles-lite) · P0-7 agent API fields (contents/highlights/answer) · P0-8 eval harness v2 (BEIR/MIRACL-vi/RAGAS).
- [x] Wave P1 (v2.6.0 — đã triển khai, xem docs/22): P1-1 IRCoT research loop + coverage gate · P1-2 adaptive complexity router · P1-3 late chunking (segment-window + embed_many) · P1-4 hybrid dense+sparse chunk search (tsvector + RRF, POST /v1/hybrid) · P1-5 memory theo key (Mem0-lite, /v1/memory + feedback boosts) · P1-6 Spaces (/v1/spaces + space= trong search/answer) · P1-7 /v1/map + /v1/crawl · P1-8 freshness half-life config.
- [x] Wave P2 (v3.0.0 — đã triển khai, xem docs/24): P2-1 PDF page-level retrieval (pypdf, `## p.N` + vision embed API tuỳ chọn) · P2-2 KG theo Space (LightRAG-lite, `graph/build` + `graph/query`) · P2-3 vi-first BM25 (fold dấu + stopword VI + golden eval VI `golden_v3_vi.json`) · P2-4 online interleaving (hash bucket + cache key theo variant + `/v1/ops/interleave`) · P2-5 personalized podcast theo watchlist · P2-6 structured JSON output (`response_format`, validate bằng jsonschema) · P2-7 domain reputation tiers trên mọi search result.
- [x] v3.1.0 — Lite Web UI trên cùng cổng API (`npm run build:export` → `frontend/out` mount tại `/`, `SERVE_UI`/`UI_STATIC_DIR`, docs/08 §Lite) + job runner không popup (watchdog `-WindowStyle Hidden`, mutex theo port trong `metasearch-lite.ps1`, `open` action) + 2 P3 của docs/24 §8: `graph/build` chạy nền 202 single-flight + `/graph/status`, tokenize kiểm stopword trên token gốc trước fold (không nuốt "cổ"/"thị"). Xem CHANGELOG [3.1.0].
- [x] v3.2.0 — 4-Repo AI Infra Integration + Principal Architect Hardening + Equity Sentiment Engine (docs/25, docs/26, docs/27): `key_validator`/`router`, `compressor`/`CacheAligner`, `One-Skill` (10 skills), `Claude-Mem` 3-layer observations, `omni_channel_equity_sentiment_v2`, 22 boundary hardening findings `F-01..F-22`.
- [x] **v3.3.0 (docs/28 & docs/29 + DEFER-A/B/C + 5-Proposal Convergence & 3-round audit)**: Streaming Rich-Content Web UI (CodeBlock Prism, KaTeX `trust: false`, Mermaid serial DOMPurify, `MAX_FAILED_EMPHASIS=64`, StrictMode gate); `AutomatedScanner` extractive + unified `run_digest` ("Bản tin chung") + UI badge/sort-first; hoàn tất toàn bộ DEFER-A/B/C (`auth`, `admission`, `market` CSV + timeout, `engine_store`, `cache` heap, `podcast`, `spaces` SEC-07 & inflight, `council_usage`, `FA` short-circuit, `persist` rescrape dedup, `sentiment` None-guard/rumor quant/URL sanitize); mở rộng `mypy` toàn bộ `app/` (159 file), bổ sung `test_proposals_wave.py` (`site`, `hybrid`, `worker`, `tracing`, `podcast/personal`, `scheduler`, `sentiment_quant`, `market`), live `^VIX`/`^VIX3M` + Simplize fallback trong `/v1/market/sentiment`, opt-in `SCHEDULER_LLM_SYNTHESIS_ENABLED` cho `run_digest`, và UI parity (`SentimentPanel.tsx`, `SpacesPanel.tsx`, Watchlist Podcast trong `NewsPanel.tsx`, liên kết nhanh từ `ComparePanel.tsx`).
- [x] **v4.0.0 -> v4.4.1 (11/2026)**: Search/Retrieval upgrade + Sentiment Engine v3 + Deep Research v2 & Council Debiasing + 4 Eval suites (docs/31) · External Data Integrations keyless-first 8 GET endpoints + config keys mới (v4.2.0, docs/32) · Lite extraction pipeline (trafilatura → crawl4ai localhost → Jina) + global search: bing_web + 5 vertical Last30Days + 4 adapter Giai đoạn 2 (alpha_vantage/newsapi/openweather/coingecko, v4.3.0 + bổ sung v4.4.1, docs/32) · scanner freshness gate (v4.3.1) · Expert Briefing Engine multi-AI + audio (v4.4.0, docs/33) · v4.4.1: bug sweep từ log Lite (careers IDNA/SSRF, cp1252 logging, /v1/scrape alias url) + UI theme dark/light/system + ThemeToggle + CI coverage parity 84% (xem CHANGELOG.md [4.4.1]).
- [x] **v4.5.0 Trust & Insight layer (docs/34)**: `POST /v1/verify` (kiểm chứng tuyên bố, verdict trung thực + trích dẫn nguyên văn, LLM judge tuỳ chọn fail-open) · `POST /v1/timeline` (dòng thời gian sự kiện chỉ từ nguồn có ngày thật + lăng kính độ phủ) · `POST /v1/search/batch` · MCP `verify_claim`/`event_timeline` · OWASP security headers · tab UI Kiểm chứng & Dòng thời gian · `frontend/DESIGN.md` (chuẩn stitch-skills) + test parity token · fix test bom hẹn giờ.
- [x] **v4.6.0 News-wire precision + TLS policy (docs/35)**: M1 gắn mã có bằng chứng (geo guard, mã chỉ số, alias 4 chốt, xoá VinFast→VFS) · M2 phân loại có lý do/độ tin + scope global · M3 bổ sung ngày từ trang bài · M4 `/v1/scrape` từ chối chứng chỉ hỏng (502 `tls_verify_failed`, opt-in có cờ) · 2 bộ vàng 97 dòng.
- [ ] Backlog unique (docs/34 §6): U4 verify-in-answer · U1 Claim Watch · U2 Blindspot lens · U3 answer diff · U5 disclosure tracker · U6 source reliability learning · U7 batch verify.

### Plan nâng cấp sau v4.6.0 (docs/36 — 2026-11-26; W1–W2 + đợt 3–5 đã release v4.7.0–v4.7.3)

Nhận việc theo docs/36 §14: thêm dòng `- [ ] <ID> — <người nhận> — <ngày>` bên dưới.

- [x] W1 Đo được & chạy lại được (2026-11-26, docs/36 §16): S3 ✅ · S2 ✅ · T1 ✅ (false_support 0,53 → 0,00) · S8 ✅ · R1 ⚠️ (offline 2 ca) · A1 ❌ chặn bởi A0
- [x] **A0 (P0)** `/v1/answer` keyless: A1 12/12 thành công (trước 0/29) · **A0b** slot theo provider (docs/36 §17)
- [x] W2 (2026-11-27, docs/36 §17): S1 ✅ một phần (mwmbl; golden_v2 hit@5 0,379 → 0,483) · S4 ✅ · S5 ✅ · S6 ✅ · safe search ✅ · rerank minh bạch ✅ (XERJ §18)
- [x] Đợt 3 (2026-11-27, docs/36 §19): E1 ✅ (đối đầu v4.6.0: VI strict@5 hoà 0,26; golden_v2 strict@5 0,293 → 0,552) · E2 ✅ `--repeat` · X1 ✅ grounding · X2 ✅ offset · X3 ✅ dedup memory · A1b ✅ (xem §19.3)
- [x] Đợt 4 — v4.7.1 (2026-11-27, docs/36 §20): gate kết quả lạc đề · scrape chờ hạng đầu · grounding đếm đúng · `lang` vào prompt — marker được hỗ trợ 0,50 → 0,84, EN→VI 9 → 0
- [x] S1b — v4.7.2 (2026-11-27, docs/36 §21): SearXNG native cho Lite trên Windows (`scripts/windows/searxng-local.ps1`) — VI strict@5 0,12 → 0,38
- [x] Đợt 5 — v4.7.3 (2026-11-29, docs/36 §22): đo lại answer với SearXNG ("nguồn không đủ" 54 % → 26 %) · sửa tách câu citation · `answer_budget_s` theo provider · `eval_answer_quality.py` + baseline SearXNG
- [x] v4.7.4 (2026-11-29, docs/36 §23): watchdog Lite trên Windows nhận lại server khi mất file PID
- [x] v4.8.0 (2026-12-04, docs/37 §1–§2): B1–B4 bảo mật Lite + G2/G3 cổng LLM custom + board nhiều agent; còn G1/G4 (chờ LBS-GW)
- [x] v4.8.3 (2026-12-05, docs/37 §3): Sentiment S1–S5 + E1 xong (v4.8.3). Còn nợ: đo S3 trong phiên giao dịch thật (thứ Hai 07/12 09:15–14:30 ICT) — đã có test trên payload chụp trong phiên với đồng hồ ghim.
- [x] v4.8.4 (2026-12-05, docs/37 §6 W7): cổng LBS làm primary — MS-1 model dự phòng, MS-2 timeout report 120 s + refit prompt theo trần ứng viên, MS-3 budget 30 s (local), MS-4 `lack_info_rate_v2`, MS-5 khoá eval. Còn: MS-6 (quyết định chủ), LBS đo lại G1/R1b/G4.
- [ ] R1b chạy đủ 20 câu research live (harness sẵn, cần LLM có key)
- [ ] W3 Dữ liệu tài chính đa nguồn thật: M-F1 (hiện 1 nguồn, 6/16 trường), M-F2 (peer theo ngành), M-F4
- [ ] W4 Bảo trì & UI: M-F3, R3, U1, U2, K1, I1
- [ ] W5+ Tính năng mới theo domain (docs/36 §2–§12)

## 4. Rủi ro thực thi

| Rủi ro | Giảm thiểu |
|---|---|
| SearXNG bị Google block (rate limit upstream) | limiter off nội bộ + engine phụ Tavily/Serper + cache |
| **RAM 16GB không đủ cho stack** | cap WSL2 6GB + mem_limits từng service (tổng ~4GB); không chạy model lớn local ([ADR-008](adr/ADR-008-hardware-inference.md)); crawl4ai concurrency 2 |
| Reranker chậm trên CPU | heuristic-first mặc định (0ms); int8 ONNX tuỳ chọn; API rerank nếu cần |
| Deep research vượt budget | hard cap time/tokens/iterations; checkpoint mỗi iteration |
| Scope creep UI | UI tập trung Search/Answer/Sources + Daily Briefings Blog |
| Một mình maintain | giants-first: tự viết ít code nhất có thể; docs đầy đủ, mọi module có test |
