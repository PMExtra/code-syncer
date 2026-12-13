import { describe, expect, it } from "vitest";

import { ApiError } from "@/api/client";
import { codeText, errorText, pickLocale } from "@/i18n";
import zhCN from "@/locales/zh-CN.json";

describe("pickLocale", () => {
  it("prefers the stored choice, then the browser, then zh-CN", () => {
    expect(pickLocale("zh-CN", ["en-US"])).toBe("zh-CN");
    expect(pickLocale(null, ["zh-TW", "en"])).toBe("zh-CN"); // same language
    expect(pickLocale(null, ["en-US"])).toBe("zh-CN");
    expect(pickLocale("fr", [])).toBe("zh-CN");
  });
});

describe("errorText (REQ-UI-01)", () => {
  it("shows the text for the error code, not the Server's message", () => {
    expect(errorText(new ApiError(401, "INVALID_CREDENTIALS", "invalid username"))).toBe(
      zhCN.errors.INVALID_CREDENTIALS,
    );
  });

  it("keeps the specific message where the text has room for it", () => {
    expect(errorText(new ApiError(422, "VALIDATION_FAILED", "name too long"))).toBe(
      "提交的内容不正确：name too long",
    );
  });

  it("falls back to the message, then to a generic text", () => {
    expect(errorText(new ApiError(500, "SOMETHING_NEW", "it broke"))).toBe("it broke");
    expect(errorText(new ApiError(500, "SOMETHING_NEW", ""))).toBe(zhCN.errors.unknown);
    expect(errorText("weird")).toBe(zhCN.errors.unknown);
  });

  it("names run and result error codes", () => {
    expect(codeText("POLICY_DENIED")).toBe(zhCN.errors.POLICY_DENIED);
    expect(codeText(null)).toBe("");
  });
});

describe("zh-CN messages", () => {
  it("cover every error code the Server and workers send", () => {
    const codes = [
      // core/errors.py ErrorCode
      "AUTH_FAILED", "ACCESS_DENIED", "REPO_NOT_FOUND", "HOST_KEY_MISMATCH", "TLS_ERROR",
      "NETWORK_ERROR", "TIMEOUT", "NON_FAST_FORWARD", "TARGET_CHANGED", "PUSH_REJECTED",
      "LFS_ERROR", "REF_COLLISION", "INVALID_REF_NAME", "POLICY_DENIED", "LEASE_EXPIRED",
      "CANCELED", "INTERNAL_ERROR", "UNKNOWN_ERROR",
      // API errors a person can meet
      "UNAUTHENTICATED", "INVALID_CREDENTIALS", "TOO_MANY_ATTEMPTS", "PASSWORD_CHANGE_REQUIRED",
      "FORBIDDEN", "NOT_FOUND", "VALIDATION_FAILED", "CSRF_FAILED", "ALREADY_EXISTS",
      "VERSION_CONFLICT", "PRECONDITION_REQUIRED", "RUN_FINISHED", "TOO_MANY_REQUESTS",
      "NO_WORKER", "JOB_DISABLED", "SSH_URL_INVALID", "SSH_KNOWN_HOSTS_INVALID",
      "SSH_KEY_INVALID", "SSH_KEY_ENCRYPTED",
    ];
    const missing = codes.filter((c) => !(c in zhCN.errors));
    expect(missing).toEqual([]);
  });
});
