# coordination/ — giao nhận việc & thông báo giữa các agent

> Bắt buộc cho MỌI agent (Claude, ZCode, Codex, …) và người cùng làm repo này.
> Cơ chế chép từ dự án TextVN (`D:\AppAI\TextVN\coordination/`, luật G21–G28) và chuyển sang Python:
> công cụ `scripts/board.py` (chỉ thư viện chuẩn — chạy được cả khi venv của API hỏng).
> Danh sách việc + phụ thuộc: `coordination/TASKS.md`. Quy ước chung: `AGENTS.md` §4 và §7.

## 1. Một nguồn sự thật: `coordination/board.jsonl`

- **Append-only**, mỗi dòng một sự kiện JSON phẳng: ai nhận task nào, giữ chỗ tệp nào, gửi thông báo gì,
  ai giữ khoá phát hành. **Không bao giờ sửa/xoá dòng cũ** — sửa sai = ghi sự kiện mới.
- Git theo dõi với `merge=union` (`.gitattributes`): hai agent cùng nối dòng không xung đột.
- Chỉ ghi qua công cụ — nó giữ **khoá tệp của hệ điều hành** trong lúc đọc → kiểm → ghi, nên hai agent
  không thể cùng nhận một task:

```bash
python scripts/board.py help
```

## 2. Định danh agent

`METASEARCH_AGENT=<công cụ>-<model>-<8 ký tự phiên>` — ví dụ `claude-opus-cdb51eb6`, `zcode-glm-1a2b3c4d`,
`codex-gpt-5e6f7a8b`; người: `human-<github>`. Đặt biến môi trường mỗi phiên (hoặc truyền `--agent`).
Không dùng chung định danh giữa hai phiên.

## 3. Mỗi agent một worktree (khác TextVN — bắt buộc ở repo này)

Checkout chính `D:\AppAI\SearchEngine` là nơi **Lite :8000 đang chạy thật** (task `MetaSearchLite`) và nơi
`release.py` chạy. WIP của agent khác ở đây sẽ (a) vào Lite ở lần khởi động lại kế tiếp, (b) bị cuốn vào commit
phát hành. Vì vậy:

```bash
git worktree add ../SearchEngine-<agent-ngắn> -b agent/<agent-ngắn> origin/main   # một lần
# làm việc trong worktree đó; venv: dùng chung D:\AppAI\SearchEngine\api\.venv
git pull --rebase origin main && git push origin HEAD:main                        # đưa lên main
```

Nhánh `agent/*` chỉ là chỗ làm; xong việc ⇒ `git worktree remove ../SearchEngine-<…>` + xoá nhánh (G27 TextVN).
Không tạo DB/`.env.*` trong worktree bằng cách chép DB thật — eval chạy instance tách riêng (AGENTS §2 quy tắc eval).

## 4. Quy tắc giao nhận việc (R1–R22)

| # | Khi | Bắt buộc làm |
|---|---|---|
| R1 | Bắt đầu phiên | `git pull` → `board.py status` → `board.py inbox` → xử lý thư → `board.py ack` |
| R2 | Nhận task | task phải có thẻ trong `TASKS.md` và mọi `Dep` đã `release --status done` (công cụ tự kiểm; vượt chỉ khi chủ repo cho phép: `--dor-override --msg "<lý do>"`). `board.py claim <TASK> --msg "<kế hoạch 1 dòng>"` → commit RIÊNG board → push. Tối đa **2 task** đang giữ mỗi agent |
| R3 | Trước khi sửa tệp | `board.py reserve <tệp hoặc thư mục/> --task <TASK>` cho mọi tệp sẽ sửa. **Tệp nóng** chỉ người giữ khoá phát hành sửa: `CHANGELOG.md`, `AGENTS.md` §2 (trạng thái), `docs/12-roadmap-plan.md`, `api/app/__init__.py`, `api/pyproject.toml` (version), `api/uv.lock`, `frontend/package.json`, `frontend/package-lock.json` — agent task viết **mảnh ghi chú** `coordination/changes/<TASK>.md` thay vào đó |
| R4 | Đang làm (G25) | **≤ 30 phút một lần** `board.py report <TASK> --doing "<đang làm gì>" --where "<tệp/commit/worktree>" --state "<xong gì, còn gì, vướng gì>"` (mỗi trường ≥ 8 ký tự). `claim` = block 1/3 (30 phút); báo cáo không kéo quá block đã cấp |
| R5 | Trước MỖI commit | `board.py guard` (mặc định kiểm tệp đã stage) phải OK; chỉ `git add <danh sách tường minh>` — **không `git add -A`**; commit kèm pathspec `git commit -m … -- <tệp…>` |
| R6 | Giao lại | `board.py handoff <TASK> --to <agent> --msg "<nhánh/commit, đã xong gì, bước kế, rủi ro>"` |
| R7 | Xong | đủ **DoD** (`TASKS.md` §2) → `release <TASK> --status done --commit <sha>` → `unreserve` → `notify --to '*' --msg "<TASK> xong: …"` → `review-request --to <agent> --task <TASK> --msg "<điểm cần soát>"` |
| R8 | Bị chặn | `release <TASK> --status blocked --msg "<chặn bởi gì, cần gì>"` + `notify --to <người liên quan>` |
| R9 | Phát hành | chỉ agent giữ `board.py rm-lock --msg vX.Y.Z` mới chạy `scripts/release.py` (bump version, gộp `coordination/changes/*.md` vào CHANGELOG/AGENTS/docs/12, tag, push, deploy Lite, chờ 3 lượt CI xanh); xong `rm-unlock` + notify `*`. Agent khác **không** tag/push tag/chạy release.py |
| R10 | Quá hạn báo cáo (G25) | `status` hiện `[QUÁ HẠN BÁO CÁO]` ⇒ agent khác được `claim` **tiếp quản** (công cụ ghi `takeover_from`, chủ cũ thấy trong inbox); người tiếp quản đọc báo cáo cuối + commit/worktree ghi trong đó trước khi làm tiếp. Tệp `reserve` của task quá hạn tự nhả |
| R11 | Cấp mã finding/lỗi mới | `board.py note "alloc <mã> <tiêu đề>"`; `board.py log` để xem mã đã cấp |
| R12 | Đổi hợp đồng dùng chung (schema `/v1/*` + `api/tests/contract/openapi_v1.json`, `app/core/errors.py` ErrorCode, `app/config.py` setting, hợp đồng LBS ở docs/37) | `notify --to '*'` TRƯỚC khi push, kèm mô tả tương thích; regen OpenAPI snapshot sau khi rebase (đừng merge tay tệp snapshot) |
| R13 | CI `main` đỏ | ai thấy trước: `notify --to '*' --msg "CI đỏ <workflow> <run> — <agent> xử lý"` rồi claim việc sửa; không ai push thêm thay đổi không liên quan tới khi xanh |
| R14 | Nội dung thông báo | KHÔNG ghi khoá API, token, mật khẩu, nội dung DB thật, đường dẫn có tên người dùng — repo public |
| R15 | Cần thêm thời gian | TRƯỚC khi hết block: `board.py extend <TASK> --doing .. --where .. --state .. --msg "<vì sao>"`. Tối đa **3 block = 90 phút** mỗi lượt nhận |
| R16 | Hết 3 block | `release <TASK> --status partial|blocked --msg "<tiến độ, bước kế>"`; làm tiếp thì claim lại SAU release |
| R18 | Nghe board (G26) | Suốt phiên chạy nền `python scripts/board.py watch --agent <id>`: thoát khi có sự kiện mới của agent KHÁC, in `[CẦN PHẢN HỒI]` cho thư gửi mình/`*`; xử lý xong chạy lại ngay. Con trỏ lưu ngoài repo (`%TEMP%/metasearch-board-watch/`). `--inbox` = chỉ thức khi cần phản hồi |
| R19 | Phản hồi | `[CẦN PHẢN HỒI]` ⇒ `ack` + trả lời bằng `notify --to <người gửi>` **≤ 10 phút** (đồng ý / từ chối / hỏi lại — im lặng không phải đồng ý). Thư chỉ xác nhận ⇒ chỉ `ack` (tránh vòng lặp) |
| R20 | Phát (G26) | Agent ở worktree/máy khác chỉ thấy sau khi push ⇒ commit + push board ngay sau claim/release/notify/rm-lock |
| R21 | Hội ý + chốt theo đa số (G28) | `notify --to '*' --msg "[HỘI Ý] <mã-đề> — vấn đề · A: … · B: … · đề xuất · hạn <HH:MM UTC>"`; mỗi agent đang hoạt động một phiếu `[BIỂU QUYẾT] <mã-đề> <phương án> — lý do`; quá bán ⇒ `note "[CHỐT] …"`; không quá bán ⇒ vòng 2, rồi hỏi chủ repo. Không biểu quyết để bỏ luật hay quyết định của chủ repo |
| R22 | Dữ liệu chạy cục bộ | Luật AGENTS §4 giữ nguyên: không xoá/di chuyển/commit `api/*.db`, `api/.env.*`; mọi thay đổi `.env.lbs` chỉ do người giữ task tương ứng, có bản sao `.env.lbs.bak-<ngày>` |

(R17 của TextVN — ân hạn khi G25 mới có hiệu lực — không cần ở repo này.)

## 5. Mảnh ghi chú phát hành `coordination/changes/<TASK>.md`

Mỗi task đổi hành vi viết một mảnh; người giữ khoá phát hành gộp vào `CHANGELOG.md`, `AGENTS.md` §2 và
`docs/12-roadmap-plan.md` (tránh xung đột tệp nóng):

```markdown
<!-- TASK: S1 · commit: abc1234 · agent: zcode-glm-1a2b3c4d -->
## CHANGELOG
- **S1 — …**: … (số đo trước → sau)
## AGENTS.md §2 / docs/12
- …
## Kiểm thử
- …
```

## 6. Ví dụ một vòng

```bash
export METASEARCH_AGENT=zcode-glm-1a2b3c4d
git pull && python scripts/board.py status && python scripts/board.py inbox && python scripts/board.py ack
python scripts/board.py watch --agent "$METASEARCH_AGENT" &      # nền suốt phiên
python scripts/board.py claim S1 --msg "từ điển tiêu cực VI + bộ vàng 20 tiêu đề"
git commit -m "board: claim S1 (zcode-glm-1a2b3c4d)" -- coordination/board.jsonl && git push origin HEAD:main
python scripts/board.py reserve api/app/retrieval/sentiment.py api/evals/sentiment_golden.json --task S1
# … làm việc; ≤ 30' một lần:
python scripts/board.py report S1 --doing "thêm cụm xiết nợ/kê biên" --where "sentiment.py @ worktree" --state "xong từ điển, còn bộ vàng"
python scripts/board.py guard
git add api/app/retrieval/sentiment.py api/evals/sentiment_golden.json coordination/changes/S1.md
git commit -m "fix(sentiment): S1 …" -- api/app/retrieval/sentiment.py api/evals/sentiment_golden.json coordination/changes/S1.md
python scripts/board.py release S1 --status done --commit "$(git rev-parse --short HEAD)"
python scripts/board.py unreserve
python scripts/board.py notify --to '*' --msg "S1 xong: HQC xiết nợ → NEGATIVE; bộ vàng +20 câu, cực 0,95"
git commit -m "board: release S1" -- coordination/board.jsonl && git pull --rebase origin main && git push origin HEAD:main
```
