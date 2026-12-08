import type { Passport, PassportPortrait, PassportSchema, PassportTrait, TraitKey } from "../api/types";

export interface SectionStat {
  filled: number;
  total: number;
  hypotheses: number;
  hasNarrative: boolean;
}

/** Заполненность разделов: «неизвестно» — не ошибка, а незаполненное состояние. */
export function sectionStats(passport: Passport, schema: PassportSchema): Record<string, SectionStat> {
  const out: Record<string, SectionStat> = {};
  for (const s of schema.sections) {
    const sec = passport.sections[s.key];
    const fields = s.fields.map((f) => sec?.fields[f.key]);
    out[s.key] = {
      total: s.fields.length,
      filled: fields.filter((f) => f && f.certainty !== "unknown").length,
      hypotheses: fields.filter((f) => f?.certainty === "hypothesis").length,
      hasNarrative: !!sec?.narrative.trim(),
    };
  }
  return out;
}

export const TRAITS: Record<TraitKey, { label: string; low: string; high: string }> = {
  directness: { label: "Прямолинейность", low: "Выражается косвенно", high: "Говорит прямо" },
  emotionality: { label: "Эмоциональность", low: "Сдержан в выражении чувств", high: "Открыто выражает эмоции" },
  accommodation: { label: "Уступчивость", low: "Редко уступает", high: "Легко идёт на компромисс" },
  sociability: { label: "Общительность", low: "Предпочитает ограниченное общение", high: "Активно ищет общения" },
  humor: { label: "Юмор", low: "Редко использует юмор", high: "Часто использует юмор" },
  impulsivity: { label: "Импульсивность", low: "Обдумывает перед действием", high: "Склонен действовать сразу" },
  empathy: { label: "Эмпатия", low: "Редко учитывает переживания других", high: "Внимательно учитывает их" },
  openness: { label: "Открытость новому", low: "Предпочитает знакомое", high: "Охотно пробует новое" },
};
export const traitKeys = Object.keys(TRAITS) as TraitKey[];

export function withStudioFields(passport: Passport): Passport & { portrait: PassportPortrait; traits: Record<TraitKey, PassportTrait> } {
  const traits = {} as Record<TraitKey, PassportTrait>;
  for (const key of traitKeys) {
    traits[key] = passport.traits?.[key] ?? {
      value: null, rationale: "", certainty: "unknown", source_kind: "editor", editor_approved: false, dependencies: [],
    };
  }
  return { ...passport, schema_version: 2, portrait: passport.portrait ?? { text: "", blocks: [] }, traits };
}

export function studioPathLabel(schema: PassportSchema, path: string) {
  if (path === "portrait") return "Цельное описание";
  const [section, field] = path.split(".");
  if (section === "traits") return TRAITS[field as TraitKey]?.label ?? "Характеристика";
  const meta = schema.sections.find((item) => item.key === section);
  if (!meta) return path;
  return meta.title + " · " + (meta.fields.find((item) => item.key === field)?.label ?? "Описание");
}
