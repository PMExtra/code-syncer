import { getCurrentScope, onScopeDispose, ref } from "vue";

import { ApiError } from "@/api/client";
import { api } from "@/api/endpoints";
import type { Inspection, InspectionInput } from "@/api/types";
import { codeText, errorText, i18n } from "@/i18n";

const POLL_MS = 1000;

/** Whether a finished inspection or connection test found the credential working. */
export function inspectionPassed(task: Inspection | null): boolean {
  return (
    task !== null &&
    task.status === "succeeded" &&
    !task.error_code &&
    (task.token === null || task.token.active) &&
    task.connected !== false
  );
}

/**
 * The platform would not describe the token (HTTP 403: it has no API scope) but did not
 * reject it either. Such a token is not kept as a platform token; it can only be kept
 * as a plain git credential (design §11.1).
 */
export function inspectionUndescribed(task: Inspection | null): boolean {
  return (
    task !== null &&
    task.status === "failed" &&
    task.error_code === "ACCESS_DENIED" &&
    task.token === null &&
    task.connected !== false
  );
}

/** What went wrong in a finished inspection, for the user; "" when it passed. */
export function inspectionProblem(task: Inspection | null): string {
  const { t } = i18n.global;
  if (task === null || inspectionPassed(task)) return "";
  if (task.status === "expired") return t("inspection.expired");
  if (task.error_code) return codeText(task.error_code, task.error_message);
  if (task.token && !task.token.active) return t("inspection.inactive");
  return t("inspection.failed");
}

/** Run an inspection on a worker and poll it until it ends (design §11.1). */
export function useInspection(team: string, pollMs = POLL_MS) {
  const result = ref<Inspection | null>(null);
  const running = ref(false);
  const error = ref("");
  let generation = 0;

  async function start(input: InspectionInput): Promise<Inspection | null> {
    const mine = ++generation;
    running.value = true;
    error.value = "";
    result.value = null;
    try {
      let task = await api.inspect(team, input);
      while (task.status === "pending" || task.status === "running") {
        await new Promise((resolve) => setTimeout(resolve, pollMs));
        if (mine !== generation) return null;
        try {
          task = await api.inspection(team, task.id);
        } catch (exc) {
          // The Server drops a task some time after it ends.
          if (exc instanceof ApiError && exc.status === 404) task = { ...task, status: "expired" };
          else throw exc;
        }
      }
      if (mine !== generation) return null;
      result.value = task;
      return task;
    } catch (exc) {
      if (mine === generation) error.value = errorText(exc);
      return null;
    } finally {
      if (mine === generation) running.value = false;
    }
  }

  function reset(): void {
    generation++;
    running.value = false;
    result.value = null;
    error.value = "";
  }

  if (getCurrentScope()) onScopeDispose(reset);
  return { result, running, error, start, reset };
}
