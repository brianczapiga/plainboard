import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

/** The current time, refreshed on an interval, for durations that keep counting on screen. */
export function useNow(intervalMs = 30_000): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return now;
}

/** Formats a span of work: "<1m", "12m", "2h 5m", "3d 4h". */
export function useDuration() {
  const { t } = useTranslation();
  return useCallback(
    (seconds: number): string => {
      const minutes = Math.floor(seconds / 60);
      if (minutes < 1) return t("time.now");
      if (minutes < 60) return t("time.minutes", { n: minutes });
      const hours = Math.floor(minutes / 60);
      if (hours < 24) return minutes % 60 ? t("time.hoursMinutes", { h: hours, m: minutes % 60 }) : t("time.hours", { n: hours });
      return hours % 24 ? t("time.daysHours", { d: Math.floor(hours / 24), h: hours % 24 }) : t("time.days", { n: Math.floor(hours / 24) });
    },
    [t],
  );
}

/** The real work on a ticket so far, counting on while one of its turns works. */
export function useWorkSeconds(task: { work_seconds: number; working_since: string[] }): number {
  const now = useNow(task.working_since.length ? 30_000 : 3_600_000);
  return task.work_seconds + task.working_since.reduce((sum, iso) => sum + Math.max(0, (now - Date.parse(iso)) / 1000 || 0), 0);
}

/** Formats how long ago a timestamp was, as one short unit ("12m", "2h"). */
export function useSince(intervalMs = 30_000) {
  const { t } = useTranslation();
  const now = useNow(intervalMs);
  return useCallback(
    (iso: string | null | undefined): string => {
      if (!iso) return "";
      const minutes = Math.floor((now - Date.parse(iso)) / 60_000);
      if (!Number.isFinite(minutes)) return "";
      if (minutes < 1) return t("time.now");
      if (minutes < 60) return t("time.minutes", { n: minutes });
      const hours = Math.floor(minutes / 60);
      return hours < 24 ? t("time.hours", { n: hours }) : t("time.days", { n: Math.floor(hours / 24) });
    },
    [now, t],
  );
}
