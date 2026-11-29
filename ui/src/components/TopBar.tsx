import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { persist,type ThemeMode } from "../lib/persist";
import { UiIcon } from "./UiIcon";
export function TopBar() {
  const { data,isLoading,error }=useQuery({queryKey:["health"],queryFn:api.health});
  const [theme,setTheme]=useState<ThemeMode>(()=>persist.theme());
  const status=error?"Нет связи":isLoading?"Подключение…":data?.status==="ok"?(data.root==="private"?"Защищённое подключение":"Локальный сервер"):"Статус неизвестен";
  return <header className="app-header">
    <strong className="app-brand"><span className="brand-mark"><UiIcon name="scissors"/></span>Autoreels</strong>
    <div className="header-tools">
      <span className="connection-status" role="status" data-state={error?"error":data?.status==="ok"?"ok":"pending"}>{status}</span>
      <select className="theme-picker" aria-label="Тема оформления" value={theme} onChange={e=>{
        const next=e.target.value as ThemeMode;setTheme(next);persist.setTheme(next);persist.applyTheme(next);
      }}><option value="dark">Тёмная</option><option value="light">Светлая</option><option value="system">Системная</option></select>
    </div>
  </header>;
}
