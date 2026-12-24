import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { WandSparkles } from "lucide-react";
import { ApiError, post } from "../../api/client";
import type { PassportSchema, ValidationRun, VersionDetail } from "../../api/types";
import { studioPathLabel } from "../../lib/passport";
import { Modal } from "../ui";

function display(value: string | string[] | null) {
  return Array.isArray(value) ? value.join(", ") : value || "Не указано";
}

export function ReportFixes({ run, version, schema, personaId }: {
  run: ValidationRun; version: VersionDetail; schema: PassportSchema; personaId: string;
}) {
  const qc = useQueryClient();
  const [selected, setSelected] = useState<string[] | null>(null);
  const items = run.issues.flatMap(issue => {
    const path = issue.fix_field_path;
    if (!path || issue.fix_value == null || issue.kind !== "contradiction" || issue.severity === "info" || issue.proposal_id) return [];
    const [section, key] = path.split(".");
    const field = version.passport.sections[section]?.fields[key];
    if (field?.source_kind !== "ai_suggestion" || JSON.stringify(field.value) === JSON.stringify(issue.fix_value)) return [];
    if (run.issues.some(other => other.id !== issue.id && other.fix_field_path === path)) return [];
    return [{ id: issue.id, path, before: field.value, after: issue.fix_value }];
  });
  const apply = useMutation({
    mutationFn: (ids: string[]) => post<{applied:number}>(`/personas/${personaId}/validations/${run.id}/apply-fixes`,
      { expected_revision: version.revision, issue_ids: ids }),
    retry: false,
    onSuccess: () => setSelected(null),
    onSettled: async () => {
      await Promise.all([["persona-version", version.id], ["persona", personaId], ["validations", personaId],
        ["proposals", personaId], ["persona-history", personaId], ["personas"]]
        .map(queryKey => qc.invalidateQueries({queryKey})));
    },
  });
  if (!items.length || version.state !== "draft" || !run.is_current || run.content_hash !== version.content_hash) return null;
  return <>
    <button className="btn-primary" onClick={() => { apply.reset(); setSelected(items.map(i => i.id)); }}>
      <WandSparkles size={16}/> Исправить · {items.length}
    </button>
    <Modal open={selected !== null} onOpenChange={open => { if (!open && !apply.isPending) setSelected(null); }}
      title="Исправить черновик" description="Только поля, заполненные ИИ. Выбранные значения станут частью биографии. Без оплаты.">
      {items.map(item => <label key={item.id} className="flex items-start gap-3 border-b border-line py-3">
        <input type="checkbox" className="mt-1 accent-accent" disabled={apply.isPending} checked={selected?.includes(item.id) ?? false}
          onChange={e => setSelected(e.target.checked ? [...(selected ?? []), item.id] : (selected ?? []).filter(id => id !== item.id))} />
        <span className="min-w-0 break-words text-sm"><b>{studioPathLabel(schema,item.path)}</b>
          <span className="mt-1 block text-muted">Было · {display(item.before)}</span>
          <span className="mt-1 block text-success">Станет · {display(item.after)}</span>
        </span>
      </label>)}
      <p className="my-3 text-xs text-muted">После сохранения отчёт устареет. Повторная проверка запускается отдельно и оплачивается.</p>
      {apply.error && <p role="alert" className="mb-3 text-sm text-danger">{apply.error instanceof ApiError ? apply.error.message : "Обновите карточку и проверьте, сохранились ли изменения."}</p>}
      <button className="btn-primary" disabled={!selected?.length || apply.isPending} onClick={() => selected && apply.mutate(selected)}>
        {apply.isPending ? "Сохраняем…" : "Применить выбранное · " + selected?.length}
      </button>
    </Modal>
  </>;
}
