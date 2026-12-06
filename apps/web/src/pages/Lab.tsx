import { FlaskConical } from "lucide-react";
import { Link, Navigate, Route, Routes } from "react-router-dom";
import { useAmbient } from "../components/Ambient";
import { SkillsCatalog, SkillEditor } from "../components/skills/Skills";
import { AccessDenied } from "../components/AccessDenied";
import { Sandbox } from "../components/sandbox/Sandbox";
import { canReadTopics } from "../lib/permissions";
import { useAuth } from "../lib/auth";
import { IntegrationsList } from "../components/Integrations";
import { EmptyState, LocalTabs, PageHeader } from "../components/ui";

export function LabPage() {
  useAmbient("low");
  const { can } = useAuth();
  const sandboxAvailable = canReadTopics(can);
  return (
    <div className="shell">
      <PageHeader
        eyebrow="Лаборатория"
        title="Проверки, навыки и диагностика"
        description="Честные диагностические заключения вместо декоративного «процента качества»."
      />
      <LocalTabs
        items={[
          { to: "/lab/persona-tests", label: "Тесты персон" },
          ...(can("topic.read_all") ? [{ to: "/lab/skills", label: "ИИ-навыки" }] : []),
          ...(sandboxAvailable ? [{ to: "/lab/sandbox", label: "Песочница" }] : []),
          { to: "/lab/diagnostics", label: "Диагностика" },
        ]}
      />
      <Routes>
        <Route index element={<Navigate to="persona-tests" replace />} />
        <Route
          path="persona-tests"
          element={
            <EmptyState icon={<FlaskConical className="h-8 w-8" />} title="Тесты доступны в карточке персоны" action={<Link className="btn-secondary" to="/personas">Открыть каталог личностей</Link>}>
              Откройте личность и выберите «Тесты». Испытания помогут найти проблемы перед утверждением паспорта.
            </EmptyState>
          }
        />
        <Route path="skills" element={can("topic.read_all") ? <SkillsCatalog /> : <AccessDenied />} />
        <Route path="skills/:slug" element={can("topic.read_all") ? <SkillEditor /> : <AccessDenied />} />
        <Route path="sandbox" element={sandboxAvailable ? <Sandbox /> : <AccessDenied />} />
        <Route path="diagnostics" element={<IntegrationsList />} />
        <Route path="*" element={<EmptyState title="Раздел не найден" action={<Link className="btn-secondary" to="/lab">Вернуться к разделу</Link>} />} />
      </Routes>
    </div>
  );
}
