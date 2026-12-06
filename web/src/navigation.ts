/** Where to go after logging in: only paths inside this app, never another site. */
export function safeRedirect(value: unknown): string {
  if (typeof value !== "string" || !value.startsWith("/")) return "/";
  // "//host" and "/\host" are read by browsers as another origin.
  if (value.startsWith("//") || value.startsWith("/\\")) return "/";
  return value;
}
