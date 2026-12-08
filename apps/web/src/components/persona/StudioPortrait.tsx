import type { Passport, TraitKey, TraitValue } from "../../api/types";
import { TRAITS, traitKeys, withStudioFields } from "../../lib/passport";
import { Field } from "../ui";

export const PORTRAIT_KIND = { source: "Из исходного описания", hypothesis: "Гипотеза ИИ", editor: "Ручной текст" };
const traitSource = { original_legend: "Из исходного описания", ai_suggestion: "Предложение ИИ", editor: "Ручная правка" };

export function StudioPortrait({ passport, saved, legend, readOnly, onChange }: {
  passport: Passport; saved: Passport; legend?: string; readOnly: boolean; onChange: (passport: Passport) => void;
}) {
  const text = passport.portrait?.text ?? "";
  const portraitChanged = text !== (saved.portrait?.text ?? "");
  const blocks = saved.portrait?.blocks ?? [];
  function updateTrait(key: TraitKey, value: TraitValue | null, rationale: string) {
    const next = withStudioFields(passport);
    const previous = next.traits[key];
    next.traits[key] = {
      ...previous, value, rationale,
      certainty: value === null ? "unknown" : previous.certainty === "unknown" ? "defined" : previous.certainty,
      editor_approved: value !== null && value === previous.value && previous.editor_approved,
    };
    onChange(next);
  }

  return <div className="space-y-5">
    <section className="panel space-y-4 p-4 sm:p-6">
      <h2 className="text-lg font-semibold">Цельное описание</h2>
      <p className="max-w-3xl text-sm text-muted">Опишите личность связным текстом. Характеристики и поля расширенного паспорта редактируются отдельно.</p>
      {readOnly ? <p className="whitespace-pre-wrap break-words text-sm leading-relaxed">{text || "Цельное описание пока не заполнено."}</p> : <Field label="Текст профиля" htmlFor="studio-portrait">
        <textarea id="studio-portrait" className="input min-h-56 resize-y leading-relaxed" maxLength={40000} value={text}
          placeholder="Что важно знать об этой аналитической персоне?"
          onChange={(event) => {
            const next = withStudioFields(passport);
            next.portrait = { text: event.target.value, blocks: event.target.value === saved.portrait?.text ? saved.portrait.blocks : [] };
            onChange(next);
          }} />
      </Field>}
      {portraitChanged && <p className="text-sm text-muted">После сохранения сервер уточнит происхождение изменённых фрагментов.</p>}
      {!portraitChanged && !!blocks.length && <details className="rounded-ui border border-line px-3">
        <summary className="disclosure text-sm font-semibold">Происхождение фрагментов</summary>
        <ol className="space-y-3 pb-3">{blocks.map((block, index) => <li key={index} className="border-l-2 border-line-strong pl-3 text-sm">
          <span className="font-semibold">{PORTRAIT_KIND[block.kind]}</span>
          <p className="whitespace-pre-wrap break-words">{text.slice(block.start, block.end)}</p>
          {!!block.paths.length && <p className="mt-1 text-xs text-muted">Основания находятся в полях паспорта.</p>}
        </li>)}</ol>
      </details>}
      {legend && <details className="rounded-ui border border-line px-3">
        <summary className="disclosure text-sm font-semibold">Исходное описание</summary>
        <p className="whitespace-pre-wrap break-words pb-3 text-sm leading-relaxed text-fg-soft">{legend}</p>
      </details>}
    </section>
    <section className="panel space-y-4 p-4 sm:p-6">
      <h2 className="text-lg font-semibold">Характеристики</h2>
      <p className="text-sm text-muted">Шкала от 1 до 5 описывает выраженность поведения. Если сведений недостаточно, оставьте «Не определено».</p>
      <div className="grid gap-3 md:grid-cols-2">
        {traitKeys.map((key) => {
          const field = passport.traits?.[key];
          const value = field?.value ?? null;
          const { label, low, high } = TRAITS[key];
          const changed = field?.value !== saved.traits?.[key]?.value || field?.rationale !== saved.traits?.[key]?.rationale;
          return <fieldset id={"studio-trait-" + key} key={key} className="min-w-0 space-y-2 rounded-ui border border-line bg-canvas/40 p-3" disabled={readOnly}>
            <legend className="px-1 text-sm font-semibold">{label}</legend>
            <div className="grid grid-cols-5 gap-1">
              {([1, 2, 3, 4, 5] as const).map((mark) => <label key={mark} className="cursor-pointer">
                <input type="radio" name={"studio-trait-" + key} value={mark} checked={value === mark}
                  className="peer sr-only" onChange={() => updateTrait(key, mark, field?.rationale ?? "")} />
                <span className="flex min-h-10 items-center justify-center rounded-ui border border-line-strong bg-surface text-sm font-semibold peer-checked:border-accent peer-checked:bg-accent/15 peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-accent">{mark}</span>
              </label>)}
            </div>
            <div className="grid grid-cols-2 gap-3 text-xs text-muted"><span>{low}</span><span className="text-right">{high}</span></div>
            <label className="inline-flex min-h-9 items-center gap-2 text-sm">
              <input type="radio" name={"studio-trait-" + key} checked={value === null} onChange={() => updateTrait(key, null, field?.rationale ?? "")} /> Не определено
            </label>
            {value !== null && <p className="text-xs text-muted">{changed ? "Несохранённое изменение"
              : field?.certainty === "hypothesis" ? "Гипотеза" : field && traitSource[field.source_kind]}</p>}
            {(!readOnly || field?.rationale) && <details>
              <summary className="disclosure text-sm font-medium">Основание</summary>
              {readOnly ? <p className="break-words text-sm">{field?.rationale}</p> : <textarea aria-label={"Основание: " + label}
                className="input min-h-20" maxLength={4000} value={field?.rationale ?? ""} onChange={(event) => updateTrait(key, value, event.target.value)} />}
            </details>}
          </fieldset>;
        })}
      </div>
    </section>
  </div>;
}
