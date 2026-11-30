// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from "vitest";
import { api, initApiAuth, setAuthToken } from "./client";

afterEach(() => {
  setAuthToken(null);
  localStorage.clear();
  vi.restoreAllMocks();
});

function captureRequest() {
  let captured;
  const adapter = async (config) => {
    captured = config;
    return {
      data: {},
      status: 200,
      statusText: "OK",
      headers: {},
      config,
    };
  };
  return { adapter, get captured() { return captured; } };
}

describe("API authentication", () => {
  it("restores a persisted token and attaches it to requests after reload", async () => {
    localStorage.setItem("tadaa_token", "restored-session");
    expect(initApiAuth()).toBe("restored-session");

    const request = captureRequest();
    await api.get("/auth/me", { adapter: request.adapter });

    expect(request.captured.headers.Authorization).toBe(
      "Bearer restored-session"
    );
  });

  it("removes a stale default header when storage no longer has a token", async () => {
    setAuthToken("old-session");
    setAuthToken(null);

    const request = captureRequest();
    await api.get("/integrations", { adapter: request.adapter });

    expect(request.captured.headers.Authorization).toBeUndefined();
  });

  it("clears an expired token and notifies the auth context after a 401", async () => {
    setAuthToken("expired-session");
    const dispatch = vi.spyOn(window, "dispatchEvent");
    const adapter = (config) =>
      Promise.reject(
        Object.assign(new Error("Unauthorized"), {
          config,
          response: { status: 401, config },
        })
      );

    await expect(api.get("/integrations", { adapter })).rejects.toThrow(
      "Unauthorized"
    );

    expect(localStorage.getItem("tadaa_token")).toBeNull();
    expect(api.defaults.headers.common.Authorization).toBeUndefined();
    expect(dispatch).toHaveBeenCalledWith(
      expect.objectContaining({ type: "tadaa:auth-expired" })
    );
  });
});
