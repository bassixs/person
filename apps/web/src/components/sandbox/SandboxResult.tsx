import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import type { Claim, SandboxTask } from "../../api/taskSandbox";
import { operationBusy } from "../OperationStatus";

type Topic = NonNullable<SandboxTask["context"]>["candidates"][number];

const statusText: Record<string, string> = {
  no_topic: "Подходящая утверждённая тема не найдена.",
  topic_selection_required: "Найдено несколько подходящих тем. Выберите тему для нового испытания.",
  insufficient_evidence: "Подтверждённых сведений недостаточно для уверенного вывода.",
  no_readable_material: "Не найден текст, который можно прочитать. Проверьте вложения или добавьте текст.",
  model_unavailable: "Необходимая модель сейчас недоступна.",
  context_no_longer_current: "Результат скрыт, потому что контекст утратил актуальность.",
  context_no_longer_visible: "Использованный контекст больше недоступен.",
  passports_no_longer_current: "Результат скрыт после изменения утверждённых паспортов или прав доступа к ним.",
  not_requested: "Персоны не были выбраны.",
};

const focusLabels: Record<string, string> = {
  meaning: "Суть сообщения", timing: "Сроки", scope: "Границы применимости", access: "Доступность",
  impact: "Последствия", procedure: "Порядок действий", responsibility: "Ответственные", evidence: "Подтверждения", ambiguity: "Неоднозначность",
};
const basisLabels: Record<string, string> = {
  "legend.occupation": "Профессия", legend: "Биография", family: "Семья и окружение",
  portrait: "Портрет", speech: "Речь", experience: "Опыт и интересы", character: "Характер", worldview: "Ценности и приоритеты",
  competence: "Знания и их границы", behavior: "Поведение", traits: "Черты характера", limits: "Ограничения",
};
const evidenceLabels: Record<string, string> = {
  material: "Исходный материал", confirmed: "Подтверждённое сведение", hypothesis: "Гипотеза",
  contradiction: "Противоречие", knowledge: "Фрагмент базы знаний", unknown: "Пробел",
};
const warningLabels: Record<string, string> = {
  ambiguous_topic: "Тема неоднозначна", insufficient_evidence: "Не хватает подтверждений", source_conflict: "Источники расходятся",
  unverified_information: "В материалах есть непроверенные сведения", checker_rejected_record: "Часть сведений не прошла проверку",
  unreadable_material: "Не удалось прочитать часть материала", partial_material: "Материал обработан частично", model_unavailable: "Модель недоступна",
};
const verdictLabels = { supported: "Согласуется с контекстом", conflict: "Противоречит контексту", uncertain: "Недостаточно оснований" };
const skillLabels: Record<string, string> = {
  "topic-researcher": "Понимание материала", "persona-analyst": "Аналитические перспективы",
  "plain-language-editor": "Подготовка черновиков", "quality-controller": "Проверка черновиков",
};

function Stage({ status, empty }: { status?: string | null; empty: string }) {
  return <p className="text-sm text-muted">{status ? statusText[status] ?? empty : empty}</p>;
}

function ResultPanel({ title, children }: { title: string; children: ReactNode }) {
  return <section className="panel min-w-0 space-y-3 p-4 [overflow-wrap:anywhere] sm:p-6">
    <h3 className="text-base font-semibold">{title}</h3>
    {children}
  </section>;
}

function Disclosure({ title, children, expanded }: { title: string; children: ReactNode; expanded?: boolean }) {
  return <details open={expanded} className="rounded-ui border border-line px-3">
    <summary className="disclosure text-sm font-semibold">{title}</summary>
    <div className="space-y-3 border-t border-line py-3">{children}</div>
  </details>;
}

function TextList({ title, items }: { title: string; items: string[] }) {
  if (!items.length) return null;
  return <div className="space-y-1">
    <h4 className="text-sm font-semibold">{title}</h4>
    <ul className="list-disc space-y-1 pl-5 text-sm text-fg-soft">{items.map((item, index) => <li key={index}>{item}</li>)}</ul>
  </div>;
}

function SafeLink({ url, children }: { url?: string | null; children: ReactNode }) {
  if (!url || !/^https?:\/\//i.test(url)) return <>{children}</>;
  return <a className="underline underline-offset-2" href={url} target="_blank" rel="noreferrer noopener">{children}</a>;
}

function ClaimItem({ claim, label }: { claim: Claim; label?: string }) {
  return <li className="space-y-1 text-sm">
    <p>{label && <strong>{label} </strong>}{claim.text}</p>
    {!!claim.sources.length && <ul className="space-y-2 border-l border-line-strong pl-3 text-muted">
      {claim.sources.map((source, i) => <li key={i}>
        {source.knowledge_item_id
          ? <Link className="underline" to={"/context/knowledge?material=" + encodeURIComponent(source.knowledge_item_id)}>{source.title || "Материал базы знаний"}</Link>
          : <SafeLink url={source.url}>{source.title || source.url || "Источник досье"}</SafeLink>}
        {source.location && <span> · {source.location}</span>}
        {source.quote && <blockquote className="mt-1 whitespace-pre-wrap">«{source.quote}»</blockquote>}
      </li>)}
    </ul>}
  </li>;
}

function Claims({ items }: { items: Claim[] }) {
  return <ul className="space-y-3">{items.map((claim) => <ClaimItem key={claim.claim_id} claim={claim} />)}</ul>;
}

export function SandboxResult({ task, onTopic }: { task: SandboxTask; onTopic?: (topic: Topic) => void }) {
  const { analysis, context, passports } = task;
  const stale = task.context_freshness === "stale";
  const perspectives = stale ? null : task.perspectives;
  const output = stale ? null : task.output;
  const editorQuestions = output && <>
    <TextList title="Что уточнить" items={output.questions} />
    <TextList title="Чего не хватает" items={output.gaps} />
  </>;
  const busy = operationBusy(task);
  const pendingText = busy ? "Результат появится после обработки." : "Результат не получен.";
  const hasData = !!(analysis || context || perspectives || output || task.analysis_status || task.perspective_status || task.output_status);

  return <>
    {stale && <p className="rounded-ui border border-warning/40 bg-warning/10 p-4 text-sm text-warning" role="status">
      Контекст изменился. Подтверждённые сведения, зависимые перспективы и черновики устарели. Для текущих данных подготовьте новое испытание.
    </p>}
    {hasData && <div className="grid items-start gap-4 lg:grid-cols-2">
      <ResultPanel title="Понимание материала">
        {analysis ? <>
          <p className="whitespace-pre-wrap text-sm">{analysis.card.summary || "Краткое описание отсутствует."}</p>
          <p className="text-sm text-muted">{analysis.card.understood_reason || (analysis.card.understood ? "Суть материала понятна." : "Суть материала остаётся неясной.")} Цитаты передают содержание материала.</p>
          {([
            ["Сведения из материалов", analysis.card.known_facts],
            ["Неподтверждённое в материалах", analysis.card.unverified_claims],
            ["Расхождения в материалах", analysis.card.conflicts],
          ] as const).map(([label, items]) => items.length > 0 && <Disclosure key={label} title={label}>
            <ul className="space-y-3">{items.map((item, index) => <li className="text-sm" key={index}>
              <p>{item.text}</p>
              {item.reason && <p className="text-muted">{item.reason}</p>}
              {item.refs?.map((ref, i) => <blockquote className="mt-1 border-l border-line-strong pl-3 text-muted" key={i}>
                {analysis.sources.find((source) => source.ref === ref.material)?.title ?? "Входной материал"}{ref.quote && " · «" + ref.quote + "»"}
              </blockquote>)}
            </li>)}</ul>
          </Disclosure>)}
          <TextList title="Открытые вопросы" items={analysis.card.open_questions} />
          <TextList title="Информационные пробелы" items={analysis.card.gaps} />
        </> : <Stage status={task.analysis_status} empty={pendingText} />}
      </ResultPanel>

      <ResultPanel title="Тема и контекст">
        {context ? <>
          {context.topic && <p className="text-sm"><strong>{context.topic.title}</strong> · снимок от {new Date(context.as_of + "T00:00:00Z").toLocaleDateString("ru-RU", { timeZone: "UTC" })}</p>}
          {context.status !== "ready" && <Stage status={context.status} empty={pendingText} />}
          {context.status === "topic_selection_required" && !!context.candidates.length && <div className="space-y-2">
            <ul className="space-y-2">{context.candidates.map((topic) => <li key={topic.topic_id} className="flex flex-wrap items-center justify-between gap-2 rounded-ui bg-canvas p-2 text-sm">
              <span>{topic.title}</span>
              {onTopic && <button className="btn-secondary btn-sm" type="button" onClick={() => onTopic(topic)}>Выбрать тему<span className="sr-only"> {topic.title}</span></button>}
            </li>)}</ul>
            {onTopic && <p className="text-xs text-muted">Выбор подставит тему в форму. Для повторного испытания проверьте материалы и отдельно нажмите «Запустить испытание».</p>}
          </div>}
          {!stale && <div className="space-y-2">
            <h4 className="text-sm font-semibold">Подтверждённые сведения</h4>
            {context.confirmed.length ? <Claims items={context.confirmed} /> : <p className="text-sm text-muted">Подтверждённых сведений нет.</p>}
          </div>}
          {!!context.hypotheses.length && <Disclosure title="Гипотезы"><Claims items={context.hypotheses} /></Disclosure>}
          {!!(context.contradictions.length || context.dossier_conflicts.length) && <Disclosure title="Противоречия">
            <Claims items={context.contradictions} /><TextList title="Расхождения в досье" items={context.dossier_conflicts} />
          </Disclosure>}
          <TextList title="Пробелы в контексте" items={context.unknown} />
          {!!context.unavailable_claims.length && <Disclosure title="Сведения без действующего подтверждения"><Claims items={context.unavailable_claims} /></Disclosure>}
          {!!context.knowledge.length && <Disclosure title="Фрагменты из базы знаний">
            <ul className="space-y-3 text-sm">{context.knowledge.map((item, index) => <li key={index}>
              <Link className="font-semibold underline" to={"/context/knowledge?material=" + encodeURIComponent(item.item_id)}>{item.title}</Link>
              {item.page && <span> · с. {item.page}</span>}
              <blockquote className="mt-1 whitespace-pre-wrap text-muted">{item.excerpt}</blockquote>
            </li>)}</ul>
          </Disclosure>}
        </> : <Stage empty={pendingText} />}
      </ResultPanel>

      <ResultPanel title="Аналитические перспективы">
        {perspectives ? <>
          <p className="text-sm text-muted">Внутренний анализ по утверждённым паспортам. Выводы ИИ не подтверждают факты о событии.</p>
          <TextList title="Общие аспекты" items={perspectives.shared_focuses.map((focus) => focusLabels[focus] ?? focus)} />
          {perspectives.perspectives.map((item, index) => {
            const passport = passports.find((entry) => entry.persona_id === item.persona_id);
            return <Disclosure key={item.persona_id} expanded={perspectives.perspectives.length === 1} title={passport?.name ?? "Перспектива " + (index + 1)}>
              <ul className="space-y-3 text-sm">
                {item.attention.map((point, i) => <li key={i} className="space-y-2 break-words border-b border-line pb-4 last:border-0 last:pb-0">
                  <p className="font-semibold">{focusLabels[point.focus] ?? point.focus}</p>
                  {point.quote && <blockquote className="border-l-2 border-accent pl-3 text-fg-soft">«{point.quote}»</blockquote>}
                  {point.analysis && <p className="leading-relaxed">{point.analysis}</p>}
                  <p className={point.analysis ? "font-medium" : undefined}>{point.question}</p>
                  {point.analysis && <p className="text-xs text-muted">{point.basis?.length
                    ? [...new Set(point.basis.map(path => basisLabels[path] ?? basisLabels[path.split(".")[0]] ?? "Паспорт"))].join(" · ")
                    : "В паспорте нет подходящих оснований для индивидуального вывода"}</p>}
                  {point.information_gap && point.information_gap !== point.question && <p className="text-muted">Пробел: {point.information_gap}</p>}
                  {!!point.evidence.length && <ul className="mt-1 space-y-1 text-xs text-muted">
                    {point.evidence.map((ref) => {
                      const evidence = perspectives.evidence_refs.find((entry) => entry.ref === ref);
                      const material = task.materials.find((entry) => entry.id === evidence?.object_id);
                      const claim = [...(context?.confirmed ?? []), ...(context?.hypotheses ?? []), ...(context?.contradictions ?? [])].find((entry) => entry.claim_id === evidence?.object_id);
                      const knowledge = context?.knowledge.find((entry) => entry.item_id === evidence?.object_id);
                      return <li key={ref}>{evidenceLabels[evidence?.kind ?? ""] ?? "Опора"} · {ref}
                        {(material || claim || knowledge) && <> · {material?.title ?? claim?.text ?? knowledge?.title}</>}
                      </li>;
                    })}
                  </ul>}
                </li>)}
              </ul>
            </Disclosure>;
          })}
        </> : <Stage status={stale ? "context_no_longer_current" : task.perspective_status} empty={pendingText} />}
      </ResultPanel>

      <ResultPanel title="Редакционные черновики">
        {(stale || task.output_status !== "done") && <Stage status={stale ? "context_no_longer_current" : task.output_status} empty={pendingText} />}
        {output && <>
          {!!output.variants.length && <p className="text-sm text-muted">Подготовлено ИИ и проверено по доступным сведениям. Требуется решение редактора и назначение публичного автора.</p>}
          {output.variants.map((variant) => <article key={variant.style} className="space-y-2 rounded-ui border border-line p-3 text-sm">
            <h4 className="font-semibold">{variant.style === "brief" ? "Краткое разъяснение" : "Подробное разъяснение"}</h4>
            <p className="whitespace-pre-wrap">{variant.text}</p>
            <p className="text-xs text-muted">Создано ИИ · Публичный автор: {variant.public_author || "не назначен"}</p>
            {!!variant.confirmed_refs.length && <Disclosure title="Подтверждения к черновику">
              <ul className="space-y-3">{output.confirmed.filter((record) => variant.confirmed_refs.includes(record.ref))
                .map((record) => <ClaimItem key={record.ref} claim={record.evidence} label={record.ref} />)}</ul>
            </Disclosure>}
          </article>)}
          {!!output.warnings.length && <TextList title="Оговорки" items={output.warnings.map((warning) => warningLabels[warning.code] ?? "Требуется уточнение")} />}
          {perspectives && perspectives.rules_version !== "1"
            ? <Disclosure title="Общие вопросы для редактора">{editorQuestions}</Disclosure>
            : editorQuestions}
          {!!output.short_understanding.length && <Disclosure title="Использованные отрывки">
            {output.short_understanding.map((excerpt) => <blockquote className="whitespace-pre-wrap border-l border-line-strong pl-3 text-sm" key={excerpt.ref}>
              <span className="block font-semibold">{task.materials.find((material) => material.id === excerpt.material_id)?.title ?? excerpt.ref}{excerpt.truncated && " · отрывок сокращён"}</span>
              {excerpt.text}
            </blockquote>)}
          </Disclosure>}
          {!!output.review.length && <Disclosure title="Результаты проверки">
            <TextList title="Сверка с контекстом" items={output.review.map((item) => item.ref + " · " + verdictLabels[item.verdict])} />
          </Disclosure>}
        </>}
      </ResultPanel>
    </div>}
    {(!!task.materials.length || analysis || context || !!passports.length || perspectives || output) && <Disclosure title="Материалы и версии">
      <TextList title="Переданные материалы" items={task.materials.map((item) => item.title + (item.extraction_status !== "ok"
        ? " · " + (item.extraction_note || "Текст извлечён не полностью") : ""))} />
      {context?.topic && <p className="text-sm">Зафиксированная версия темы · <span className="font-mono">{context.topic.version_id}</span></p>}
      <TextList title="Утверждённые паспорта" items={passports.map((passport) => passport.name + " · v" + passport.label)} />
      {(perspectives || output) && <p className="text-sm text-muted">{[perspectives && "Правила сравнения · v" + perspectives.rules_version, output && "Правила подготовки · v" + output.rules_version].filter(Boolean).join(" · ")}</p>}
      <TextList title="Навыки и модели" items={[
        ...(analysis ? ["Понимание материала · v" + analysis.version + " · " + analysis.model] : []),
        ...(perspectives ? ["Аналитические перспективы · v" + perspectives.version + " · " + perspectives.model] : []),
        ...(output?.skills.map((skill) => (skillLabels[skill.skill] ?? skill.skill) + " · v" + skill.version + " · " + skill.model) ?? []),
      ]} />
    </Disclosure>}
  </>;
}
