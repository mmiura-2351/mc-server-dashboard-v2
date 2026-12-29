/**
 * The claims of a JWT access token, read without verifying it (the API verifies
 * it). Each is `undefined` for a token that is not a JWT carrying it.
 */
export function accessTokenClaims(token: string): {
  /** The user's id. */
  sub?: string;
  /** The expiry, in seconds since the epoch. */
  exp?: number;
} {
  const payload = token.split(".")[1];
  if (payload === undefined) {
    return {};
  }
  try {
    const base64 = payload.replace(/-/g, "+").replace(/_/g, "/");
    const claims: unknown = JSON.parse(atob(base64));
    if (typeof claims !== "object" || claims === null) {
      return {};
    }
    const { sub, exp } = claims as { sub?: unknown; exp?: unknown };
    return {
      sub: typeof sub === "string" ? sub : undefined,
      exp: typeof exp === "number" ? exp : undefined,
    };
  } catch {
    return {};
  }
}
