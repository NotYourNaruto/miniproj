const HAS_TZ_REGEX = /(Z|[+-]\d{2}:\d{2})$/i;

export function parseUtcDate(isoString) {
  if (!isoString) return null;
  const trimmed = String(isoString).trim();
  if (!trimmed) return null;
  const normalizedSpace = trimmed.replace(" ", "T");
  const withTz = HAS_TZ_REGEX.test(normalizedSpace) ? normalizedSpace : `${normalizedSpace}Z`;
  const parsed = new Date(withTz);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

export function formatIST(isoString) {
  const dt = parseUtcDate(isoString);
  if (!dt) return "—";
  return new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    dateStyle: "medium",
    timeStyle: "short",
  }).format(dt);
}
