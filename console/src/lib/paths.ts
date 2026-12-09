/** The admin API paths the console may call, by method. Anything else is refused before any
 * request leaves the console server, so a bug in a page cannot reach other admin endpoints. */
const ID = "[0-9a-f-]{36}";
const NAME = "[A-Za-z0-9._/-]{1,128}";

const ALLOWED: Record<"GET" | "POST" | "PUT" | "DELETE", RegExp[]> = {
  GET: [
    /^\/admin\/v1\/whoami$/,
    /^\/admin\/v1\/tenants(\?.*)?$/,
    /^\/admin\/v1\/config$/,
    /^\/admin\/v1\/audit(\?.*)?$/,
    /^\/admin\/v1\/audit\/verify(\?.*)?$/,
    /^\/admin\/v1\/credentials(\?.*)?$/,
    /^\/admin\/v1\/evaluations\/runs(\?.*)?$/,
    /^\/admin\/v1\/evaluations\/runs\/[a-z0-9][a-z0-9._-]{0,199}$/,
    /^\/admin\/v1\/evaluations\/compare\?.*$/,
    new RegExp(`^/admin/v1/tenants/${ID}$`),
    new RegExp(
      `^/admin/v1/tenants/${ID}/(projects|keys|budget|limits|models|routes|shadow-policies|decisions|usage|audit)(\\?.*)?$`,
    ),
    new RegExp(`^/admin/v1/tenants/${ID}/decisions/${ID}$`),
    new RegExp(`^/admin/v1/tenants/${ID}/projects/${ID}/budget$`),
    new RegExp(`^/admin/v1/tenants/${ID}/routes/${NAME}$`),
    new RegExp(`^/admin/v1/tenants/${ID}/shadow-policies/[A-Za-z0-9._-]{1,64}/report$`),
    /^\/readyz$/,
  ],
  POST: [
    new RegExp(`^/admin/v1/tenants/${ID}/routes$`),
    new RegExp(`^/admin/v1/tenants/${ID}/(suspend|resume)$`),
    new RegExp(`^/admin/v1/tenants/${ID}/routes/${NAME}/(activate|deactivate)$`),
    new RegExp(`^/admin/v1/tenants/${ID}/keys$`),
    new RegExp(`^/admin/v1/tenants/${ID}/keys/${ID}/revoke$`),
    new RegExp(`^/admin/v1/tenants/${ID}/projects$`),
    new RegExp(`^/admin/v1/tenants/${ID}/shadow-policies/[A-Za-z0-9._-]{1,64}/state$`),
    new RegExp(`^/admin/v1/tenants/${ID}/cache/purge$`),
    /^\/admin\/v1\/credentials$/,
    new RegExp(`^/admin/v1/credentials/${ID}/revoke$`),
  ],
  PUT: [
    new RegExp(`^/admin/v1/tenants/${ID}/budget$`),
    new RegExp(`^/admin/v1/tenants/${ID}/limits$`),
    new RegExp(`^/admin/v1/tenants/${ID}/keys/${ID}/limits$`),
  ],
  DELETE: [],
};

export type Method = keyof typeof ALLOWED;

export function isAllowed(method: Method, path: string): boolean {
  if (path.includes("..") || path.includes("//") || path.includes("#")) return false;
  return ALLOWED[method].some((pattern) => pattern.test(path));
}
