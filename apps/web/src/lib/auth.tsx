import { createContext, useContext, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, IS_DEMO, get, post, setCsrfToken } from "../api/client";
import type { Me } from "../api/types";

interface AuthState {
  me: Me | null;
  loading: boolean;
  error: unknown;
  retry: () => void;
  can: (perm: string) => boolean;
  login: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const Ctx = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["me"],
    queryFn: async () => {
      try {
        const me = await get<Me>("/auth/me");
        setCsrfToken(me.csrf_token);
        return me;
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) return null;
        throw e;
      }
    },
    staleTime: 60_000,
    retry: false,
  });

  const value: AuthState = {
    me: data ?? null,
    loading: isLoading,
    error,
    retry: () => { void refetch(); },
    can: (perm) => !!data?.permissions.includes(perm),
    login: async (email, password) => {
      // В демо-сборке вход — выбор демо-роли без пароля (данные только в браузере).
      const me = IS_DEMO
        ? await post<Me>("/auth/demo-login", { email })
        : await post<Me>("/auth/login", { email, password });
      setCsrfToken(me.csrf_token);
      qc.setQueryData(["me"], me);
    },
    logout: async () => {
      await post("/auth/logout");
      await qc.cancelQueries();
      setCsrfToken(null);
      qc.setQueryData(["me"], null);
      // Preserve the active auth observer so RequireAuth sees the session change.
      qc.removeQueries({ predicate: (query) => query.queryKey[0] !== "me" });
      qc.getMutationCache().clear();
    },
  };
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useAuth() {
  const v = useContext(Ctx);
  if (!v) throw new Error("useAuth вне AuthProvider");
  return v;
}
