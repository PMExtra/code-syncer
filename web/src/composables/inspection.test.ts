import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/api/client";
import { api } from "@/api/endpoints";
import type { Inspection } from "@/api/types";
import {
  inspectionPassed,
  inspectionProblem,
  inspectionUndescribed,
  useInspection,
} from "@/composables/inspection";

vi.mock("@/api/endpoints", () => ({ api: { inspect: vi.fn(), inspection: vi.fn() } }));

const task = (over: Partial<Inspection> = {}): Inspection => ({
  id: "t1",
  status: "pending",
  created_at: "2026-12-06T00:00:00Z",
  expires_at: "2026-12-06T00:01:00Z",
  token: null,
  connected: null,
  error_code: null,
  error_message: "",
  credential_updated: false,
  ...over,
});
const token = { name: "bot", active: true, expires_at: "2027-01-31", scopes: ["api"], can_rotate: true };

describe("useInspection (REQ-SRV-05)", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.useRealTimers();
    vi.mocked(api.inspect).mockReset();
    vi.mocked(api.inspection).mockReset();
  });

  it("polls until the task ends", async () => {
    vi.mocked(api.inspect).mockResolvedValue(task());
    vi.mocked(api.inspection)
      .mockResolvedValueOnce(task({ status: "running" }))
      .mockResolvedValueOnce(task({ status: "succeeded", token }));
    const inspection = useInspection("t", 10);
    const done = inspection.start({ git_server_id: "s", secret: "x".repeat(20) });
    expect(inspection.running.value).toBe(true);
    await vi.runAllTimersAsync();
    expect((await done)?.status).toBe("succeeded");
    expect(inspectionPassed(inspection.result.value)).toBe(true);
    expect(inspection.running.value).toBe(false);
  });

  it("explains a missing worker (UX-CRED-05)", async () => {
    vi.mocked(api.inspect).mockRejectedValue(new ApiError(409, "NO_WORKER", "no online worker"));
    const inspection = useInspection("t", 10);
    await inspection.start({ credential_id: "c" });
    expect(inspection.error.value).toContain("Worker");
  });

  it("treats a dropped task as expired", async () => {
    vi.mocked(api.inspect).mockResolvedValue(task());
    vi.mocked(api.inspection).mockRejectedValue(new ApiError(404, "NOT_FOUND", ""));
    const inspection = useInspection("t", 10);
    const done = inspection.start({ credential_id: "c" });
    await vi.runAllTimersAsync();
    expect((await done)?.status).toBe("expired");
  });

  it("ignores a superseded run", async () => {
    vi.mocked(api.inspect).mockResolvedValue(task());
    vi.mocked(api.inspection).mockResolvedValue(task({ status: "succeeded", token }));
    const inspection = useInspection("t", 10);
    const first = inspection.start({ credential_id: "c" });
    inspection.reset();
    await vi.runAllTimersAsync();
    expect(await first).toBeNull();
    expect(inspection.result.value).toBeNull();
  });
});

describe("inspection outcome", () => {
  it("tells a token the platform would not describe from a rejected one (REQ-SRV-05)", () => {
    expect(inspectionUndescribed(task({ status: "failed", error_code: "ACCESS_DENIED" }))).toBe(true);
    expect(inspectionUndescribed(task({ status: "failed", error_code: "AUTH_FAILED" }))).toBe(false);
    expect(inspectionUndescribed(task({ status: "failed", error_code: "ACCESS_DENIED", connected: false }))).toBe(false);
    expect(inspectionUndescribed(task({ status: "succeeded", token }))).toBe(false);
  });

  it("fails a rejected or inactive token", () => {
    expect(inspectionPassed(task({ status: "failed", error_code: "AUTH_FAILED" }))).toBe(false);
    expect(inspectionProblem(task({ status: "failed", error_code: "AUTH_FAILED" }))).toContain("凭据无效");
    const inactive = task({ status: "succeeded", token: { ...token, active: false } });
    expect(inspectionPassed(inactive)).toBe(false);
    expect(inspectionProblem(inactive)).not.toBe("");
    expect(inspectionPassed(task({ status: "succeeded", connected: false }))).toBe(false);
  });
});
