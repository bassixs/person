import { EmptyState } from "./ui";

export function AccessDenied() {
  return <EmptyState title="Нет доступа">У вас нет разрешения на просмотр этого раздела.</EmptyState>;
}
