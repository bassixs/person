import { ApiError } from "../api/client";
import { EmptyState, ErrorState, Spinner } from "./ui";

export function editorDataUnavailable(error: unknown) {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

interface Props {
  resource: string;
  query: {
    error: unknown;
    isLoading: boolean;
    isFetching: boolean;
    refetch: () => Promise<unknown>;
  };
  empty?: string;
}

export function EditorLoadState({ resource, query, empty }: Props) {
  const { error, isLoading, isFetching, refetch } = query;
  if (error) {
    const status = error instanceof ApiError ? error.status : undefined;
    const reason = status === 403 ? "У вас нет доступа к этим данным."
      : status === 404 ? "Данные не найдены или больше недоступны."
      : status === 401 ? "Войдите снова, чтобы получить доступ."
      : status === 0 ? "Проверьте подключение к сети и повторите попытку."
      : "Сервис временно недоступен. Повторите попытку.";
    return (
      <ErrorState
        title={'Не удалось загрузить ' + resource}
        error={error}
        message={reason}
        retrying={isFetching}
        onRetry={() => void refetch()}
      />
    );
  }
  if (isLoading) return <Spinner label={'Загружаем ' + resource + '…'} />;
  return empty ? <EmptyState title={empty} /> : null;
}
