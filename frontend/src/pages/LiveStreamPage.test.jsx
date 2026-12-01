// @vitest-environment jsdom

import { fireEvent, render, screen } from "@testing-library/react";
import { cleanup } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import LiveStreamPage from "./LiveStreamPage";
import { useAuth } from "../context/AuthContext";
import { AnalysisProvider } from "../context/AnalysisContext";
import { api } from "../api/client";
import { waitFor } from "@testing-library/react";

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
    <AnalysisProvider>
      <MemoryRouter initialEntries={["/streams"]}>
        <Routes>
          <Route path="/streams" element={<LiveStreamPage />} />
          <Route path="/login" element={<LoginDestination />} />
          <Route path="/analyze" element={<p>Analyze destination</p>} />
        </Routes>
      </MemoryRouter>
    </AnalysisProvider>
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

  it("shows external API and timestamp configuration to signed-in users", () => {
    useAuth.mockReturnValue({ isAuthenticated: true, ready: true });
    api.get.mockResolvedValue({ data: [] });

    renderStreamPage();
    fireEvent.click(screen.getByRole("button", { name: /rest api/i }));

    expect(screen.getByLabelText("HTTP method")).toBeTruthy();
    expect(screen.getByLabelText("Timestamp strategy")).toBeTruthy();
    expect(screen.getByLabelText("Source timezone (IANA, for naive times)")).toBeTruthy();
    expect(screen.getByLabelText("Authentication")).toBeTruthy();
    expect(screen.getByLabelText("Per-field preprocessing rules (JSON object)")).toBeTruthy();
    expect(screen.getByLabelText("Collection format")).toBeTruthy();
    expect(screen.getByLabelText("Expected sample interval (seconds)")).toBeTruthy();
    expect(screen.getByLabelText("Gap interpolation")).toBeTruthy();
    expect(screen.getByRole("option", { name: "Bearer token" })).toBeTruthy();
    expect(screen.getByRole("option", { name: "API key" })).toBeTruthy();
  });

  it("hands a persistent processed CSV to the existing Analyze page", async () => {
    useAuth.mockReturnValue({ isAuthenticated: true, ready: true });
    const integration = {
      integration_id: "integration-1",
      name: "Carbon data",
      url: "https://api.example.test/intensity",
      enabled: true,
      status: "running",
      stream_session_id: "session-1",
      newly_ingested_records: 2,
      mapping: {},
      auth: { mode: "none" },
      preprocessing: {},
    };
    api.get.mockImplementation((path) => {
      if (path === "/integrations") return Promise.resolve({ data: [integration] });
      if (path === "/streams/sessions/session-1") {
        return Promise.resolve({ data: { readings: [], quality_summary: {} } });
      }
      if (path.endsWith("/events?limit=20")) {
        return Promise.resolve({ data: { events: [], metrics_history: [] } });
      }
      if (path.endsWith("/dataset?limit=200")) {
        return Promise.resolve({
          data: { total_records: 2, raw_records: [], processed_records: [] },
        });
      }
      if (path.endsWith("/export")) {
        return Promise.resolve({ data: new Blob(["timestamp,value\n2026-01-01,2\n"]) });
      }
      return Promise.resolve({ data: [] });
    });

    renderStreamPage();
    fireEvent.click(screen.getByRole("button", { name: /rest api/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Analyze cleaned dataset" }));

    await waitFor(() => {
      expect(screen.getByText("Analyze destination")).toBeTruthy();
    });
    expect(api.get).toHaveBeenCalledWith(
      "/integrations/integration-1/export",
      expect.objectContaining({
        params: { format: "csv", view: "processed" },
        responseType: "blob",
      })
    );
  });
});
