import type { Passport, TraitKey, TraitValue } from "../../api/types";
import { TRAITS, traitKeys, withStudioFields } from "../../lib/passport";
import { useState } from "react";
import { Pencil } from "lucide-react";

export const PORTRAIT_KIND = { source: "Из исходного описания", hypothesis: "Гипотеза ИИ", editor: "Ручной текст" };
const traitSource = { original_legend: "Из исходного описания", ai_suggestion: "Предложение ИИ", editor: "Ручная правка" };

export function StudioPortrait({ passport, saved, legend, readOnly, onChange }: {
  passport: Passport; saved: Passport; legend?: string; readOnly: boolean; onChange: (passport: Passport) => void;
}) {
  const [editing, setEditing] = useState<boolean | null>(null);
  const [explain, setExplain] = useState(false);
  const text = passport.portrait?.text ?? "";
  const portraitChanged = text !== (saved.portrait?.text ?? "");
  const showEditor = editing ?? portraitChanged;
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
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-xl font-semibold">О человеке</h2>
        {!readOnly && text && <button className="btn-ghost btn-sm" aria-expanded={showEditor}
          onClick={() => setEditing(!showEditor)}><Pencil size={15} />{showEditor ? "К описанию" : "Изменить"}</button>}
      </div>
      {readOnly || (text && !showEditor) ? <p id="studio-portrait" className="max-w-prose whitespace-pre-wrap break-words leading-7 text-fg-soft">
        {text || "Цельное описание пока не заполнено."}
      </p> :
        <textarea aria-label="Текст профиля" id="studio-portrait" className="input min-h-56 resize-y leading-relaxed" maxLength={40000} value={text}
          placeholder="Что важно знать об этой аналитической персоне?"
          onChange={(event) => {
            setEditing(true);
            const next = withStudioFields(passport);
            next.portrait = { text: event.target.value, blocks: event.target.value === saved.portrait?.text ? saved.portrait.blocks : [] };
            onChange(next);
          }} />
      }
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
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-lg font-semibold">Характер</h2>
        <button className="btn-ghost btn-sm" aria-expanded={explain} onClick={() => setExplain(!explain)}>
          {explain ? "Скрыть пояснения" : "Шкалы и основания"}
        </button>
      </div>
      {explain && <p className="text-sm text-muted">От 1 до 5. Чтобы убрать оценку, выберите «Не определено» в списке справа.</p>}
      <div className="grid gap-x-8 gap-y-3 sm:grid-cols-2">
        {traitKeys.map((key) => {
          const field = passport.traits?.[key];
          const value = field?.value ?? null;
          const { label, low, high } = TRAITS[key];
          const changed = field?.value !== saved.traits?.[key]?.value || field?.rationale !== saved.traits?.[key]?.rationale;
          const setValue = (n: number) => updateTrait(key, n === 0 ? null : n as TraitValue, field?.rationale ?? "");
          return <fieldset id={"studio-trait-" + key} key={key} className="min-w-0 space-y-1" disabled={readOnly}>
            <legend className="sr-only">{label}</legend>
            <div className="flex flex-wrap items-center justify-between gap-1">
              <label className="text-sm font-semibold" htmlFor={"range-" + key}>{label}</label>
              <select aria-label={"Оценка: " + label} className="rounded-ui bg-elevated px-1 py-1 text-sm" style={{ width: value === null ? undefined : "5rem" }}
                value={value ?? 0} onChange={(e) => setValue(Number(e.target.value))}>
                <option value={0}>Не определено</option>
                {[1,2,3,4,5].map(n => <option key={n} value={n}>{n} / 5</option>)}
              </select>
            </div>
            <input id={"range-" + key} type="range" min={0} max={5} step={1} value={value ?? 0}
              title={low + " — " + high} aria-valuetext={value === null ? "Не определено" : value + " из 5"}
              className="block h-6 w-full cursor-pointer accent-accent disabled:cursor-default"
              onChange={(e) => setValue(e.target.valueAsNumber)} />
            {explain && <>
            <div className="flex justify-between gap-2 text-xs text-muted"><span>1 · {low}</span><span className="text-right">{high} · 5</span></div>
            {(!readOnly || field) && <details>
              <summary className="disclosure text-xs text-muted">Основание</summary>
            {value !== null && <p className="text-xs text-muted">{changed ? "Несохранённое изменение"
              : field?.certainty === "hypothesis" ? "Гипотеза" : field && traitSource[field.source_kind]}</p>}

              {readOnly ? <p className="break-words text-sm">{field?.rationale}</p> : <textarea aria-label={"Основание: " + label}
                className="input min-h-20" maxLength={4000} value={field?.rationale ?? ""} onChange={(event) => updateTrait(key, value, event.target.value)} />}
            </details>}
            </>}
          </fieldset>;
        })}
      </div>
    </section>
  </div>;
}
