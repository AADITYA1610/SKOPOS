// @vitest-environment jsdom

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { cleanup } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import LoginPage from "./LoginPage";
import RegisterPage from "./RegisterPage";
import { useAuth } from "../context/AuthContext";

vi.mock("../context/AuthContext", () => ({ useAuth: vi.fn() }));

function StreamDestination() {
  const location = useLocation();
  return <p>Returned to {location.pathname}</p>;
}

function renderAuthRoute(page) {
  return render(
    <MemoryRouter
      initialEntries={[
        { pathname: `/${page}`, state: { from: { pathname: "/streams" } } },
      ]}
    >
      <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />
        <Route path="/streams" element={<StreamDestination />} />
      </Routes>
    </MemoryRouter>
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("authentication return path", () => {
  it("returns a signed-in user to the connector page", async () => {
    const login = vi.fn().mockResolvedValue({});
    useAuth.mockReturnValue({ login });

    renderAuthRoute("login");
    fireEvent.change(screen.getByLabelText("Email or username"), {
      target: { value: "owner@example.test" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "correct-password" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Returned to /streams")).toBeTruthy();
    expect(login).toHaveBeenCalledWith(
      "owner@example.test",
      "correct-password"
    );
  });

  it("returns a newly registered user to the connector page", async () => {
    const requestSignupOtp = vi.fn().mockResolvedValue({});
    const verifySignupOtp = vi.fn().mockResolvedValue("signup-token");
    const completeSignup = vi.fn().mockResolvedValue({});
    useAuth.mockReturnValue({
      requestSignupOtp,
      verifySignupOtp,
      completeSignup,
    });

    renderAuthRoute("register");
    fireEvent.change(screen.getByLabelText("Email"), {
      target: { value: "owner@example.test" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Send verification code" })
    );
    await screen.findByLabelText("Verification code");

    fireEvent.change(screen.getByLabelText("Verification code"), {
      target: { value: "123456" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Verify code" }));
    await screen.findByLabelText("Password");

    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "correct-password" },
    });
    fireEvent.change(screen.getByLabelText("Confirm password"), {
      target: { value: "correct-password" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByText("Returned to /streams")).toBeTruthy();
    await waitFor(() =>
      expect(completeSignup).toHaveBeenCalledWith(
        "signup-token",
        "correct-password"
      )
    );
  });
});
