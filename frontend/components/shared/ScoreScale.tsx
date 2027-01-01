import { useTranslations } from "next-intl";
import { TONE_CLASSES, type Tone } from "@/lib/utils";
import { TONE_ICON } from "./SeverityBadge";

const SCORE_BANDS: { range: string; label: string; tone: Tone }[] = [
  { range: "90–100", label: "excellent", tone: "ok" },
  { range: "80–89",  label: "good",      tone: "ok" },
  { range: "60–79",  label: "caution",   tone: "caution" },
  { range: "50–59",  label: "warning",   tone: "caution" },
  { range: "0–49",   label: "critical",  tone: "critical" },
];

const GRADES = [
  { range: "90–100", grade: "A" },
  { range: "80–89",  grade: "B" },
  { range: "70–79",  grade: "C" },
  { range: "60–69",  grade: "D" },
  { range: "50–59",  grade: "E" },
  { range: "0–49",   grade: "F" },
];

export function ScoreScale() {
  const t = useTranslations("scoreScale");
  return (
    <div className="panel space-y-4 p-4">
      <div>
        <h3 className="mb-2 text-sm font-semibold">{t("overall")}</h3>
        <ul className="grid grid-cols-2 gap-2 sm:grid-cols-5">
          {SCORE_BANDS.map((b) => {
            const Icon = TONE_ICON[b.tone];
            return (
              <li key={b.label} className={`rounded border px-2 py-1.5 ${TONE_CLASSES[b.tone]}`}>
                <div className="flex items-center gap-1 text-xs font-semibold">
                  <Icon aria-hidden className="h-3.5 w-3.5" />
                  {t(`bands.${b.label}`)}
                </div>
                <div className="num text-2xs text-fg-muted">{b.range}</div>
              </li>
            );
          })}
        </ul>
      </div>

      <div>
        <h3 className="mb-2 text-sm font-semibold">{t("grades")}</h3>
        <ul className="grid grid-cols-3 gap-2 sm:grid-cols-6">
          {GRADES.map((g) => (
            <li key={g.grade} className="rounded border bg-elevated px-2 py-1.5 text-center">
              <div className="text-sm font-semibold">{g.grade}</div>
              <div className="num text-2xs text-fg-muted">{g.range}</div>
            </li>
          ))}
        </ul>
      </div>

      <p className="text-xs text-fg-muted">{t("held")}</p>
      <p className="text-xs text-fg-muted">{t("weights")}</p>
    </div>
  );
}
