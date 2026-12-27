import { createContext } from "react";
import type { User } from "../lib/types";

export type AuthState = {
  token: string;
  user: User;
};

export type AuthContextValue = {
  auth: AuthState | null;
  busy: boolean;
  signIn: (email: string, password: string) => Promise<void>;
  signUp: (email: string, password: string, name: string) => Promise<void>;
  signOut: () => void;
};

export const AuthContext = createContext<AuthContextValue | null>(null);
