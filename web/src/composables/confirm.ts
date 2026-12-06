import { ElMessage, ElMessageBox } from "element-plus";

import { errorText, i18n } from "@/i18n";

/** Ask before something that cannot be undone; true when the user agreed. */
export async function confirmed(message: string, confirmText?: string): Promise<boolean> {
  const { t } = i18n.global;
  try {
    await ElMessageBox.confirm(message, t("app.confirm"), {
      type: "warning",
      confirmButtonText: confirmText ?? t("app.confirm"),
      cancelButtonText: t("app.cancel"),
    });
    return true;
  } catch {
    return false;
  }
}

/** Run an action, reporting success or the API error as a message; true when it worked. */
export async function attempt(action: () => Promise<unknown>, done?: string): Promise<boolean> {
  try {
    await action();
    if (done) ElMessage.success(done);
    return true;
  } catch (exc) {
    ElMessage.error(errorText(exc));
    return false;
  }
}
