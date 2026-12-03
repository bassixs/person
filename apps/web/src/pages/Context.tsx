import { Link, Navigate, Route, Routes } from "react-router-dom";
import { AccessDenied } from "../components/AccessDenied";
import { useAuth } from "../lib/auth";
import { canReadTopics } from "../lib/permissions";
import { useAmbient } from "../components/Ambient";
import { KnowledgeList } from "../components/knowledge/Knowledge";
import { MonitoringOverviewPage } from "../components/monitoring/Monitoring";
import { SourcesRegistry } from "../components/knowledge/Sources";
import { TopicsCatalog } from "../components/topic/TopicsCatalog";
import { EmptyState, LocalTabs, PageHeader } from "../components/ui";
import { TopicEditorPage } from "./TopicEditor";

export function ContextPage() {
  useAmbient("low");
  const { can } = useAuth();
  const readTopics = canReadTopics(can);
  const sections = [
    { path: "topics", label: "Темы", allowed: readTopics, element: <TopicsCatalog /> },
    { path: "knowledge", label: "База знаний", allowed: can("knowledge.read"), element: <KnowledgeList /> },
    { path: "sources", label: "Источники", allowed: can("source.read"), element: <SourcesRegistry /> },
    { path: "monitoring", label: "Мониторинг", allowed: can("monitor.read"), element: <MonitoringOverviewPage /> },
  ];
  const available = sections.filter((section) => section.allowed);
  return (
    <div className="shell">
      <PageHeader
        eyebrow="Контекстный центр"
        title="Контекст"
        description="Три слоя знаний: глобальная база, досье тем и материалы заданий. Понимание ИИ не равно проверке достоверности."
      />
      {available.length > 0 && (
        <LocalTabs items={available.map(({ path, label }) => ({ to: '/context/' + path, label }))} />
      )}
      <Routes>
        <Route index element={available[0] ? <Navigate to={available[0].path} replace /> : <AccessDenied />} />
        <Route path="topics/:id" element={readTopics ? <TopicEditorPage /> : <AccessDenied />} />
        {sections.map(({ path, allowed, element }) => (
          <Route key={path} path={path} element={allowed ? element : <AccessDenied />} />
        ))}
        <Route path="*" element={<EmptyState title="Раздел не найден" action={<Link className="btn-secondary" to="/context">Вернуться к разделу</Link>} />} />
      </Routes>
    </div>
  );
}
