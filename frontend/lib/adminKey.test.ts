import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  ADMIN_KEY_STORAGE,
  generateBriefing,
  getAdminKey,
  getLLMProviders,
  search,
  setAdminKey,
  triggerScan,
  updateLLMConfig,
} from "./api";

// docs/37 B3: the admin key goes ONLY to admin routes; reads never carry it.

function fakeStorage(): Storage {
  const data = new Map<string, string>();
  return {
    getItem: (k: string) => (data.has(k) ? (data.get(k) as string) : null),
    setItem: (k: string, v: string) => void data.set(k, String(v)),
    removeItem: (k: string) => void data.delete(k),
    clear: () => data.clear(),
    key: (i: number) => Array.from(data.keys())[i] ?? null,
    get length() {
      return data.size;
    },
  } as Storage;
}

function okJson(body: unknown) {
  return { ok: true, status: 200, json: async () => body };
}

function authHeader(init: unknown): string | undefined {
  const headers = ((init as RequestInit | undefined)?.headers ?? {}) as Record<string, string>;
  return headers.Authorization;
}

describe("admin key routing (docs/37 B3)", () => {
  beforeEach(() => {
    vi.stubGlobal("window", { localStorage: fakeStorage() });
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("stores, trims and clears the key", () => {
    setAdminKey("  msk_admin123  ");
    expect(getAdminKey()).toBe("msk_admin123");
    expect(window.localStorage.getItem(ADMIN_KEY_STORAGE)).toBe("msk_admin123");
    setAdminKey("");
    expect(getAdminKey()).toBe("");
  });

  it("sends Authorization only to admin routes", async () => {
    setAdminKey("msk_admin123");
    const mockFetch = vi.fn().mockResolvedValue(okJson({ results: [], providers: [] }));
    vi.stubGlobal("fetch", mockFetch);

    await updateLLMConfig({ provider: "pollinations" });
    await triggerScan();
    await getLLMProviders();
    await search("postgres");

    const byUrl = Object.fromEntries(
      mockFetch.mock.calls.map(([url, init]) => [String(url), authHeader(init)])
    );
    const find = (re: RegExp) => Object.entries(byUrl).find(([u]) => re.test(u))?.[1];
    expect(find(/\/v1\/llm\/config$/)).toBe("Bearer msk_admin123");
    expect(find(/\/v1\/digests\/scan$/)).toBe("Bearer msk_admin123");
    expect(find(/\/v1\/llm\/providers$/)).toBeUndefined();
    expect(find(/\/v1\/search$/)).toBeUndefined();
  });

  it("briefing without a key explains how to get one; with a key it runs", async () => {
    const denied = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      json: async () => ({ error: { code: "unauthorized", message: "missing or malformed API key" } }),
    });
    vi.stubGlobal("fetch", denied);
    await expect(generateBriefing("macro_economy")).rejects.toThrow(/khoá quản trị/);
    expect(authHeader(denied.mock.calls[0][1])).toBeUndefined();

    setAdminKey("msk_admin123");
    const allowed = vi.fn().mockResolvedValue(okJson({ id: "b1", title: "Bản tin" }));
    vi.stubGlobal("fetch", allowed);
    const post = await generateBriefing("macro_economy");
    expect(post.id).toBe("b1");
    expect(authHeader(allowed.mock.calls[0][1])).toBe("Bearer msk_admin123");
  });
});
