# 37 — Tích hợp LBS: LLM ổn định qua cổng của LBS, siết bảo mật Lite, sửa sentiment (2026-12-01)

Người viết: phiên kỹ thuật LBS (đọc toàn bộ CHANGELOG 4.0.0 → 4.7.6, `docs/36`, `app/config.py`, `app/core/auth.py`, `app/api/v1/llm.py`,
`app/llm/providers.py`, `app/api/v1/schemas.py`; đo trên Lite đang chạy 01/12). Tài liệu này **tự đủ** để agent MetaSearch làm, không cần đọc
repo LBS. Bên LBS ghi tương ứng ở `D:\AIProject\docs\danh_gia_metasearch_v476_2026-12-01.md`.

Nhận việc theo `docs/36 §14` (thêm dòng vào `docs/12-roadmap-plan.md`, đo trước/sau, AGENTS §4: KHÔNG xoá/sửa `api/metasearch_lbs.db`,
`api/.env.*` chỉ sửa đúng các biến nêu dưới, giữ bản sao `api/.env.lbs.bak-<ngày>` trước khi sửa).

## 0. Tóm tắt

| Vấn đề (đo 01/12) | Hệ quả | Việc |
|---|---|---|
| LLM duy nhất là `pollinations` keyless: 100 câu/ngày/IP, 1 câu/45 s, trần prompt 16.000 ký tự, không stream (docs/36 §16.2, §20.4) | `/v1/answer` 26 % "nguồn không đủ", R1b research live bị chặn, briefing không chạy đều | **G1–G4**: dùng cổng LLM của LBS (provider `custom`, đã có sẵn), pollinations làm dự phòng |
| `.env.lbs`: `AUTH_ENABLED=false` + `DEV_ANON_ADMIN=true` ⇒ mọi lời gọi loopback là **admin**; không kiểm `Host` | Khi có token LLM thật trong env: trang web độc trên máy (DNS rebinding) hoặc tiến trình bất kỳ đổi được cấu hình LLM / tiêu hạn mức | **B1–B4** — BẮT BUỘC làm TRƯỚC G1 |
| `/v1/market/sentiment` HQC: tin "Địa ốc Hoàng Quân (HQC) bị xiết nợ 26 thửa đất và một dự án" gắn **POSITIVE**; driver #1 là bài về FPT/NVL; khối dòng tiền toàn `null`; 4/5 mã `EVENT_DRIVEN_BINARY` | LBS chưa thể dùng sentiment vào quyết định | **S1–S5** |

Thứ tự: **B1 → B2 → B3 → (LBS mở cổng) → G1 → G2 → G3 → G4**; S1–S5 song song, độc lập.

## 1. Bảo mật Lite trước khi nhận bất kỳ khoá/token LLM nào

Hiện trạng đọc từ mã: `require_api_key` khi `auth_enabled=False` trả `role="admin" if settings.dev_anon_admin else "user"`
(`app/core/auth.py` ~dòng 474). Các route ghi cấu hình LLM trong `app/api/v1/llm.py` (`PATCH/POST` dòng 231–293, 491) chỉ có
`Depends(require_admin)` ⇒ anonymous-admin qua được. Web UI (`frontend/lib/api.ts`) **không gửi API key** ⇒ không thể bật `AUTH_ENABLED=true`
ngay mà không làm vỡ UI.

| ID | Việc | Chi tiết | Nghiệm thu |
|---|---|---|---|
| **B1 (P0)** | Chặn DNS rebinding | Middleware thuần ASGI (cạnh `SecurityHeadersMiddleware`, `app/main.py` ~dòng 391): nếu `API_HOST` là loopback thì header `Host` phải thuộc `ALLOWED_HOSTS` (mặc định `127.0.0.1:{API_PORT},localhost:{API_PORT},[::1]:{API_PORT}`); sai ⇒ 421/403 JSON `ErrorCode.FORBIDDEN_HOST`, không chạy handler. Áp cả UI tĩnh, `/v1/*`, SSE, `/metrics`. Setting `ALLOWED_HOSTS` (rỗng = tính từ API_HOST/PORT). | test: `Host: evil.example:8000` → 403 cho `/v1/search`, `/v1/llm/providers`, `/`; `Host: 127.0.0.1:8000` → 200; header `X-Forwarded-Host` không thay được `Host` |
| **B2 (P0)** | Anonymous không còn là admin | `.env.lbs`: `DEV_ANON_ADMIN=false`. Route ghi cấu hình LLM (`PATCH/POST /v1/llm/*`, `/v1/llm/test` với target custom, council custom) và `/v1/briefings/{channel}` (POST) đổi sang `require_admin_key` (đã có cho `/v1/meta/full` ở 4.1.0) ⇒ BẮT BUỘC key admin thật kể cả khi `AUTH_ENABLED=false`. Đọc (`GET /v1/llm/providers`) giữ công khai nhưng **không bao giờ** trả giá trị khoá (chỉ `configured: true/false`). | test ma trận: anonymous → 401 cho mọi route ghi LLM; key user → 403; key admin → 200; `GET /v1/llm/providers` không chứa chuỗi khoá (grep giá trị giả trong body) |
| **B3 (P1)** | UI dùng được key admin | `frontend`: ô "Khoá quản trị" trong phần cài đặt, lưu `localStorage("metasearch.adminKey")`, `api.ts` gắn `Authorization: Bearer` CHỈ cho route quản trị (llm config, briefings generate, engines PATCH). Không gửi khoá cho route đọc. Tạo khoá: `python -m app.cli keys create --name owner-ui --role admin` (in một lần). | vitest: header chỉ có trên route quản trị; UI bấm "Tổng hợp chuyên gia" không khoá ⇒ thông báo cần khoá, có khoá ⇒ chạy |
| **B4 (P1)** | Không lộ bí mật | Soát `core/llm_tracing.py`, `core/logging.py`, telemetry `/v1/meta*`, OpenAPI examples, lỗi upstream (`upstream_error` 502 body) — không chứa `CUSTOM_LLM_API_KEY` / header `Authorization`. Thêm bộ lọc log che `Bearer \S+` và mọi giá trị env có đuôi `_KEY`/`_TOKEN`. | test: đặt `CUSTOM_LLM_API_KEY=tok-test-ABC123`, gọi answer với provider lỗi 401/500 ⇒ `tok-test-ABC123` không có trong log capture, body lỗi, `/v1/meta`, `/metrics` |

Giữ nguyên: `API_HOST=127.0.0.1`, `AUTH_ENABLED=false` (UI đọc không cần khoá), `ANONYMOUS_RATE_LIMIT_RPM` — đặt **30** (trước 0 = không giới hạn) để một
tiến trình lạ không đốt hạn mức LLM của cổng.

## 2. LLM ổn định qua cổng của LBS (provider `custom` — 0 dòng mã gateway)

### 2.1 Hợp đồng cổng phía LBS (LBS làm; MetaSearch chỉ cần biết)
- `POST http://127.0.0.1:8001/v1/llm-gateway/chat/completions` — OpenAI Chat Completions: `model`, `messages`, `temperature`, `max_tokens`,
  `stream` (SSE `data: {choices:[{delta:{content}}]}` … `data: [DONE]`); `GET /v1/llm-gateway/models` trả hai bí danh:
  - `lbs-quick` — ghế nhanh (mục tiêu token đầu < 6 s, trần `max_tokens` 2.048);
  - `lbs-report` — ghế chất lượng (trần `max_tokens` 8.192, cho phép model suy luận tới ~120 s).
- Xác thực: `Authorization: Bearer <METASEARCH_LLM_TOKEN>` (≥ 32 ký tự ngẫu nhiên do LBS sinh; KHÔNG phải mật khẩu đăng nhập LBS); chỉ nghe
  loopback, kiểm `Host`.
- Hạn mức phía LBS: 30 lượt/phút, 1.500 lượt/ngày, 3 song song. Vượt ⇒ `429` + `Retry-After`. LBS tắt (17:15–sáng, đêm 01:00–03:50) ⇒ kết nối bị từ chối.
- Header tuỳ chọn `X-Muc-Dich: answer|research|briefing|council|rewrite` — LBS ghi sổ theo mục đích (để đo, không đổi định tuyến).
- Lỗi: `401` token sai · `429` hạn mức · `503` không ghế nào sống · `504` quá giờ. Không bao giờ trả nội dung khoá nhà cung cấp.

### 2.2 Việc phía MetaSearch
| ID | Việc | Chi tiết | Nghiệm thu |
|---|---|---|---|
| **G1 (P0)** | Cấu hình `custom` | `.env.lbs` (sao lưu trước): `LLM_PROVIDER=custom`, `CUSTOM_LLM_PROTOCOL=openai`, `CUSTOM_LLM_BASE_URL=http://127.0.0.1:8001/v1/llm-gateway`, `CUSTOM_LLM_API_KEY=<token LBS cấp>`, `CUSTOM_LLM_HEADERS={"X-Muc-Dich":"answer"}`, `LLM_QUICK_MODEL=lbs-quick`, `LLM_REPORT_MODEL=lbs-report`, `LLM_FALLBACK_PROVIDER=pollinations`, `LLM_AUTO_FALLBACK=true`, `LLM_ALLOW_KEYLESS_FALLBACK=true`. `LLM_ENDPOINT_POLICY`: bỏ `open`, thêm allowlist đúng `127.0.0.1:8001` (loopback đã được tin trong `endpoint_policy.py` — kiểm lại). | `/v1/llm/providers` báo `custom configured`; tắt LBS ⇒ `/v1/answer` vẫn trả lời qua pollinations (fallback), bật lại ⇒ về `custom` không cần restart |
| **G2 (P1)** | Preset `custom` theo cổng | `providers.py` preset `custom`: `max_inflight=3`, `answer_budget_s=20`, `max_prompt_chars=60_000`; cho phép đặt qua env (`CUSTOM_LLM_MAX_INFLIGHT`, `CUSTOM_LLM_ANSWER_BUDGET_S`, `CUSTOM_LLM_MAX_PROMPT_CHARS`) vì cổng khác nhau. 429 có `Retry-After` từ cổng ⇒ cùng đường `overloaded` 503 như pollinations (4.7.0 A0), không mở breaker. | test MockTransport: 429+Retry-After ⇒ 503 `overloaded` đúng giây; 3 request đồng thời ⇒ request thứ 4 xếp hàng |
| **G3 (P1)** | Mục đích theo lời gọi | Nơi gọi LLM truyền mục đích vào header `X-Muc-Dich` (answer / research / briefing / council / rewrite / sentiment_judge) — gộp với `CUSTOM_LLM_HEADERS`. | test: header đúng theo đường gọi |
| **G4 (P1)** | Đo lại chất lượng | Chạy `scripts/eval_answer_quality.py` (29 câu) và **R1b** `scripts/eval_research_live.py` (20 câu, đang bị chặn vì thiếu LLM) trên instance tách riêng trỏ cùng cổng; so baseline `eval_answer_quality.lite_searxng.json`. | "nguồn không đủ" < 26 %, marker được hỗ trợ ≥ 0,83, 0 câu sai ngôn ngữ; R1b có số đo lần đầu |

Không làm: chép khoá nhà cung cấp của LBS vào `.env.lbs`; đọc trực tiếp `.env` của LBS (chứa khoá broker tiền thật — vi phạm đặc quyền tối thiểu).

## 3. Sentiment (`/v1/market/sentiment`) — lỗi đo được 01/12

Lời gọi đo (loopback, `fetch_market_data=true`, `use_llm_judge=false`): HQC 9,8 s, SSI 7,6 s, VNM 7,9 s, HPG 9,8 s, FPT 11,7 s; cả 5 `NEUTRAL`,
confidence 0,79–0,96.

| ID | Lỗi | Bằng chứng | Việc | Nghiệm thu |
|---|---|---|---|---|
| **S1 (P0)** | Sai cực tin tiêu cực trọng yếu | HQC driver: "Địa ốc Hoàng Quân (HQC) bị xiết nợ 26 thửa đất và một dự án" (simplize.vn) ⇒ `POSITIVE` | Từ điển tiêu cực VI: "xiết nợ", "siết nợ", "phát mại", "thu giữ tài sản", "kê biên", "mất khả năng thanh toán", "chậm trả", "nợ xấu", "bị phạt", "khởi tố", "đình chỉ", "hủy niêm yết", "cảnh báo"; kiểm thứ tự trọng số — cụm tiêu cực trong câu chứa mã thắng từ tích cực chung ("dự án", "lãi") | bộ vàng `evals/sentiment_golden.json` thêm ≥ 20 tiêu đề VI tiêu cực thật (gồm câu trên) — accuracy cực ≥ 0,95 trên phần thêm; 64 ca cũ không giảm |
| **S2 (P1)** | Gán nhầm đối tượng | HQC driver #1: bài Facebook tiêu đề "Thanh khoản tụt đáy, FPT, NVL 'tái sinh'…" | Khi tiêu đề nhắc mã khác và không nhắc mã đích, trọng số ≤ 0,2 × hoặc loại; dùng `symbol_evidence` của news-wire (4.6.0, precision 1,00) | 5 mã đo lại: 0 driver có tiêu đề không chứa mã/tên đích |
| **S3 (P1)** | Khối dòng tiền rỗng | `institutional_flows`: nguồn CafeF GDKhoiNgoai/GDCoDong + SSI iBoard nhưng `active_buy_vol`, `active_sell_vol`, `foreign_buy_vol_session`, `foreign_sell_vol_session`, `foreign_remaining_room_pct`, `matched_price` = `null` (đo 08:1x trước phiên) | Đo lại trong phiên 09:15–14:30; nếu vẫn null: probe parser CafeF/SSI; field null phải kèm `missing_reason` (`off_session` / `source_error` / `parse_error`) | trong phiên ≥ 4/5 mã có `foreign_*` khác null; ngoài phiên `missing_reason=off_session` |
| **S4 (P2)** | Nhãn chế độ mặc định | 4/5 mã `EVENT_DRIVEN_BINARY` (4.1.0 ghi đã sửa) | Kiểm lại điều kiện ≥ 30 % trọng số mỗi phía trên dữ liệu thật | trên 20 mã HOSE ngẫu nhiên, `EVENT_DRIVEN_BINARY` ≤ 30 % |
| **S5 (P2)** | Độ tin cậy ≠ độ đúng | NEUTRAL composite ≈ 0 với confidence 0,96 | Tách `evidence_strength` (số lượng / độ tươi) khỏi `confidence` (độ chắc của NHÃN); nhãn NEUTRAL do điểm gần 0 thì confidence ≤ 0,6 | test hiệu chỉnh trên bộ vàng |

LBS sẽ gọi sentiment ở chế độ **bóng** mỗi ngày sau phiên cho ~15 mã (nuôi `sentiment_snapshots` 20 ngày), đo tương quan với alpha 5/20 phiên;
chỉ đưa vào quyết định khi đạt. Hợp đồng LBS cần giữ ổn định: `sentiment_summary.{composite_score,label,confidence,market_regime}`,
`top_verified_drivers[].{headline_or_post_summary,polarity,url,freshness,tier}`, `historical_s_score`, `hits_after_collision_filter`.

## 4. Endpoint LBS sẽ dùng thêm (giữ hợp đồng, không cần việc mới)
`/v1/verify` (bóng trên tuyên bố số liệu của tin và câu trả lời AI của LBS), `/v1/timeline` (hồ sơ một mã), `/v1/context` (LBS tự gọi LLM trên
chunk của MetaSearch), `/v1/search/batch`. Đổi hợp đồng các route này ⇒ ghi `x-since`/breaking trong CHANGELOG (I4 của docs/36).

## 5. Kiểm sau khi làm (cho người nhận)
- [ ] B1–B4 có test, full pytest + ruff + mypy + OpenAPI snapshot (chỉ thêm) xanh; bản sao `.env.lbs.bak-<ngày>` trước khi sửa env.
- [ ] Chạy tay: `curl -H "Host: evil.example:8000" http://127.0.0.1:8000/v1/search?q=x` → 403; `PATCH /v1/llm/...` không khoá → 401.
- [ ] G1: tắt LBS → `/v1/answer` vẫn trả (pollinations); bật LBS → `custom`. G4 có số đo trước/sau.
- [x] S1–S5: bộ vàng mở rộng + đo lại 5 mã HQC/SSI/VNM/HPG/FPT, ghi số vào §6 tài liệu này — **còn một phép đo S3 trong phiên giao dịch thật** (thứ Hai 07/12 09:15–14:30 ICT: `python scripts/eval_sentiment_live.py flows`).

## 6. Số đo sau khi làm

### B1–B4, G2, G3 — v4.8.0 (2026-12-04, `claude-opus-cdb51eb6`, review chéo `zcode-glm-66ed6ab0` PASS 6/6)
- Test: `test_v48_lite_security.py` (Host allowlist + ma trận 401/403/200 với khoá thật ở `DEV_ANON_ADMIN` bật/tắt + rate limit khi auth bật), `test_v48_secret_redaction.py` (provider giả lặp lại token trong lỗi ⇒ token không có trong log / thân lỗi JSON / SSE / `/v1/meta` / `/metrics`), `test_v48_custom_gateway.py` (3 slot, 429 ⇒ `overloaded`, `X-Muc-Dich`), `frontend/lib/adminKey.test.ts`.
- Khác câu chữ §2.2 G2 "không mở breaker": giữ đường pollinations (3 lần 429 liên tiếp mới tạm dừng, đúng `Retry-After`, không leo thang; fallback pollinations trong lúc chờ).
- Sửa §1 B3: lệnh tạo khoá đúng là `python -m app.cli keys create owner-ui --role admin` (tên là đối số vị trí).
- Live sau deploy: xem CHANGELOG 4.8.0 và §5 bên dưới khi chạy tay.

### S1–S5 + E1 — bản đề xuất 4.8.3 (2026-12-05, `zcode-glm-66ed6ab0`; review chéo `claude-opus-cdb51eb6`: kết quả trên board)
Cách đo: `scripts/eval_sentiment_live.py capture` chụp đúng đầu vào của analyzer cho 25 mã HOSE trên bản nền `e959e41` (04/12, in-process, DB tạm), rồi `replay` chấm bản mới trên **cùng bộ bằng chứng đó** — nguồn sống trôi nên hai lần gọi live không so được với nhau. Bản mềm mô tả thay đổi ở `coordination/changes/S1-S5.md`.

| Chỉ số | Trước | Sau |
|---|---|---|
| S4 — `EVENT_DRIVEN_BINARY` (25 mã) | 21/25 (84 %) | **0/25** |
| S5 — NEUTRAL gần 0 (±0,15) mà `confidence` > 0,6 | 22/25 | **0/25** (confidence 0,18–0,67) |
| S2 — driver có tiêu đề không nêu mã/tên đích | 38/194 (ở 21/25 mã) | **0/223** |
| E1 — driver là trang tham chiếu (phân tích kỹ thuật, hồ sơ) | 66/194 | **0** (78 trang bị loại) |
| Bộ vàng | 64 ca, accuracy 0,9688, macro-F1 0,9673 | **90 ca, accuracy 1,0, macro-F1 1,0** (64 ca cũ 64/64; cohort `s1_negative_vi` 26/26) |

5 mã tham chiếu, cùng bằng chứng:

| Mã | Trước | Sau |
|---|---|---|
| HQC | NEUTRAL −0,060 · conf 0,96 | NEUTRAL −0,067 · conf 0,57 |
| SSI | NEUTRAL 0,020 · conf 0,93 · EDB | NEUTRAL 0,032 · conf 0,48 |
| VNM | NEUTRAL 0,148 · conf 0,96 · EDB | BULLISH 0,194 · conf 0,67 |
| HPG | NEUTRAL 0,086 · conf 0,92 · EDB | NEUTRAL 0,112 · conf 0,55 |
| FPT | BULLISH 0,186 · conf 0,96 · EDB | BULLISH 0,183 · conf 0,61 |

- **S3, đo live 5 mã (thứ Bảy 01:18 ICT, ngoài phiên)**: `foreign_*` khác null **5/5** (trước null) — ví dụ HQC `foreign_net_val_5d_bil = −0,018`, VNM `+197,4` tỷ; `matched_price` + `trading_date = 2026-12-04` 5/5; `active_*` null kèm `off_session`; room ngoại còn lại 3/5 (SSI, HPG `no_data`: iBoard trả `listedShare = 0`). **Chưa đo được**: `active_*` trong phiên thật (thị trường đóng) — chỉ có test trên payload chụp trong phiên với đồng hồ ghim.
- Lỗi tự bắt được khi viết test trên payload thật (đã sửa, có test): nhánh tự doanh trộn khối lượng `KLcp*` vào phép trừ tiền; làm tròn 3 chữ số sụp giá trị nhỏ thành `-0.0`; tổng "5 ngày" đếm theo số giá trị thay vì số dòng; HTTP 200 thân không đọc được bị ghi `no_data`; mã không tồn tại trên SSI (`data: null`) bị ghi `parse_error`; `allowed_symbols` của tagger là bộ lọc nên hệ số ×0,15 chưa từng được áp dụng; "VIX Index | CBOE Volatility" bị gán cho VIX (HOSE); trường null khi nguồn khoẻ lại mang `missing_reason = "ok"`.
- Lưu ý phép đo: hit không nhắc mã/tên/alias đã bị `is_entity_collision` loại từ trước (NAV: 58 truy xuất → 2 còn lại). "Tỉ lệ hit không nhắc mã" phải tính bằng chính hàm đó — một phép đo ban đầu của tôi dùng tagger (chỉ biết mã Việt Nam) cho ra 67 % sai.

### W7 — cổng LBS làm primary, MS-1..MS-5 — v4.8.4 (2026-12-05, `claude-opus-cdb51eb6`; đầu vào: đo của `claude-opus-d49d4d19` trên :8061)
| Vấn đề | Nguyên nhân | Sửa | Kiểm |
|---|---|---|---|
| MS-1 dự phòng 404 | `LLM_*_MODEL` áp cho mọi provider ⇒ pollinations nhận `lbs-report` | model env chỉ cho provider chính; ứng viên dự phòng dùng model mặc định của preset nó | test G1: cổng 503 ⇒ trả lời qua pollinations, model `openai` |
| MS-2 report bị cắt 30 s, dự phòng 413 | 1 timeout cho mọi tác vụ; prompt report ~40k ký tự gửi nguyên cho pollinations (trần 16k) | `report_timeout_s` (custom 120 s); `stream(fit_to=)` refit theo trần từng ứng viên hoặc bỏ qua | test: read timeout 120/30; refit ≤ 16k; không gọi ứng viên không nhận được prompt |
| MS-3 answer bị cắt 20 s | ngân sách preset custom | `.env.lbs` `CUSTOM_LLM_ANSWER_BUDGET_S=30` | cấu hình local |
| MS-4 lack_info 0,64 | regex đếm mục kết "Chưa được đề cập" mà prompt yêu cầu | `lack_info_rate_v2` + `not_covered_section_rate`; v1 giữ nguyên | test; baseline chưa chấm lại được (không lưu văn bản) |
| MS-5 R1b 429 | caller ẩn danh 30 rpm | Bearer từ `METASEARCH_EVAL_API_KEY`, chờ `Retry-After` | test |
| MS-6 policy `open` | — | **chủ quyết**: thêm pollinations vào danh sách tin cậy, hoặc bỏ dự phòng pollinations + `trusted_only` | — |

Chưa đo sau sửa: LBS chạy lại G1 (tắt cổng ⇒ dự phòng), R1b 20 câu (có khoá eval), G4 answer với cả `lack_info_rate` và `lack_info_rate_v2`.
