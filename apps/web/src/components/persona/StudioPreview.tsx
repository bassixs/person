import type { PassportSchema, TraitKey, TraitValue, VersionDetail } from "../../api/types";
import { studioPathLabel, traitKeys } from "../../lib/passport";
import { PORTRAIT_KIND } from "./StudioPortrait";

type Candidate = {
  kind?: "source" | "hypothesis" | "unknown"; value: string | string[] | null; quote?: string | null; paths?: string[];
};
export type ProfileMode = "complete" | "rebuild" | "refine";
export type ProfileReviewResult = {
  revision: number; applied_paths: string[]; skipped_paths: Record<string, string>;
  applied_version_id?: string; applied_revision?: number;
};

export interface StudioResult {
  rules_version?: string;
  sections: Record<string, { fields: Record<string, Candidate>; narrative_hypothesis: string | null }>;
  unknown_paths: string[];
  conflicts: { paths: string[]; text: string }[];
  questions: { paths: string[]; text: string }[];
  portrait_fragments?: { text: string; kind: "source" | "hypothesis"; paths: string[] }[];
  traits?: Partial<Record<TraitKey, {
    value: TraitValue | null; rationale: string; paths: string[]; kind?: "source" | "hypothesis" | "unknown";
  }>>;
}

type Change = { path: string; before: string; after: string; note?: string; grounds?: string[]; quote?: string | null; protected?: boolean; unknown?: boolean };
const valueText = (value: string | number | string[] | null | undefined) => Array.isArray(value) ? value.join(", ") : value == null ? "" : String(value);
const sourceLabel = (kind?: "source" | "hypothesis" | "unknown") => kind ? { source: "Из исходного описания", hypothesis: "Гипотеза ИИ", unknown: "Не определено" }[kind] : undefined;

function getChanges(result: StudioResult, version: VersionDetail | undefined, mode: ProfileMode, protectedPaths: string[], schema: PassportSchema) {
  const passport = version?.passport;
  const authored = result.rules_version === "4";
  const portrait = result.portrait_fragments?.map((fragment) => fragment.text).join("");
  const mark = (path: string) => mode === "complete" && protectedPaths.includes(path);
  const items: Change[] = [];
  if (portrait) items.push({ path: "portrait", before: passport?.portrait?.text ?? "", after: portrait, protected: mark("portrait") });
  for (const key of traitKeys) {
    const trait = result.traits?.[key];
    if (!trait) continue;
    const path = "traits." + key;
    if (mode === "refine" && (trait.value === null || (trait.value === passport?.traits?.[key]?.value &&
      trait.rationale === passport?.traits?.[key]?.rationale))) continue;
    items.push({ path, before: valueText(passport?.traits?.[key]?.value), after: valueText(trait.value), note: [!authored && sourceLabel(trait.kind ?? (trait.value === null ? "unknown" : "hypothesis")), trait.rationale].filter(Boolean).join(" · "), grounds: trait.paths, protected: mark(path), unknown: trait.value === null });
  }
  for (const section of schema.sections) {
    const candidate = result.sections[section.key];
    if (!candidate) continue;
    const previous = passport?.sections[section.key];
    for (const field of section.fields) {
      const proposed = candidate.fields[field.key];
      if (!proposed || proposed.kind === "unknown") continue;
      const path = section.key + "." + field.key;
      const saved = previous?.fields[field.key];
      const certainty = authored || proposed.kind === "source" ? "defined" : "hypothesis";
      if (mode === "refine" && ((saved?.source_kind === "original_legend" && saved.value != null) ||
        (JSON.stringify(saved?.value) === JSON.stringify(proposed.value) && saved?.certainty === certainty))) continue;
      const note = authored ? undefined : mode === "refine" && saved?.value != null
        ? (saved.certainty === "defined" ? "Определено" : "Гипотеза") + " → " + sourceLabel(proposed.kind)
        : sourceLabel(proposed.kind);
      items.push({ path, before: valueText(saved?.value), after: valueText(proposed.value), note, quote: proposed.quote, grounds: proposed.paths, protected: mark(path) });
    }
    if (candidate.narrative_hypothesis) {
      const path = section.key + ".narrative";
      items.push({ path, before: previous?.narrative ?? "", after: !authored && mode === "refine" ? "Гипотеза ИИ: " + candidate.narrative_hypothesis : candidate.narrative_hypothesis, note: authored ? undefined : "Гипотеза ИИ", protected: mark(path) });
    }
  }
  if (mode === "refine") return items.filter(item => item.before !== item.after ||
    (item.path !== "portrait" && !item.path.endsWith(".narrative")));
  return items.filter((item) => mode === "rebuild" || item.protected || item.before !== item.after || item.note);
}

export function StudioPreview({ result, version, mode, protectedPaths, schema, selection, select, editable, onFinding }: {
  result: StudioResult; version?: VersionDetail; mode: ProfileMode; protectedPaths: string[]; schema: PassportSchema;
  selection: string[] | null; select: (paths: string[]) => void; editable: boolean; onFinding?: (path: string) => void;
}) {
  const changes = getChanges(result, version, mode, protectedPaths, schema);
  const applicable = changes.filter((item) => !item.protected && !item.unknown).map((item) => item.path);
  const chosen = selection ?? (mode === "refine" ? [] : applicable);
  const content = changes.filter((item) => item.path === "portrait" || item.path.startsWith("traits."));
  const sections = changes.filter((item) => !content.includes(item));
  const missing = (item: Change, paths: string[] = item.grounds ?? []) =>
    paths.some((path) => applicable.includes(path) && !chosen.includes(path));
  const render = (item: Change) => {
    const label = studioPathLabel(schema, item.path);
    return <article key={item.path} className="space-y-2 rounded-ui border border-line p-3 text-sm [overflow-wrap:anywhere]">
      <label className="flex items-start gap-2 font-semibold">
        {editable && <input type="checkbox" className="mt-1" checked={!item.protected && !item.unknown && chosen.includes(item.path)} disabled={item.protected || item.unknown}
          onChange={(event) => select(event.target.checked ? [...chosen, item.path] : chosen.filter((path) => path !== item.path))} />}
        {label}
      </label>
      {item.protected && <p className="text-warning">Ручная правка защищена.</p>}
      <div className="grid gap-3 md:grid-cols-2">
        <div><p className="text-xs font-semibold text-muted">Текущий паспорт</p><p className="mt-1 whitespace-pre-wrap">{item.before || "Не определено"}</p></div>
        <div><p className="text-xs font-semibold text-muted">Предложение</p>
          {item.path === "portrait" ? <div className="mt-1 space-y-3">
            {result.portrait_fragments?.map((fragment, index) => <div key={index}>
              <p className="whitespace-pre-wrap">{fragment.text}</p>
              <p className="text-xs text-muted">{PORTRAIT_KIND[fragment.kind]}</p>
              {!!fragment.paths.length && <p className="text-xs text-muted">Основания: {fragment.paths.map((path) => studioPathLabel(schema, path)).join(", ")}</p>}
              {missing(item, fragment.paths) && <p className="text-xs text-warning">Часть оснований не выбрана. Сервер уточнит статус при применении.</p>}
            </div>)}
          </div> : <p className="mt-1 whitespace-pre-wrap">{item.after || "Не определено"}</p>}
        </div>
      </div>
      {item.note && <p className="text-xs text-muted">{item.note}</p>}
      {item.quote && <blockquote className="border-l-2 border-line-strong pl-2 text-xs text-muted">«{item.quote}»</blockquote>}
      {!!item.grounds?.length && <p className="text-xs text-muted">Основания: {item.grounds.map((path) => studioPathLabel(schema, path)).join(", ")}</p>}
      {missing(item) && <p className="text-xs text-warning">Часть оснований не выбрана. Сервер уточнит статус при применении.</p>}
    </article>;
  };
  return <div className="space-y-3">
    {result.rules_version === "4" && <p className="text-sm">Принятые детали станут частью биографии персонажа. Исходная легенда сохранится.</p>}
    <p className="text-sm text-muted">{mode === "refine"
      ? "Сравните изменения и отметьте нужные. Выбранные правки могут заменить ручной текст. Остальное сохранится в новом черновике. Прежняя версия останется в истории."
      : mode === "complete"
      ? "Дополнение сохраняет защищённые ручные правки. Применятся только выбранные изменения."
      : "Пересборка создаст черновик из выбранных предложений. Невыбранное останется неопределённым. Предыдущий паспорт будет целиком доступен в истории."}</p>
    {editable && <div className="flex flex-wrap items-center gap-2 text-sm">
      <span>Выбрано {chosen.length} из {applicable.length}</span>
      <button type="button" className="btn-ghost btn-sm" onClick={() => select(applicable)}>Выбрать всё</button>
      <button type="button" className="btn-ghost btn-sm" onClick={() => select([])}>Снять выбор</button>
    </div>}
    {!changes.length && <p className="text-sm text-muted">Применимых предложений нет.</p>}
    {content.map(render)}
    {!!sections.length && <details open={mode === "refine" || undefined} className="rounded-ui border border-line px-3">
      <summary className="disclosure text-sm font-semibold">Поля девяти разделов · {sections.length}</summary>
      <div className="space-y-2 pb-3">{sections.map(render)}</div>
    </details>}
    {([["Противоречия", result.conflicts ?? []], ["Уточняющие вопросы", result.questions ?? []]] as const).map(([title, findings]) => !!findings.length && <section key={title}>
      <h3 className="font-semibold">{title}</h3>
      <ul className="mt-1 space-y-2 text-sm">{findings.map((item, index) => <li key={index}>
        {item.text}
        {item.paths.map((path) => <button key={path} type="button" className="btn-ghost btn-sm" onClick={() => onFinding?.(path)} disabled={!onFinding}>{studioPathLabel(schema, path)}</button>)}
      </li>)}</ul>
    </section>)}
    {!!result.unknown_paths?.length && <details className="rounded-ui border border-line px-3">
      <summary className="disclosure text-sm font-semibold">Пробелы · {result.unknown_paths.length}</summary>
      <ul className="list-disc space-y-1 pb-3 pl-5 text-sm">{result.unknown_paths.map((path) => <li key={path}>{studioPathLabel(schema, path)}</li>)}</ul>
    </details>}
  </div>;
}

export function hasStudioSelection(result: StudioResult, version: VersionDetail, mode: ProfileMode, protectedPaths: string[], schema: PassportSchema) {
  return getChanges(result, version, mode, protectedPaths, schema).some((item) => !item.protected && !item.unknown);
}
