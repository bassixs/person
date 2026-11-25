import { Modal } from "./ui";

interface Props {
  open: boolean;
  description: string;
  onStay: () => void;
  onDiscard: () => void;
  onSave?: () => void;
  saving?: boolean;
  error?: string;
}

export function UnsavedChangesDialog({ open, description, onStay, onDiscard, onSave, saving, error }: Props) {
  return (
    <Modal
      open={open}
      onOpenChange={(next) => { if (!next && !saving) onStay(); }}
      title="Несохранённые правки"
      description={description}
    >
      {error && <p className="text-sm text-danger" role="alert">{error}</p>}
      <div className="mt-5 flex flex-wrap justify-end gap-2">
        <button className="btn-ghost" onClick={onDiscard} disabled={saving}>
          Уйти без сохранения
        </button>
        <button className={onSave ? "btn-secondary" : "btn-primary"} onClick={onStay} disabled={saving} autoFocus>
          Остаться
        </button>
        {onSave && (
          <button className="btn-primary" onClick={onSave} disabled={saving}>
            {saving ? "Сохранение…" : "Сохранить и продолжить"}
          </button>
        )}
      </div>
    </Modal>
  );
}
