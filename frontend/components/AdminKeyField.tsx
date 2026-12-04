"use client";

/**
 * docs/37 B3 — "⚙️ Khoá quản trị".
 *
 * The server no longer treats anonymous loopback callers as admin, so changing the
 * LLM configuration, generating a briefing or scanning digests needs a real admin
 * API key. The key is kept only in this browser (localStorage) and `lib/api.ts`
 * attaches it ONLY to those admin routes — search, answer and every read go without it.
 */

import { useEffect, useState } from "react";

import { getAdminKey, setAdminKey } from "../lib/api";

const inputStyle = {
  flex: "1 1 260px",
  padding: "0.55rem",
  borderRadius: "6px",
  border: "1px solid var(--border)",
  background: "var(--bg)",
  color: "var(--fg)",
} as const;

export default function AdminKeyField() {
  const [value, setValue] = useState("");
  const [saved, setSaved] = useState(false);
  const [status, setStatus] = useState("");

  useEffect(() => {
    setSaved(Boolean(getAdminKey()));
  }, []);

  const save = () => {
    setAdminKey(value);
    const has = Boolean(value.trim());
    setSaved(has);
    setValue("");
    setStatus(has ? "Đã lưu khoá quản trị trên trình duyệt này." : "Chưa nhập khoá.");
  };

  const clear = () => {
    setAdminKey("");
    setSaved(false);
    setValue("");
    setStatus("Đã xoá khoá quản trị khỏi trình duyệt này.");
  };

  return (
    <div className="card">
      <h2 style={{ margin: "0 0 0.4rem", fontSize: "1.05rem" }}>⚙️ Khoá quản trị</h2>
      <p style={{ margin: "0 0 0.6rem", color: "var(--muted)", fontSize: "0.86rem" }}>
        Cần cho: đổi cấu hình LLM, kiểm tra endpoint tuỳ chỉnh, 🧠 Tổng hợp chuyên gia, quét
        bản tin. Chỉ lưu trên trình duyệt này và chỉ gửi kèm các thao tác quản trị. Tạo khoá:{" "}
        <code>python -m app.cli keys create owner-ui --role admin</code> (in ra một lần).
      </p>
      <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", alignItems: "center" }}>
        <input
          type="password"
          autoComplete="off"
          aria-label="Khoá quản trị"
          style={inputStyle}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder={saved ? "Đã có khoá — nhập để thay" : "msk_…"}
        />
        <button type="button" className="nav-tab" onClick={save}>
          Lưu
        </button>
        {saved && (
          <button type="button" className="nav-tab" onClick={clear}>
            Xoá
          </button>
        )}
        <span style={{ color: "var(--muted)", fontSize: "0.82rem" }}>
          {saved ? "🔑 Đã có khoá" : "Chưa có khoá"}
        </span>
      </div>
      {status && (
        <p role="status" style={{ margin: "0.5rem 0 0", color: "var(--muted)", fontSize: "0.82rem" }}>
          {status}
        </p>
      )}
    </div>
  );
}
