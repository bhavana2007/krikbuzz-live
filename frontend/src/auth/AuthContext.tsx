import {
  useCallback,
  useMemo,
  useState,
  type PropsWithChildren,
} from "react";
import { api } from "../lib/api";
import { AuthContext } from "./context";
import type { AuthResponse } from "../lib/types";
import type { AuthState } from "./context";

const STORAGE_KEY = "krikbuzz-session";

function readSession(): AuthState | null {
  try {
    const stored = sessionStorage.getItem(STORAGE_KEY);
    if (!stored) return null;
    const value: unknown = JSON.parse(stored);
    if (
      typeof value === "object" &&
      value !== null &&
      "token" in value &&
      typeof value.token === "string" &&
      "user" in value &&
      typeof value.user === "object" &&
      value.user !== null
    ) {
      return value as AuthState;
    }
  } catch {
    sessionStorage.removeItem(STORAGE_KEY);
  }
  return null;
}

export function AuthProvider({ children }: PropsWithChildren) {
  const [auth, setAuth] = useState<AuthState | null>(readSession);
  const [busy, setBusy] = useState(false);

  const accept = useCallback((response: AuthResponse) => {
    const session = { token: response.token, user: response.user };
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(session));
    setAuth(session);
  }, []);

  const signIn = useCallback(
    async (email: string, password: string) => {
      setBusy(true);
      try {
        accept(await api.login(email, password));
      } finally {
        setBusy(false);
      }
    },
    [accept],
  );

  const signUp = useCallback(
    async (email: string, password: string, name: string) => {
      setBusy(true);
      try {
        accept(await api.signup(email, password, name));
      } finally {
        setBusy(false);
      }
    },
    [accept],
  );

  const signOut = useCallback(() => {
    sessionStorage.removeItem(STORAGE_KEY);
    setAuth(null);
  }, []);

  const value = useMemo(
    () => ({ auth, busy, signIn, signUp, signOut }),
    [auth, busy, signIn, signOut, signUp],
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

