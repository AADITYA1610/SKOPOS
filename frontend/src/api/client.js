import axios from "axios";

export const API_BASE = import.meta.env.VITE_API_URL || "http://127.0.0.1:8000";

export const api = axios.create({ baseURL: API_BASE });

const AUTH_EXPIRED_EVENT = "tadaa:auth-expired";

export function setAuthToken(token) {
  if (token) {
    api.defaults.headers.common.Authorization = `Bearer ${token}`;
    localStorage.setItem("tadaa_token", token);
  } else {
    delete api.defaults.headers.common.Authorization;
    localStorage.removeItem("tadaa_token");
  }
}

api.interceptors.request.use((config) => {
  const token =
    typeof localStorage === "undefined"
      ? null
      : localStorage.getItem("tadaa_token");

  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  } else {
    delete config.headers.Authorization;
  }

  return config;
});

api.interceptors.response.use(
  (response) => response,
  (error) => {
    const authorization = error.config?.headers?.Authorization;
    if (error.response?.status === 401 && authorization) {
      setAuthToken(null);
      if (typeof window !== "undefined") {
        window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT));
      }
    }
    return Promise.reject(error);
  }
);

/** Restore Authorization header from localStorage (call on app load). */
export function initApiAuth() {
  const t =
    typeof localStorage === "undefined"
      ? null
      : localStorage.getItem("tadaa_token");
  if (t) {
    api.defaults.headers.common.Authorization = `Bearer ${t}`;
  } else {
    delete api.defaults.headers.common.Authorization;
  }
  return t || null;
}
