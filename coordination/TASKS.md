# Bảng việc — docs/37 (tích hợp LBS: bảo mật Lite, LLM qua cổng LBS, sentiment)

> Nguồn yêu cầu + nghiệm thu chi tiết: [`docs/37-lbs-llm-gateway-security-sentiment-2026-12-01.md`](../docs/37-lbs-llm-gateway-security-sentiment-2026-12-01.md).
> Công cụ đọc dòng thẻ `**<ID> · … (Dep: A, B)**` — `claim` từ chối khi một `Dep` chưa `release --status done`.
> Luật giao nhận: [`coordination/README.md`](README.md). Trạng thái sống: `python scripts/board.py status`.

## 1. DoR — task được nhận khi

- Có thẻ ở §3, mọi `Dep` đã `done` trên board, nghiệm thu rõ (trỏ đúng mục docs/37).
- Tệp sẽ sửa không bị agent khác giữ chỗ (`board.py reserve` thành công).

## 2. DoD — task xong khi (đủ cả)

1. Code + test mới cho từng nghiệm thu (pytest; vitest nếu đụng UI); test cũ đổi kỳ vọng phải nêu lý do trong mảnh ghi chú.
2. `ruff check` + `ruff format --check` (app, tests, scripts) · `mypy` (app/) · `bandit -q -r app -x tests` sạch.
3. Đổi route/schema ⇒ OpenAPI snapshot regen + R12 notify; đổi retrieval ⇒ so `eval_gate.py`; đổi claim check/tách câu ⇒ `eval_verify.py --in-process` đối đầu bản cũ (false_support ≤ 0,05).
4. Số đo trước/sau (nếu nghiệm thu có số) ghi vào mảnh `coordination/changes/<ID>.md` và docs/37 §6.
5. Commit pathspec tường minh, `board.py guard` OK; `release --status done --commit <sha>`; `review-request` cho agent kia.
6. Audit 2 vòng (TextVN §8): vòng 1 *Đúng & Đủ* (từng nghiệm thu ↔ bằng chứng) · vòng 2 *Nhất quán & Sẵn sàng* (không lộ bí mật, không vỡ client tích hợp, docs cập nhật).

## 3. Thẻ việc

**B1 · Chặn DNS rebinding — Host allowlist (Dep: —)**
- Người làm: `claude-opus-cdb51eb6` (đã viết: `HostAllowlistMiddleware`, `ALLOWED_HOSTS`, `ErrorCode.FORBIDDEN_HOST`; test `api/tests/test_v48_lite_security.py`).

**B2 · Anonymous không còn là admin; cấu hình LLM + briefing cần khoá admin thật (Dep: B1)**
- Người làm: `claude-opus-cdb51eb6` (đã viết: `require_admin_key` cho 7 route `/v1/llm/*` + `/llm/test`/council custom + `POST /v1/briefings/{id}`; key hợp lệ chỉ quyết định vai trò khi `AUTH_ENABLED=false` — không áp hạn mức để client tích hợp không đổi hành vi; `GET /v1/llm/providers` bỏ `masked_api_key`). Env `.env.lbs` (`DEV_ANON_ADMIN=false`, `ANONYMOUS_RATE_LIMIT_RPM=30`) đổi lúc phát hành REL-480.

**B3 · UI gửi khoá quản trị chỉ cho route quản trị (Dep: B2)**
- Người làm: `claude-opus-cdb51eb6` (đã viết: `frontend/components/AdminKeyField.tsx`, `adminHeaders()` trong `lib/api.ts`, `lib/adminKey.test.ts`).

**B4 · Không lộ bí mật trong log / lỗi / meta (Dep: —)**
- Người làm: `claude-opus-cdb51eb6` (đã viết: `app/core/redact.py`, processor structlog + filter stdlib + `to_payload` + event SSE lỗi; test `test_v48_secret_redaction.py`).

**G2 · Preset `custom` theo cổng LBS (Dep: —)**
- Người làm: `claude-opus-cdb51eb6` (đã viết: preset 3 song song / 20 s / 60.000 ký tự, env `CUSTOM_LLM_MAX_INFLIGHT|ANSWER_BUDGET_S|MAX_PROMPT_CHARS`). Còn: test MockTransport 429+Retry-After ⇒ 503 `overloaded`, request thứ 4 xếp hàng.

**G3 · Header mục đích `X-Muc-Dich` theo lời gọi (Dep: —)**
- Người làm: `claude-opus-cdb51eb6` (đã viết: `with_purpose()`/`purposed()` ở 17 chỗ gọi LLM; chỉ gửi tới target `custom`). Còn: test header đúng theo đường gọi.

**LBS-GW · Cổng LLM phía LBS mở + token do chủ repo duyệt (Dep: —)**
- Việc của LBS (`D:\AIProject`), không phải repo này. Người xác nhận cổng sống (`GET http://127.0.0.1:8001/v1/llm-gateway/models` trả `lbs-quick`, `lbs-report`) thì `claim` rồi `release --status done --msg "<bằng chứng>"` để mở khoá G1. Đo 04/12: route chưa có (404).

**G1 · Cấu hình `.env.lbs` dùng cổng LBS, pollinations dự phòng (Dep: B1, B2, B3, LBS-GW)**
- Nghiệm thu docs/37 §2.2 G1. Sao lưu `.env.lbs.bak-<ngày>` trước khi sửa; token KHÔNG ghi vào repo / board / log.

**W7-P0 · MS-1 mô hình của provider chính rò sang dự phòng + MS-2 research hết giờ 30 s rồi dự phòng 413 (Dep: —)**
- Nguồn: báo cáo đo W7 05/12 của `claude-opus-d49d4d19` (phía LBS, `docs/metasearch_van_de_tich_hop_w7_2026-12-05.md`). Nghiệm thu: tắt LBS ⇒ `/v1/answer` 200 qua pollinations; không lượt nào gửi prompt vượt `max_prompt_chars` của provider dự phòng; trần thời gian report riêng cho `custom`.

**W7-P1 · MS-3 ngân sách answer 20 s, MS-4 `lack_info_rate_v2`, MS-5 bộ đo R1b gửi khoá (Dep: —)**
- MS-6 (`LLM_ENDPOINT_POLICY`) là quyết định của chủ repo, không thuộc thẻ này.

**G4 · Đo lại chất lượng qua cổng: eval_answer_quality 29 câu + R1b research live 20 câu (Dep: G1, G2, G3)**
- Instance tách riêng; so `api/evals/baselines/eval_answer_quality.lite_searxng.json`.

**S1 · Sai cực tin tiêu cực trọng yếu (HQC "xiết nợ" ⇒ POSITIVE) (Dep: —)**
- Người làm đề xuất: agent thứ hai. Nghiệm thu docs/37 §3 S1 (bộ vàng +≥ 20 tiêu đề VI tiêu cực thật, cực ≥ 0,95 phần thêm, 64 ca cũ không giảm).

**S2 · Gán nhầm đối tượng — driver không nhắc mã đích (Dep: —)**
- Người làm đề xuất: agent thứ hai. Dùng `symbol_evidence` (4.6.0). 5 mã đo lại: 0 driver sai đối tượng.

**S3 · Khối dòng tiền rỗng + `missing_reason` (Dep: —)**
- Người làm đề xuất: agent thứ hai. Đo trong phiên 09:15–14:30 (giờ VN); ngoài phiên ⇒ `missing_reason=off_session`.

**S4 · Nhãn `EVENT_DRIVEN_BINARY` quá nhiều (Dep: —)**
- Người làm đề xuất: agent thứ hai. 20 mã HOSE: ≤ 30 %.

**S5 · Tách `evidence_strength` khỏi `confidence` (Dep: —)**
- Người làm đề xuất: agent thứ hai. NEUTRAL gần 0 ⇒ confidence ≤ 0,6; giữ hợp đồng `sentiment_summary.*` docs/37 §3 (R12).

**REL-480 · Phát hành v4.8.0 (B1–B4, G2, G3 + S đã xong) (Dep: B1, B2, B3, B4, G2, G3)**
- Người giữ khoá phát hành (`rm-lock`) gộp `coordination/changes/*.md`, đổi `.env.lbs` (B2), tạo/nhắc khoá admin cho UI, chạy `scripts/release.py`, deploy Lite, chờ 3 lượt CI xanh (AGENTS §7).
