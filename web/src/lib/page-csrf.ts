let known: string | null = null;

/** The token from the page's own look at the session. A write that must outlive the page has no time to ask for one. */
export function rememberCsrf(token: unknown) {
  known = typeof token === "string" && token ? token : null;
}

export const knownCsrf = () => known;
