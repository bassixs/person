import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, api, get, pendingOperationIntent, postOperationIntent } from "../../api/client";
import type { Passport, PassportField, PassportSchema, Proposal } from "../../api/types";
import { FieldEditor } from "./FieldEditor";
import { FieldSuggestions } from "./FieldSuggestions";

vi.mock("../../api/client", async (original) => ({
  ...await original<typeof import("../../api/client")>(), postOperationIntent: vi.fn(), pendingOperationIntent: vi.fn(), api: vi.fn(), get: vi.fn(),
}));
vi.mock("../../lib/auth", () => ({ useAuth: () => ({ me: { id: "editor" } }) }));
const schema: PassportSchema = {
  schema_version: 1, source_kinds: { original_legend: "Легенда", editor: "Редактор", ai_suggestion: "ИИ" },
  certainties: { defined: "Определено", hypothesis: "Гипотеза", unknown: "Неизвестно" },
  sections: [{ key: "legend", title: "Легенда", description: "", fields: [
    { key: "occupation", label: "Род занятий", type: "text", hint: "" },
  ] }],
};
const empty: PassportField = { value: null, certainty: "unknown", source_kind: "editor", editor_approved: false, dependencies: [] };
const passport: Passport = { schema_version: 1, sections: { legend: { narrative: "Увлекается книгами", fields: { occupation: empty } } } };
const proposal = { id: "proposal-1", proposed_value: "Работа с книгами", rationale: "Опирается на заполненный раздел",
  proposed_certainty: "hypothesis", generator: { basis: [{ path: "original_legend", quote: "любовь к книгам" }] } } as Proposal;
const result = { proposals: [proposal], message: "", context_hash: "hash" };
const clients: QueryClient[] = [];

function setup({ field = empty, readOnly = false, dirty = false } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  const onApply = vi.fn().mockResolvedValue(undefined);
  render(<QueryClientProvider client={client}><FieldEditor sectionKey="legend" field={field}
    schema={schema} meta={schema.sections[0].fields[0]} onChange={vi.fn()} readOnly={readOnly}
    assistance={{ personaId: "persona-1", versionId: "version-1", revision: 3, passport, dirty,
      configured: true, busy: false, onApply }} /></QueryClientProvider>);
  return { input: screen.getByLabelText("Род занятий"), onApply };
}
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(postOperationIntent).mockResolvedValue(result);
  vi.mocked(api).mockResolvedValue(result);
  vi.mocked(get).mockResolvedValue({ paths: {
    "/api/v1/personas/{persona_id}/field-suggestions": { post: { parameters: [
      { name: "generate", in: "query", schema: { default: false } },
    ] } },
  } });
});
afterEach(() => { cleanup(); clients.splice(0).forEach((client) => client.clear()); });

describe("Подсказки пустого поля", () => {
  it("по фокусу показывает варианты с опорой и ничего не принимает автоматически", async () => {
    const { input, onApply } = setup();
    expect(postOperationIntent).not.toHaveBeenCalled();
    fireEvent.focus(input);
    expect(postOperationIntent).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Предложить варианты" }));
    expect(await screen.findByText("Работа с книгами")).toBeInTheDocument();
    expect(screen.getByText(/Исходная легенда: «любовь к книгам»/)).toBeInTheDocument();
    expect(input).toHaveValue("");
    expect(onApply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Выбрать вариант" }));
    expect(onApply).toHaveBeenCalledWith("proposal-1");
  });

  it("передаёт текущий паспорт и объясняет сохранение несохранённых правок", async () => {
    const { input } = setup({ dirty: true });
    fireEvent.focus(input);
    fireEvent.click(screen.getByRole("button", { name: "Предложить варианты" }));
    expect(await screen.findByRole("button", { name: "Сохранить черновик и выбрать" })).toBeInTheDocument();
    expect(postOperationIntent).toHaveBeenCalledWith("editor", "/personas/persona-1/field-suggestions", expect.objectContaining({ body: expect.objectContaining({ passport, field_path: "legend.occupation", expected_revision: 3 }), query: { generate: true } }));
  });

  it("повторный фокус показывает локально сохранённые варианты без нового вызова модели", async () => {
    const { input } = setup();
    fireEvent.focus(input);
    fireEvent.click(screen.getByRole("button", { name: "Предложить варианты" }));
    await screen.findByText("Работа с книгами");
    fireEvent.blur(input, { relatedTarget: document.body });
    fireEvent.focus(input);
    await screen.findByText("Работа с книгами");
    expect(postOperationIntent).toHaveBeenCalledTimes(1);
  });

  it("скрывает результат при изменении ревизии без повторного запуска", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    clients.push(client);
    const assistance = { personaId: "persona-1", versionId: "version-1", revision: 3, passport, dirty: false, configured: true, busy: false, onApply: vi.fn() };
    const view = (revision: number) => <QueryClientProvider client={client}><FieldSuggestions assistance={{ ...assistance, revision }} path="legend.occupation" label="Род занятий" schemaLabels={{}} /></QueryClientProvider>;
    const { rerender } = render(view(3));
    fireEvent.click(screen.getByRole("button", { name: "Предложить варианты" }));
    await screen.findByText("Работа с книгами");
    rerender(view(4));
    expect(screen.queryByText("Работа с книгами")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Предложить варианты" })).toBeInTheDocument();
    expect(postOperationIntent).toHaveBeenCalledTimes(1);
  });

  it("не вызывает ИИ для заполненного поля или режима просмотра", () => {
    const { input } = setup({ field: { ...empty, value: "Библиотекарь", certainty: "defined" } });
    fireEvent.focus(input);
    expect(postOperationIntent).not.toHaveBeenCalled();
    cleanup();
    const view = setup({ readOnly: true });
    fireEvent.focus(view.input);
    expect(postOperationIntent).not.toHaveBeenCalled();
  });

  it("по явному действию читает готовые подсказки без генерации", async () => {
    fireEvent.focus(setup().input);
    expect(api).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Показать готовые" }));
    expect(await screen.findByText("Работа с книгами")).toBeInTheDocument();
    expect(api).toHaveBeenCalledWith("POST", "/personas/persona-1/field-suggestions", {
      query: { generate: false }, body: expect.objectContaining({ expected_revision: 3, passport }),
    });
    expect(postOperationIntent).not.toHaveBeenCalled();
  });

  it("не отправляет чтение старому серверу, который может вызвать модель", async () => {
    vi.mocked(get).mockResolvedValue({});
    fireEvent.focus(setup().input);
    fireEvent.click(screen.getByRole("button", { name: "Показать готовые" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Чтение готовых подсказок недоступно");
    expect(api).not.toHaveBeenCalled();
    expect(postOperationIntent).not.toHaveBeenCalled();
  });

  it("при неизвестной оплате оставляет чтение и скрывает новый запуск", async () => {
    vi.mocked(postOperationIntent).mockRejectedValueOnce(new ApiError(409, "payment_outcome_unknown", "Удержано"));
    fireEvent.focus(setup().input);
    fireEvent.click(screen.getByRole("button", { name: "Предложить варианты" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Исход оплаты неизвестен");
    expect(screen.queryByRole("button", { name: "Предложить варианты" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Показать готовые" }));
    expect(await screen.findByText("Работа с книгами")).toBeInTheDocument();
    expect(postOperationIntent).toHaveBeenCalledTimes(1);
  });

  it("показывает честное отсутствие данных", async () => {
    vi.mocked(postOperationIntent).mockResolvedValue({ proposals: [], message: "Профессия из легенды неизвестна", context_hash: "hash" });
    fireEvent.focus(setup().input);
    fireEvent.click(screen.getByRole("button", { name: "Предложить варианты" }));
    expect(await screen.findByText("Профессия из легенды неизвестна")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Выбрать вариант" })).not.toBeInTheDocument();
  });

  it("показывает ошибку и повторяет запрос по кнопке", async () => {
    vi.mocked(postOperationIntent).mockImplementationOnce(async (_actor, _path, opts) => {
      vi.mocked(pendingOperationIntent).mockReturnValue({ key: "original-key", body: opts?.body });
      throw new ApiError(503, "llm_not_configured", "ИИ недоступен");
    });
    fireEvent.focus(setup().input);
    fireEvent.click(screen.getByRole("button", { name: "Предложить варианты" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Повторная отправка использует тот же ключ запроса");
    fireEvent.click(screen.getByRole("button", { name: "Повторить отправку" }));
    await waitFor(() => expect(screen.getByText("Работа с книгами")).toBeInTheDocument());
  });
});
