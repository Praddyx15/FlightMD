"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import { AlertTriangle, ArrowLeftRight, TrendingUp } from "lucide-react";
import { useTranslations } from "next-intl";
import { AirframeAuthError, getAirframeConfig, getAppliedChanges, getTrends } from "@/lib/api";
import type { AirframeConfigResponse, ChangesPage, TrendsResponse } from "@/lib/types";
import { fmtDateTime, fmtScore } from "@/lib/format";
import { TONE_CLASSES, findingsHoldScore, scoreColour, scoreTone } from "@/lib/utils";
import { useErrorText } from "@/lib/errors";
import { useLabels } from "@/lib/useLabels";
import { useUnits } from "@/lib/units";
import { TrendLineChart, type TrendSeriesPoint } from "@/components/charts/TrendLineChart";
import { MaintenancePanel } from "@/components/airframe/MaintenancePanel";
import { AlertsPanel } from "@/components/airframe/AlertsPanel";
import { ChangesPanel } from "@/components/airframe/ChangesPanel";
import { AirframeLocked, AirframeTokenInfo } from "@/components/airframe/AirframeAccess";

function decodeLabel(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  try {
    return decodeURIComponent(raw);
  } catch {
    return null; // malformed %-escape in a hand-typed URL
  }
}

type Load =
  | { phase: "loading" }
  | { phase: "locked"; error: AirframeAuthError }
  | { phase: "error"; message: string }
  // changes is null when the API doesn't have the endpoint (older server)
  | { phase: "ready"; trends: TrendsResponse; config: AirframeConfigResponse; changes: ChangesPage | null };

export default function AirframeTrendsPage() {
  const t = useTranslations("airframe");
  const errText = useErrorText();
  const labels = useLabels();
  const units = useUnits();
  const params = useParams();
  const router = useRouter();
  const label = decodeLabel(params?.label);

  const [load, setLoad] = useState<Load>({ phase: "loading" });
  const [reloadKey, setReloadKey] = useState(0);
  const [selected, setSelected] = useState<string[]>([]);
  const [older, setOlder] = useState<{ busy: boolean; error: string | null }>({ busy: false, error: null });

  useEffect(() => {
    if (!label) return;
    let cancelled = false;
    setLoad({ phase: "loading" });
    setOlder({ busy: false, error: null });
    (async () => {
      const [tr, c, ch] = await Promise.allSettled([getTrends(label), getAirframeConfig(label), getAppliedChanges(label)]);
      if (cancelled) return;
      const auth = [tr, c].find(
        (r): r is PromiseRejectedResult => r.status === "rejected" && r.reason instanceof AirframeAuthError
      );
      if (auth) setLoad({ phase: "locked", error: auth.reason as AirframeAuthError });
      else if (tr.status === "rejected") setLoad({ phase: "error", message: errText(tr.reason, "trends") });
      else if (c.status === "rejected") setLoad({ phase: "error", message: errText(c.reason, "airframeConfig") });
      else setLoad({ phase: "ready", trends: tr.value, config: c.value, changes: ch.status === "fulfilled" ? ch.value : null });
    })();
    return () => {
      cancelled = true;
    };
  }, [label, reloadKey, errText]);

  const reload = () => setReloadKey((k) => k + 1);

  if (!label) {
    return <p className="px-4 py-20 text-center text-sm text-fg-muted">{t("malformed")}</p>;
  }

  if (load.phase === "loading") {
    return <p className="px-4 py-20 text-center text-sm text-fg-muted" role="status">{t("loading", { label })}</p>;
  }

  if (load.phase === "locked") {
    return (
      <div className="px-4 py-12">
        <AirframeLocked label={label} error={load.error} onUnlocked={reload} />
      </div>
    );
  }

  if (load.phase === "error") {
    return (
      <div className="mx-auto max-w-xl px-4 py-20 text-center" role="alert">
        <h1 className="mb-2 flex items-center justify-center gap-2 text-value font-semibold">
          <AlertTriangle aria-hidden className="h-5 w-5 text-caution" />
          {t("loadFailed", { label })}
        </h1>
        <p className="text-sm text-fg-muted">{load.message}</p>
        <button type="button" onClick={reload} className="btn mt-6">{t("retry")}</button>
      </div>
    );
  }

  const { trends, config, changes } = load;
  const setConfig = (c: AirframeConfigResponse) => setLoad({ ...load, config: c });
  const flights = trends.flights;
  // flights keep their number in the whole history while only the newest are loaded
  const skipped = Math.max(0, trends.flight_count - flights.length);

  async function loadOlder() {
    const before = flights[0].report_id;
    setOlder({ busy: true, error: null });
    try {
      const page = await getTrends(trends.airframe_label, before);
      setLoad((prev) =>
        // another airframe, or a reload, may have taken over in the meantime
        prev.phase === "ready" && prev.trends.flights[0]?.report_id === before
          ? { ...prev, trends: { ...page, flights: [...page.flights, ...prev.trends.flights] } }
          : prev
      );
      setOlder({ busy: false, error: null });
    } catch (e) {
      setOlder({ busy: false, error: errText(e, "trends") });
    }
  }

  function toggleSelect(id: string) {
    setSelected((prev) => {
      if (prev.includes(id)) return prev.filter((x) => x !== id);
      return prev.length >= 2 ? [prev[1], id] : [...prev, id];
    });
  }

  function compare() {
    // flights come oldest first, so index order is flight order
    const [a, b] = [...selected].sort(
      (x, y) => flights.findIndex((f) => f.report_id === x) - flights.findIndex((f) => f.report_id === y)
    );
    router.push(`/compare?a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`);
  }

  const header = (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-3">
        <div className="min-w-0 flex-1">
          <h1 className="flex items-center gap-2 text-value font-semibold">
            <TrendingUp aria-hidden className="h-5 w-5 text-accent" />
            {label}
          </h1>
          <p className="text-sm text-fg-muted">
            {t.rich("flightCount", { count: trends.flight_count, num: (chunks) => <span className="num">{chunks}</span> })}
          </p>
        </div>
        {selected.length === 2 && (
          <button type="button" onClick={compare} className="btn-primary">
            <ArrowLeftRight aria-hidden className="h-4 w-4" />
            {t("compare")}
          </button>
        )}
      </div>
      <AirframeTokenInfo label={label} onForget={reload} />
    </div>
  );

  const panels = (
    <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-2">
      <MaintenancePanel airframeLabel={label} config={config} onUpdated={setConfig} />
      <AlertsPanel airframeLabel={label} config={config} onUpdated={setConfig} />
    </div>
  );

  if (trends.flight_count === 0) {
    return (
      <div className="mx-auto max-w-5xl space-y-8 px-4 py-8">
        {header}
        <p className="panel p-4 text-sm text-fg-muted">
          {t("noFlights", { label })} <Link href="/">{t("upload")}</Link>
        </p>
        {panels}
      </div>
    );
  }

  const scorePoints: TrendSeriesPoint[] = flights.map((f, i) => ({ x: skipped + i, y: f.overall_score, label: f.file_name }));
  // first flight scored under the 1.8 rule, when there are older ones to compare it wiht
  const held = flights.findIndex((f) => findingsHoldScore(f.schema_version));
  const mark = held > 0 ? { x: skipped + held, label: t("newRule") } : undefined;
  const moduleKeys = Array.from(new Set(flights.flatMap((f) => Object.keys(f.module_scores))));
  const metricKeys = Array.from(new Set(flights.flatMap((f) => Object.keys(f.key_metrics)))).sort();

  return (
    <div className="mx-auto max-w-5xl space-y-8 px-4 py-8">
      {header}

      {trends.has_more && (
        <div className="flex flex-wrap items-center gap-3 text-sm text-fg-muted">
          <span>{t("olderShown", { shown: flights.length, total: trends.flight_count })}</span>
          <button type="button" onClick={loadOlder} disabled={older.busy} className="btn">
            {older.busy ? t("loadingOlder") : t("loadOlder")}
          </button>
          {older.error && <span role="alert">{older.error}</span>}
        </div>
      )}

      <section aria-labelledby="overall-h" className="panel p-4">
        <h2 id="overall-h" className="mb-2 text-sm font-semibold">{t("overallTitle")}</h2>
        <TrendLineChart points={scorePoints} yDomain={[0, 100]} digits={0} title={t("overall")} mark={mark} />
        {mark && <p className="mt-2 text-xs text-fg-muted">{t("newRuleNote", { n: mark.x + 1 })}</p>}
      </section>

      <section aria-labelledby="modules-h" className="space-y-3">
        <h2 id="modules-h" className="text-base font-semibold">{t("modulesTitle")}</h2>
        <p className="text-xs text-fg-muted">{t("modulesNote")}</p>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {moduleKeys.map((mod) => {
            // missing or null = skipped / not assessed: a gap, never 100
            const points = flights.map((f, i) => {
              const v = f.module_scores[mod];
              return { x: skipped + i, y: typeof v === "number" ? v : null, label: f.file_name };
            });
            const latest = [...points].reverse().find((p) => p.y !== null)?.y ?? null;
            const name = labels.module(mod);
            return (
              <div key={mod} className="panel p-3">
                <div className="mb-1 flex items-center justify-between">
                  <h3 className="text-sm font-semibold">{name}</h3>
                  <span className="num text-xs" style={latest !== null ? { color: scoreColour(latest) } : undefined}>
                    {latest === null ? t("notAssessed") : fmtScore(latest)}
                  </span>
                </div>
                <TrendLineChart points={points} yDomain={[0, 100]} height={110} digits={0} title={name} />
              </div>
            );
          })}
        </div>
      </section>

      {metricKeys.length > 0 && (
        <section aria-labelledby="metrics-h" className="space-y-3">
          <h2 id="metrics-h" className="text-base font-semibold">{t("metricsTitle")}</h2>
          <p className="text-xs text-fg-muted">{t("metricsNote")}</p>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {metricKeys.map((key) => {
              const meta = labels.metric(key, units);
              const points = flights.map((f, i) => {
                const v = f.key_metrics[key];
                return { x: skipped + i, y: labels.convert(key, typeof v === "number" ? v : null, units), label: f.file_name };
              });
              return (
                <div key={key} className="panel p-3">
                  <h3 className="mb-1 text-sm font-semibold">{meta.label}</h3>
                  <TrendLineChart points={points} unit={meta.unit} digits={meta.digits} height={110} title={meta.label} />
                </div>
              );
            })}
          </div>
        </section>
      )}

      {changes && <ChangesPanel airframeLabel={label} first={changes} />}

      {panels}

      <section aria-labelledby="history-h" className="space-y-3">
        <h2 id="history-h" className="text-base font-semibold">{t("historyTitle")}</h2>
        <p className="text-xs text-fg-muted">{t("historyNote")}</p>
        <ul className="panel divide-y">
          {[...flights].reverse().map((f) => (
            <li key={f.report_id} className="flex items-center gap-3 px-3 py-2.5">
              <input
                type="checkbox"
                id={`sel-${f.report_id}`}
                checked={selected.includes(f.report_id)}
                onChange={() => toggleSelect(f.report_id)}
                className="h-4 w-4 shrink-0 accent-[var(--accent)] pointer-coarse:h-6 pointer-coarse:w-6"
              />
              <label htmlFor={`sel-${f.report_id}`} className="sr-only">{t("select", { name: f.file_name })}</label>
              <div className="min-w-0 flex-1">
                <Link href={`/report/${encodeURIComponent(f.report_id)}`} className="block truncate text-sm font-medium text-fg hover:underline">
                  {f.file_name}
                </Link>
                <div className="text-xs text-fg-muted">{t("uploaded", { date: fmtDateTime(new Date(f.created_at * 1000)) })}</div>
              </div>
              <span className={`num shrink-0 rounded-sm border px-1.5 py-px text-xs font-semibold ${TONE_CLASSES[scoreTone(f.overall_score)]}`}>
                {f.letter_grade} · {fmtScore(f.overall_score)}
              </span>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
