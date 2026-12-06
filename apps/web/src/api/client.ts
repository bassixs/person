/** HTTP-клиент: cookie-сессия + CSRF double-submit. Ошибки — единый формат backend. */

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public details?: unknown,
    public requestId?: string,
  ) {
    super(message);
  }
}

/** Демо-сборка (GitHub Pages): нет сервера, данные только в браузере. */
export const IS_DEMO = import.meta.env.VITE_DEMO === "1";

let csrfToken: string | null = null;

export function setCsrfToken(token: string | null) {
  csrfToken = token;
}

function readCsrfCookie(): string | null {
  const m = document.cookie.match(/(?:^|;\s*)lichnosti_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : null;
}

type Query = Record<string, string | number | boolean | string[] | undefined | null>;

function buildUrl(path: string, query?: Query) {
  const url = new URL(`/api/v1${path}`, window.location.origin);
  if (query) {
    for (const [k, v] of Object.entries(query)) {
      if (v === undefined || v === null || v === "") continue;
      if (Array.isArray(v)) v.forEach((x) => url.searchParams.append(k, x));
      else url.searchParams.set(k, String(v));
    }
  }
  return url.pathname + url.search;
}

export async function api<T>(
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE",
  path: string,
  opts: { body?: unknown; query?: Query; idempotencyKey?: string; signal?: AbortSignal } = {},
): Promise<T> {
  if (IS_DEMO) {
    // Демо-сборка для статического хостинга: запросы обрабатываются в браузере (src/demo/backend.ts).
    const { demoRequest } = await import("../demo/backend");
    const q: Record<string, string | string[] | undefined> = {};
    for (const [k, v] of Object.entries(opts.query ?? {})) {
      if (v === undefined || v === null || v === "") continue;
      q[k] = Array.isArray(v) ? v : String(v);
    }
    return (await demoRequest(method, path, q, opts.body)) as T;
  }
  const headers: Record<string, string> = { Accept: "application/json" };
  if (opts.idempotencyKey) headers["Idempotency-Key"] = opts.idempotencyKey;
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") {
    const t = csrfToken ?? readCsrfCookie();
    if (t) headers["X-CSRF-Token"] = t;
  }
  let res: Response;
  try {
    res = await fetch(buildUrl(path, opts.query), {
      method,
      headers,
      credentials: "same-origin",
      signal: opts.signal,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
  } catch (error) {
    if (opts.signal?.aborted) throw error;
    throw new ApiError(0, "network", "Сервер недоступен. Проверьте, что API запущен.");
  }
  if (res.status === 204) return undefined as T;
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const e = data?.error;
    throw new ApiError(
      res.status,
      e?.code ?? "http_error",
      e?.message ?? `Ошибка ${res.status}`,
      e?.details,
      e?.request_id,
    );
  }
  return data as T;
}

export const get = <T>(path: string, query?: Query, signal?: AbortSignal) => api<T>("GET", path, { query, signal });
export const post = <T>(path: string, body?: unknown) => api<T>("POST", path, { body });
export const put = <T>(path: string, body?: unknown) => api<T>("PUT", path, { body });
export const patch = <T>(path: string, body?: unknown) => api<T>("PATCH", path, { body });

interface PendingIntent<T> {
  key: string;
  body?: T;
  paymentUncertain?: boolean;
}

function intentSlot(actor: string, path: string, scope: string, query?: Query) {
  return "lichnosti:operation-intent:" + JSON.stringify([actor, buildUrl(path, query), scope]);
}

export function pendingOperationIntent<T>(actor: string, path: string, scope = "", query?: Query): PendingIntent<T> | null {
  try {
    const raw = sessionStorage.getItem(intentSlot(actor, path, scope, query));
    return raw ? JSON.parse(raw) as PendingIntent<T> : null;
  } catch {
    return null;
  }
}

/** Called only by an explicit action. An ambiguous response keeps the same request and key. */
export async function postOperationIntent<T>(
  actor: string,
  path: string,
  opts: { body?: unknown; query?: Query; scope?: string } = {},
): Promise<T> {
  if (!actor) throw new ApiError(401, "unauthenticated", "Войдите снова.");
  if (IS_DEMO) return api<T>("POST", path, opts);
  const scope = opts.scope ?? "";
  const slot = intentSlot(actor, path, scope, opts.query);
  const pending = pendingOperationIntent(actor, path, scope, opts.query);
  if (pending && JSON.stringify(pending.body) !== JSON.stringify(opts.body)) {
    throw new ApiError(409, "local_intent_unresolved", "Повторите отправку с исходным подтверждением.");
  }
  const intent = pending ?? { key: crypto.randomUUID(), body: opts.body };
  try {
    sessionStorage.setItem(slot, JSON.stringify(intent));
  } catch {
    throw new ApiError(0, "intent_storage_unavailable", "Браузер не сохранил ключ запроса. Запуск не отправлен.");
  }
  try {
    const result = await api<T>("POST", path, { ...opts, idempotencyKey: intent.key });
    if (pendingOperationIntent(actor, path, scope, opts.query)?.key === intent.key) sessionStorage.removeItem(slot);
    return result;
  } catch (error) {
    if (error instanceof ApiError && pendingOperationIntent(actor, path, scope, opts.query)?.key === intent.key) {
      if (["payment_outcome_unknown", "payment_confirmation_required"].includes(error.code)) {
        sessionStorage.setItem(slot, JSON.stringify({ ...intent, paymentUncertain: true }));
      } else if (error.status >= 400 && error.status < 500 && error.status !== 408) {
        sessionStorage.removeItem(slot);
      }
    }
    throw error;
  }
}

/** Загрузка файла (multipart). Демо-сборка файлы не принимает. */
export async function upload<T>(path: string, form: FormData, options: { idempotencyKey?: string } = {}): Promise<T> {
  if (IS_DEMO) throw new ApiError(503, "demo_unavailable", "Загрузка файлов работает на рабочем сервере.");
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
  const t = csrfToken ?? readCsrfCookie();
  if (t) headers["X-CSRF-Token"] = t;
  let res: Response;
  try {
    res = await fetch(buildUrl(path), { method: "POST", headers, credentials: "same-origin", body: form });
  } catch {
    throw new ApiError(0, "network", "Сервер недоступен. Проверьте, что API запущен.");
  }
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const e = data?.error;
    throw new ApiError(res.status, e?.code ?? "http_error", e?.message ?? `Ошибка ${res.status}`, e?.details, e?.request_id);
  }
  return data as T;
}
