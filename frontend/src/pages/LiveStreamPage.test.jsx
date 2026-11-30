// @vitest-environment jsdom

import { fireEvent, render, screen } from "@testing-library/react";
import { cleanup } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import LiveStreamPage from "./LiveStreamPage";
import { useAuth } from "../context/AuthContext";
import { api } from "../api/client";

vi.mock("../context/AuthContext", () => ({ useAuth: vi.fn() }));
vi.mock("../api/client", () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

function LoginDestination() {
  const location = useLocation();
  return <p>Return path: {location.state?.from?.pathname}</p>;
}

function renderStreamPage() {
  return render(
    <MemoryRouter initialEntries={["/streams"]}>
      <Routes>
        <Route path="/streams" element={<LiveStreamPage />} />
        <Route path="/login" element={<LoginDestination />} />
      </Routes>
    </MemoryRouter>
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("REST API guest access", () => {
  it("prompts guests to sign in and returns them to Live Stream", () => {
    useAuth.mockReturnValue({ isAuthenticated: false, ready: true });

    renderStreamPage();
    fireEvent.click(screen.getByRole("button", { name: /rest api/i }));

    expect(
      screen.getByRole("heading", {
        name: "Sign in to manage REST API integrations",
      })
    ).toBeTruthy();
    expect(api.get).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("link", { name: "Sign in" }));
    expect(screen.getByText("Return path: /streams")).toBeTruthy();
  });
});
