import clsx from "clsx";
import * as DM from "@radix-ui/react-dropdown-menu";
import { Bell, Info, LogOut, Menu, Search, Settings, X } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { IS_DEMO, get, post } from "../api/client";
import type { NotificationOut } from "../api/types";
import { DemoBanner } from "../demo/DemoUi";
import { useAuth } from "../lib/auth";
import { canReadPersonas, canReadTopics } from "../lib/permissions";
import { fmtDateTime, ROLE_LABEL } from "../lib/format";
import { Ambient } from "./Ambient";
import { Wordmark } from "./Logo";
import { Avatar } from "./ui";

export const NAV = [
  { to: "/overview", label: "Обзор" },
  { to: "/personas", label: "Личности" },
  { to: "/context", label: "Контекст" },
  { to: "/tasks", label: "Задания" },
  { to: "/lab", label: "Лаборатория" },
];

function GlobalSearch({ onDone }: { onDone?: () => void }) {
  const nav = useNavigate();
  const [q, setQ] = useState("");
  const submit = (e: FormEvent) => {
    e.preventDefault();
    nav(`/personas?q=${encodeURIComponent(q.trim())}`);
    setQ("");
    onDone?.();
  };
  return (
    <form onSubmit={submit} role="search" className="relative">
      <Search className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted" aria-hidden />
      <input
        value={q}
        onChange={(e) => setQ(e.target.value)}
        placeholder="Поиск личностей…"
        aria-label="Поиск личностей"
        className="input h-9 w-full pl-8 lg:w-56"
      />
    </form>
  );
}

function Notifications() {
  const qc = useQueryClient();
  const nav = useNavigate();
  const count = useQuery({
    queryKey: ["notifications", "count"],
    queryFn: () => get<{ count: number }>("/notifications/unread-count"),
    refetchInterval: 60_000,
    enabled: !IS_DEMO,
  });
  const [open, setOpen] = useState(false);
  const list = useQuery({ queryKey: ["notifications", "list"], queryFn: () => get<NotificationOut[]>("/notifications"), enabled: open && !IS_DEMO });
  const readAll = useMutation({
    mutationFn: () => post("/notifications/read-all"),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notifications"] }),
  });
  const readOne = useMutation({
    mutationFn: (id: string) => post(`/notifications/${id}/read`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notifications"] }),
  });
  const n = count.data?.count ?? 0;
  return (
    <DM.Root open={open} onOpenChange={setOpen}>
      <DM.Trigger className="btn-ghost relative h-9 w-9 px-0" aria-label={n ? `Уведомления: ${n} новых` : "Уведомления"}>
        <Bell className="h-[18px] w-[18px]" />
        {n > 0 && (
          <span className="absolute -right-0.5 -top-0.5 min-w-[18px] rounded-full bg-accent px-1 text-center font-mono text-[10px] font-bold leading-[18px] text-white">
            {n > 99 ? "99+" : n}
          </span>
        )}
      </DM.Trigger>
      <DM.Portal>
        <DM.Content align="end" sideOffset={8} className="panel-elevated z-50 max-h-[70vh] w-[min(360px,calc(100vw-1rem))] overflow-y-auto bg-surface p-2 text-sm shadow-2xl fade-in">
          <div className="flex items-center justify-between px-2 py-1.5">
            <span className="font-semibold text-fg">Уведомления</span>
            {n > 0 && (
              <button className="text-xs text-muted hover:text-fg" onClick={() => readAll.mutate()}>
                Прочитать все
              </button>
            )}
          </div>
          {list.isLoading && <p className="px-2 py-3 text-muted">Загрузка…</p>}
          {list.isError && <p className="px-2 py-3 text-danger" role="alert">Не удалось загрузить уведомления. <button className="underline" onClick={() => void list.refetch()}>Повторить</button></p>}
          {(readAll.isError || readOne.isError) && <p className="px-2 py-3 text-danger" role="alert">Не удалось отметить уведомления прочитанными. Повторите действие.</p>}
          {list.data?.length === 0 && <p className="px-2 py-3 text-muted">Уведомлений нет.</p>}
          {list.data?.map((x) => (
            <DM.Item
              key={x.id}
              onSelect={() => {
                if (!x.read_at) readOne.mutate(x.id);
                if (x.link) nav(x.link);
              }}
              className={clsx(
                "block cursor-pointer rounded-lg px-2.5 py-2 outline-none data-[highlighted]:bg-elevated",
                !x.read_at && "bg-accent/5",
              )}
            >
              <div className="flex items-center gap-1.5">
                {x.severity === "critical" && <span className="h-2 w-2 shrink-0 rounded-full bg-danger" aria-label="критично" />}
                <span className={clsx("font-medium", x.read_at ? "text-fg-soft" : "text-fg")}>{x.title}</span>
              </div>
              <p className="mt-0.5 line-clamp-3 text-xs text-muted">{x.body}</p>
              <p className="mt-0.5 font-mono text-[10px] text-muted">{fmtDateTime(x.created_at)}</p>
            </DM.Item>
          ))}
        </DM.Content>
      </DM.Portal>
    </DM.Root>
  );
}

function UserMenu() {
  const { me } = useAuth();
  const nav = useNavigate();
  if (!me) return null;
  return (
    <DM.Root>
      <DM.Trigger className="flex items-center gap-2 rounded-ui p-1 hover:bg-elevated" aria-label="Меню пользователя">
        <Avatar name={me.display_name} size={30} />
      </DM.Trigger>
      <DM.Portal>
        <DM.Content align="end" sideOffset={8} className="panel-elevated z-50 w-64 bg-surface p-1.5 shadow-2xl fade-in">
          <div className="px-2.5 py-2">
            <div className="font-semibold text-fg">{me.display_name}</div>
            <div className="truncate text-xs text-muted">{me.email}</div>
            <div className="mt-2 flex flex-wrap gap-1">
              {me.roles.map((r) => (
                <span key={r} className="chip border-line-strong text-[11px] text-fg-soft">
                  {ROLE_LABEL[r]}
                </span>
              ))}
              {me.roles.length === 0 && <span className="text-xs text-warning">Роли не назначены</span>}
            </div>
          </div>
          <DM.Separator className="my-1 h-px bg-line" />
          <DM.Item
            onSelect={() => nav("/settings")}
            className="flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2 text-sm text-fg-soft outline-none data-[highlighted]:bg-elevated"
          >
            <Settings className="h-4 w-4" /> Настройки и система
          </DM.Item>
          <DM.Item
            onSelect={() => nav("/about")}
            className="flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2 text-sm text-fg-soft outline-none data-[highlighted]:bg-elevated"
          >
            <Info className="h-4 w-4" /> О проекте
          </DM.Item>
          <DM.Item
            onSelect={() => nav("/logout")}
            className="flex cursor-pointer items-center gap-2 rounded-lg px-2.5 py-2 text-sm text-fg-soft outline-none data-[highlighted]:bg-elevated"
          >
            <LogOut className="h-4 w-4" /> Выйти
          </DM.Item>
        </DM.Content>
      </DM.Portal>
    </DM.Root>
  );
}

export function TopNav() {
  const [open, setOpen] = useState(false);
  const loc = useLocation();
  const { can } = useAuth();
  const readPersonas = canReadPersonas(can);
  const navItems = NAV.filter(({ to }) => to === "/personas" ? readPersonas : to === "/context" ? canReadTopics(can) : true);
  return (
    <header className="fixed inset-x-2 top-2 z-40 sm:inset-x-3 sm:top-3">
      <div
        className="mx-auto flex max-w-shell items-center gap-4 rounded-[20px] border border-line bg-canvas/80 pl-[18px] pr-2 backdrop-blur-xl backdrop-saturate-150"
        style={{ height: "var(--nav-height)" }}
      >
        <Link to="/overview" className="shrink-0 rounded-ui" aria-label="Личности — на главную">
          <Wordmark />
        </Link>
        <nav className="mx-auto hidden items-center gap-1 md:flex" aria-label="Основная навигация">
          {navItems.map((n) => (
            <NavLink
              key={n.to}
              to={n.to}
              className={({ isActive }) =>
                clsx(
                  "rounded-xl px-3 py-2 text-[14px] font-semibold transition-colors duration-150",
                  isActive ? "bg-fg/[0.07] text-fg" : "text-fg-soft hover:bg-fg/5",
                )
              }
            >
              {n.label}
            </NavLink>
          ))}
        </nav>
        <div className="ml-auto flex items-center gap-1.5 md:ml-0">
          {readPersonas && <><div className="hidden lg:block"><GlobalSearch /></div><Link to="/personas" className="btn-ghost hidden h-9 w-9 px-0 md:inline-flex lg:hidden" aria-label="Поиск личностей"><Search className="h-4 w-4" /></Link></>}
          <Notifications />
          <UserMenu />
          <button
            className="btn-ghost h-9 w-9 px-0 md:hidden"
            aria-label={open ? "Закрыть меню" : "Открыть меню"}
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
          >
            {open ? <X className="h-5 w-5" /> : <Menu className="h-5 w-5" />}
          </button>
        </div>
      </div>
      {open && (
        <div className="mt-2 rounded-[20px] border border-line bg-canvas/95 backdrop-blur-xl md:hidden fade-in" key={loc.pathname}>
          <nav className="flex flex-col gap-1 p-3" aria-label="Мобильная навигация">
            {readPersonas && <div className="mb-2"><GlobalSearch onDone={() => setOpen(false)} /></div>}
            {navItems.map((n) => (
              <NavLink
                key={n.to}
                to={n.to}
                onClick={() => setOpen(false)}
                className={({ isActive }) =>
                  clsx("rounded-xl px-3 py-2.5 text-[15px] font-semibold", isActive ? "bg-fg/[0.07] text-fg" : "text-fg-soft")
                }
              >
                {n.label}
              </NavLink>
            ))}
          </nav>
        </div>
      )}
    </header>
  );
}

export function AppLayout() {
  return (
    <>
      <a href="#main-content" className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-50 focus:bg-surface focus:p-3">Перейти к содержимому</a>
      <Ambient />
      <TopNav />
      <main id="main-content" tabIndex={-1} className="relative z-10 pb-16" style={{ paddingTop: "calc(var(--nav-height) + 40px)" }}>
        {IS_DEMO && <DemoBanner />}
        <Outlet />
      </main>
    </>
  );
}
