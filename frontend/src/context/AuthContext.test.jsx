// @vitest-environment jsdom

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "./AuthContext";

const { api, initApiAuth } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn() },
  initApiAuth: vi.fn(),
}));

vi.mock("../api/client", () => ({
  api,
  initApiAuth,
  setAuthToken: vi.fn(),
}));

function AuthState() {
  const { ready, user } = useAuth();
  return <p>{ready ? user?.email || "Signed out" : "Restoring session"}</p>;
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("AuthProvider", () => {
  it("restores the account by validating the stored token on app startup", async () => {
    initApiAuth.mockReturnValue("persisted-session");
    api.get.mockResolvedValue({ data: { id: 1, email: "owner@example.test" } });

    render(
      <AuthProvider>
        <AuthState />
      </AuthProvider>
    );

    expect(await screen.findByText("owner@example.test")).toBeTruthy();
    expect(initApiAuth).toHaveBeenCalledOnce();
    expect(api.get).toHaveBeenCalledWith("/auth/me");
  });
});
