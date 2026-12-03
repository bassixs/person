import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { Navigate, Outlet, createBrowserRouter, useLocation } from "react-router-dom";
import { AppLayout } from "./components/Layout";
import { ErrorState, Spinner } from "./components/ui";
import { useAuth } from "./lib/auth";
const ContextPage = lazy(() => import("./pages/Context").then((module) => ({ default: module.ContextPage })));
const LabPage = lazy(() => import("./pages/Lab").then((module) => ({ default: module.LabPage })));
import { LoginPage } from "./pages/Login";
import { NotFound } from "./pages/NotFound";
import { OverviewPage } from "./pages/Overview";
const PersonaEditorPage = lazy(() => import("./pages/PersonaEditor").then((module) => ({ default: module.PersonaEditorPage })));
const PersonasPage = lazy(() => import("./pages/Personas").then((module) => ({ default: module.PersonasPage })));
const SettingsPage = lazy(() => import("./pages/Settings").then((module) => ({ default: module.SettingsPage })));
const TasksPage = lazy(() => import("./pages/Tasks").then((module) => ({ default: module.TasksPage })));

function LogoutPage() {
  const { logout } = useAuth();
  const started = useRef(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (started.current) return;
    started.current = true;
    void logout().catch(() => setFailed(true));
  }, [logout]);
  if (failed) return <ErrorState title="Не удалось выйти" error={new Error("Сервис временно недоступен. Повторите попытку.")} onRetry={() => {
    setFailed(false);
    void logout().catch(() => setFailed(true));
  }} />;
  return <Spinner label="Выходим…" />;
}

function RequireAuth() {
  const { me, loading, error, retry } = useAuth();
  const loc = useLocation();
  if (loading)
    return (
      <div className="flex min-h-screen items-center justify-center">
        <Spinner />
      </div>
    );
  if (error) return <div className="shell pt-8"><ErrorState title="Не удалось проверить вход" error={new Error("Сервис временно недоступен. Повторите попытку.")} onRetry={retry} /></div>;
  if (!me) return <Navigate to="/login" replace state={loc.pathname === "/logout" ? undefined : { from: loc.pathname + loc.search }} />;
  return <Outlet />;
}

export const router = createBrowserRouter([
  { path: "/login", element: <LoginPage /> },
  // Публичная презентация для руководства — без входа
  { path: "/about", lazy: () => import("./pages/Report").then((m) => ({ Component: m.ReportPage })) },
  {
    element: <RequireAuth />,
    children: [
      {
        element: <AppLayout />,
        children: [
          { path: "logout", element: <LogoutPage /> },
          { index: true, element: <Navigate to="/overview" replace /> },
          { path: "overview", element: <OverviewPage /> },
          { path: "personas", element: <Suspense fallback={<Spinner />}><PersonasPage /></Suspense> },
          { path: "personas/:id", element: <Suspense fallback={<Spinner />}><PersonaEditorPage /></Suspense> },
          { path: "context/*", element: <Suspense fallback={<Spinner />}><ContextPage /></Suspense> },
          { path: "tasks", element: <Suspense fallback={<Spinner />}><TasksPage /></Suspense> },
          { path: "lab/*", element: <Suspense fallback={<Spinner />}><LabPage /></Suspense> },
          { path: "settings/*", element: <Suspense fallback={<Spinner />}><SettingsPage /></Suspense> },
          { path: "*", element: <NotFound /> },
        ],
      },
    ],
  },
], {
  // На GitHub Pages приложение живёт в подкаталоге /<repo>/
  basename: import.meta.env.BASE_URL === "/" ? undefined : import.meta.env.BASE_URL.replace(/\/$/, ""),
});
