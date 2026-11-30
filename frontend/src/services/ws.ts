export function wsUrl(path: string): string {
  const normalizedPath = path.startsWith("/") ? path : `/${path}`;
  const explicit = (import.meta.env.VITE_WS_URL as string | undefined)?.trim();
  if (explicit) {
    const base = explicit.replace(/\/+$/, "").replace(/^http/, "ws");
    return `${base}${normalizedPath}`;
  }

  const apiBase = (import.meta.env.VITE_API_URL as string | undefined)?.trim();
  if (apiBase && /^https?:\/\//i.test(apiBase)) {
    const origin = apiBase.replace(/\/api\/?$/, "").replace(/\/+$/, "").replace(/^http/, "ws");
    return `${origin}${normalizedPath}`;
  }

  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${normalizedPath}`;
}
