import { Navigate, Route, Routes } from "react-router-dom";
import { useAmbient } from "../components/Ambient";
import { KnowledgeList } from "../components/knowledge/Knowledge";
import { MonitoringOverviewPage } from "../components/monitoring/Monitoring";
import { SourcesRegistry } from "../components/knowledge/Sources";
import { TopicsCatalog } from "../components/topic/TopicsCatalog";
import { LocalTabs, PageHeader } from "../components/ui";
import { TopicEditorPage } from "./TopicEditor";

export function ContextPage() {
  useAmbient("low");
  return (
    <div className="shell">
      <PageHeader
        eyebrow="Контекстный центр"
        title="Контекст"
        description="Три слоя знаний: глобальная база, досье тем и материалы заданий. Понимание ИИ не равно проверке достоверности."
      />
      <LocalTabs
        items={[
          { to: "/context/topics", label: "Темы" },
          { to: "/context/knowledge", label: "База знаний" },
          { to: "/context/sources", label: "Источники" },
          { to: "/context/monitoring", label: "Мониторинг" },
        ]}
      />
      <Routes>
        <Route index element={<Navigate to="topics" replace />} />
        <Route path="topics" element={<TopicsCatalog />} />
        <Route path="topics/:id" element={<TopicEditorPage />} />
        <Route path="knowledge" element={<KnowledgeList />} />
        <Route path="sources" element={<SourcesRegistry />} />
        <Route path="monitoring" element={<MonitoringOverviewPage />} />
      </Routes>
    </div>
  );
}
