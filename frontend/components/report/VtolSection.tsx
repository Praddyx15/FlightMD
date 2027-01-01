"use client";

import { useTranslations } from "next-intl";
import type { FlightMDReport, VtolFlight } from "@/lib/types";
import { DASH, fmtClock, fmtFixed, fmtNum, fmtQty, isNum } from "@/lib/format";
import { useUnits } from "@/lib/units";
import { cn } from "@/lib/utils";

const TH = "label px-1.5 py-1.5 sm:px-3";
const TD = "num whitespace-nowrap px-1.5 py-1.5 text-right sm:px-3";

// Only a VTOL's report has this (schema 1.8); every other one renders nothing here.
// TODO draw v.phases as a strip along the flight, like the findings timeline
export function VtolSection({ report }: { report: FlightMDReport }) {
  const t = useTranslations("vtol");
  const v = report.analyser_results.find((r) => r.vtol)?.vtol;
  if (!v) return null;

  const facts: [string, string][] = [
    [t("hover"), fmtNum(v.hover_s, 0, "s")],
    [t("forward"), fmtNum(v.forward_s, 0, "s")],
    [t("inTransition"), fmtNum(v.transition_s, 0, "s")],
  ];
  if (isNum(v.hover_current_a)) facts.push([t("hoverCurrent"), fmtNum(v.hover_current_a, 1, "A")]);
  if (isNum(v.hover_sag_per_cell_v)) facts.push([t("hoverSag"), fmtFixed(v.hover_sag_per_cell_v, 2, "V")]);

  return (
    <section id="vtol" aria-labelledby="vtol-h" className="scroll-mt-4 space-y-3">
      <h2 id="vtol-h" className="text-base font-semibold">
        {t("title")}
        {v.kind && <span className="font-normal text-fg-muted"> · {t(`kinds.${v.kind}`)}</span>}
      </h2>

      <dl className="panel flex flex-wrap gap-x-6 gap-y-2 px-3 py-2">
        {facts.map(([label, value]) => (
          <div key={label}>
            <dt className="label">{label}</dt>
            <dd className="num text-sm">{value}</dd>
          </div>
        ))}
      </dl>

      <div className="grid items-start gap-3 lg:grid-cols-2">
        {v.transitions.length > 0 && <Transitions list={v.transitions} />}
        {v.motors.length > 0 && <Motors list={v.motors} />}
      </div>

      {v.not_available.length > 0 && (
        <div className="text-xs text-fg-muted">
          <h3 className="font-semibold">{t("notAvailable")}</h3>
          <ul className="mt-1 list-disc space-y-0.5 pl-5">
            {v.not_available.map((line) => <li key={line}>{line}</li>)}
          </ul>
        </div>
      )}
    </section>
  );
}

function Transitions({ list }: { list: VtolFlight["transitions"] }) {
  const t = useTranslations("vtol");
  const units = useUnits();
  return (
    <div className="panel relative overflow-x-auto">
      <table className="w-full text-xs">
        <caption className="sr-only">{t("transitions")}</caption>
        <thead>
          <tr className="border-b bg-elevated text-left">
            <th scope="col" className={TH}>{t("transition")}</th>
            <th scope="col" className={TH}>{t("result")}</th>
            <th scope="col" className={cn(TH, "text-right")}>{t("took")}</th>
            <th scope="col" className={cn(TH, "text-right")}>{t("heightLost")}</th>
            <th scope="col" className={cn(TH, "text-right")}>{t("airspeed")}</th>
          </tr>
        </thead>
        <tbody>
          {list.map((x) => (
            <tr key={x.t_start_s} className="border-b last:border-b-0">
              <th scope="row" className="px-1.5 py-1.5 text-left font-normal sm:px-3">
                {t(`to.${x.direction}`)} <span className="num whitespace-nowrap text-fg-muted">{fmtClock(x.t_start_s)}</span>
              </th>
              <td className={cn("px-1.5 py-1.5 sm:px-3", x.outcome === "failed" && "font-semibold text-critical",
                x.outcome === "aborted" && "font-semibold text-caution")}>
                {t(`outcomes.${x.outcome}`)}
              </td>
              <td className={TD}>{fmtNum(x.duration_s, 1, "s")}</td>
              <td className={TD}>{fmtQty(x.height_lost_m, "altitude", units, 1)}</td>
              {/* the way back to hover has none: it slows down */}
              <td className={TD}>{x.direction === "to_forward" ? fmtQty(x.airspeed_reached_ms, "speed", units, 1) : DASH}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Motors({ list }: { list: VtolFlight["motors"] }) {
  const t = useTranslations("vtol");
  return (
    <div className="panel relative overflow-x-auto">
      <table className="w-full text-xs">
        <caption className="sr-only">{t("motors")}</caption>
        <thead>
          <tr className="border-b bg-elevated text-left">
            <th scope="col" className={TH}>{t("motor")}</th>
            <th scope="col" className={cn(TH, "text-right")}>{t("typical")}</th>
            <th scope="col" className={cn(TH, "text-right")}>{t("peak")}</th>
            <th scope="col" className={cn(TH, "text-right")}>{t("headroom")}</th>
            <th scope="col" className={cn(TH, "text-right")}>{t("atLimit")}</th>
          </tr>
        </thead>
        <tbody>
          {list.map((m) => (
            <tr key={m.motor} className="border-b last:border-b-0">
              <th scope="row" className="num px-1.5 py-1.5 text-left font-normal sm:px-3">{m.motor}</th>
              <td className={TD}>{fmtNum(m.output_median_pct, 0, "%")}</td>
              <td className={TD}>{fmtNum(m.output_peak_pct, 0, "%")}</td>
              <td className={cn(TD, "font-semibold")}>{fmtNum(m.headroom_pct, 0, "%")}</td>
              <td className={cn(TD, m.at_limit_s > 0 && "font-semibold text-caution")}>{fmtNum(m.at_limit_s, 1, "s")}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
