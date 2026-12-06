import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError, request, setCsrfToken, setUnauthenticatedHandler, withQuery } from "./client";

function respond(status: number, body: unknown, contentType = "application/json"): Response {
  const text = typeof body === "string" ? body : JSON.stringify(body);
  return new Response(status === 204 ? null : text, {
    status,
    headers: { "Content-Type": contentType },
  });
}

describe("request", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
    setCsrfToken("csrf-1");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    fetchMock.mockReset();
    setUnauthenticatedHandler(() => {});
  });

  it("sends the CSRF token on writes only", async () => {
    fetchMock.mockImplementation(async () => respond(200, { ok: true }));
    await request("GET", "/me");
    await request("POST", "/auth/logout", { a: 1 });
    const [getUrl, getInit] = fetchMock.mock.calls[0]!;
    const [, postInit] = fetchMock.mock.calls[1]!;
    expect(getUrl).toBe("/api/v1/me");
    expect(getInit.headers["X-CSRF-Token"]).toBeUndefined();
    expect(postInit.headers["X-CSRF-Token"]).toBe("csrf-1");
    expect(postInit.body).toBe('{"a":1}');
  });

  it("turns the uniform error body into an ApiError", async () => {
    fetchMock.mockResolvedValue(
      respond(422, { error_code: "VALIDATION_FAILED", message: "bad", details: { x: 1 } }),
    );
    const error = await request("POST", "/x", {}).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 422, code: "VALIDATION_FAILED", message: "bad" });
    expect((error as ApiError).details).toEqual({ x: 1 });
  });

  it("names errors without a body by their status", async () => {
    fetchMock.mockResolvedValue(respond(502, "<html>proxy</html>", "text/html"));
    await expect(request("GET", "/x")).rejects.toMatchObject({ code: "HTTP_502" });
  });

  it("reports a network failure", async () => {
    fetchMock.mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(request("GET", "/x")).rejects.toMatchObject({ code: "NETWORK_UNAVAILABLE" });
  });

  it("tells the app when the session has ended, unless asked not to", async () => {
    const ended = vi.fn();
    setUnauthenticatedHandler(ended);
    fetchMock.mockImplementation(async () => respond(401, { error_code: "UNAUTHENTICATED" }));
    await expect(request("GET", "/me", undefined, { quietUnauthenticated: true })).rejects.toThrow();
    expect(ended).not.toHaveBeenCalled();
    await expect(request("GET", "/teams/a/jobs")).rejects.toThrow();
    expect(ended).toHaveBeenCalledOnce();
  });

  it("returns nothing for 204 and text when asked", async () => {
    fetchMock.mockResolvedValueOnce(respond(204, ""));
    await expect(request("POST", "/x")).resolves.toBeUndefined();
    fetchMock.mockResolvedValueOnce(respond(200, "line 1\n", "text/plain"));
    await expect(request("GET", "/log", undefined, { text: true })).resolves.toBe("line 1\n");
  });
});

describe("withQuery", () => {
  it("drops empty values and encodes the rest", () => {
    expect(withQuery("/runs", { job_id: "a b", cursor: null, status: "", limit: 5 })).toBe(
      "/runs?job_id=a+b&limit=5",
    );
    expect(withQuery("/runs", {})).toBe("/runs");
  });
});
