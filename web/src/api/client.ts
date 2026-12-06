// A thin fetch wrapper: JSON in and out, CSRF on writes, uniform errors (design §15).

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;

  constructor(status: number, code: string, message: string, details: Record<string, unknown> = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

let csrfToken = "";
let onUnauthenticated: () => void = () => {};

export function setCsrfToken(token: string): void {
  csrfToken = token;
}

/** Called when the session has ended, so that the app can send the user to log in. */
export function setUnauthenticatedHandler(handler: () => void): void {
  onUnauthenticated = handler;
}

export type Query = Record<string, string | number | undefined | null>;

export function withQuery(path: string, query: Query = {}): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
  }
  const text = params.toString();
  return text ? `${path}?${text}` : path;
}

async function toError(response: Response): Promise<ApiError> {
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // not JSON: a proxy page or an empty body
  }
  if (body && typeof body === "object" && "error_code" in body) {
    const b = body as { error_code: string; message?: string; details?: Record<string, unknown> };
    return new ApiError(response.status, b.error_code, b.message ?? "", b.details ?? {});
  }
  return new ApiError(response.status, `HTTP_${response.status}`, response.statusText);
}

export async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  options: { text?: boolean; quietUnauthenticated?: boolean; ifMatch?: number } = {},
): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.ifMatch !== undefined) headers["If-Match"] = `"${options.ifMatch}"`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && csrfToken) headers["X-CSRF-Token"] = csrfToken;
  let response: Response;
  try {
    response = await fetch(`/api/v1${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: "same-origin",
    });
  } catch (exc) {
    throw new ApiError(0, "NETWORK_UNAVAILABLE", exc instanceof Error ? exc.message : String(exc));
  }
  if (!response.ok) {
    const error = await toError(response);
    if (error.status === 401 && error.code === "UNAUTHENTICATED" && !options.quietUnauthenticated) {
      onUnauthenticated();
    }
    throw error;
  }
  if (response.status === 204) return undefined as T;
  if (options.text) return (await response.text()) as T;
  return (await response.json()) as T;
}
