import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type RenderMode } from "../api/client";
import { PipelineSettingsPanel } from "../components/PipelineSettingsPanel";
import { ModuleSettingsPanel } from "../components/ModuleSettingsPanel";
import { MobileCodecProbe } from "../components/MobileCodecProbe";
import { LocalMediaShelf } from "../components/LocalMediaShelf";
import { SavedCutExport } from "../components/SavedCutExport";
import { navigate, type Route } from "../lib/route";
import {readyTargets,validRenderInventory} from "../lib/renderTargets";

const descriptions = {
  desktop: { name: "Мой компьютер", detail: "Обработка на компьютере владельца, без обязательного сервера." },
  remote: { name: "Удалённый сервер", detail: "Выбранный доверенный вычислительный узел. Передача файлов только с разрешения." },
  mobile: { name: "На телефоне", detail: "Обработка непосредственно на смартфоне, без обязательного ПК или сервера." },
} as const;

export function ExportSetup({route,settings=false}:{route:Extract<Route,{name:"export"}>;settings?:boolean}) {
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["render-targets"], queryFn: api.renderTargets, retry: false,
  });
  const [kind, setKind] = useState<RenderMode["kind"] | null>(null);
  const ref=route.cut;
  const contextual=!settings&&!!(ref||route.invalidCut);
  const cut=useQuery({queryKey:["bound-demo-export",ref?.revision,ref?.sha,ref?.uid],
    queryFn:({signal})=>api.syntheticCut(signal),enabled:!!ref,retry:false,
    gcTime:0,refetchOnMount:"always"});
  const bound=!!ref&&cut.isSuccess&&!cut.isFetching&&cut.data.enabled&&cut.data.revision===ref.revision&&
    cut.data.plan_sha256===ref.sha&&cut.data.clip_uid===ref.uid;
  const supported = validRenderInventory(data);
  const modes = supported ? data.modes.filter(m => Object.prototype.hasOwnProperty.call(descriptions, m.kind)) : [];
  const displayModes=contextual?[...modes].sort((a,b)=>Number(b.kind==="mobile")-Number(a.kind==="mobile")):modes;
  const selected = modes.find(m => m.kind === kind);
  const selectedPlan=bound?cut.data?.plans.find(p=>p.plan_sha256===ref?.sha):undefined;
  const nodes = supported && selected && !error && !isLoading ? readyTargets(data,selected.kind) : [];
  return <main className={"workspace export-setup"+(contextual?" contextual-export":"")}>
    <div className="workspace-heading"><div><h1>{settings?"Настройки":"Экспорт"}</h1>
      <p className="secondary">{contextual?"Сохранение выбранного монтажа":"Подготовка места исполнения"}</p></div></div>
    {!contextual&&<p>Выберите предпочтительный режим. Это не запускает обработку и не передаёт файлы.</p>}
    {(ref||route.invalidCut)&&<section className="pipeline-settings" aria-label="Выбранный демонстрационный монтаж">
      <h2>{contextual?"Монтаж · демо":"Выбранный демонстрационный монтаж"}</h2>
      {ref&&<p>Запрошена ревизия: {ref.revision}</p>}
      {ref&&cut.isFetching&&<p role="status">Проверяем сохранённую ревизию…</p>}
      {bound&&<p role="status">Ревизия подтверждена.</p>}
      {selectedPlan&&<p className="secondary">Длительность монтажа: {selectedPlan.duration.toFixed(2)} с</p>}
      {(route.invalidCut||(!cut.isFetching&&!bound))&&<p role="alert">Ревизия недоступна или изменилась. Выберите монтаж заново в редакторе.</p>}
      <button type="button" className="export-back" onClick={()=>navigate({name:"editor"})}>Вернуться к монтажу</button>
    </section>}
    {isLoading && <p role="status">Загрузка возможностей…</p>}
    {(error || (data && !supported)) && <p role="alert">Возможности недоступны. <button onClick={() => void refetch()}>Повторить</button></p>}
    {contextual&&bound&&<section className="v2-panel export-quality" aria-label="Качество экспорта">
      <h2>Качество</h2>
      <div className="export-format"><strong>Тестовый MP4</strong><span>96 × 160 · H.264 · 30 кадр/с · {selectedPlan?.music?.length?"AAC-LC (при поддержке)":"без звука"}</span></div>
      <p className="secondary">720p и 1080p пока недоступны. {selectedPlan?.music?.length?"Фоновый звук экспортируется только при поддержке нативного AAC-LC.":"Фоновый звук не выбран."}</p>
    </section>}
    {supported && (!contextual||bound) && <fieldset className="target-modes">
      <legend>Где выполнять рендер?</legend>
      {displayModes.map(m => <label key={m.kind} className="target-option">
        <input type="radio" name="render-mode" checked={kind === m.kind} onChange={() => setKind(m.kind)} />
        <span><strong>{descriptions[m.kind].name}</strong>
          {!contextual&&<span className="secondary">{descriptions[m.kind].detail}</span>}
          <span className="secondary">{contextual?(m.kind==="mobile"?"Локальный тест в браузере · при поддержке кодеков":"Пока недоступен для этой ревизии"):m.integration === "device_spike_pending" ? "Нужна проверка рендера на устройстве" : "Подключение исполнителя запланировано"}</span>
        </span>
      </label>)}
    </fieldset>}
    {selected && !contextual && <section className="target-detail">
      <h2>{descriptions[selected.kind].name}</h2>
      <p role="status">{nodes.length === 0 ? "Подключённых исполнителей нет" : "Зарегистрировано исполнителей: " + nodes.length}</p>
      {nodes.map(t => <p key={t.target_id} className="secondary">{t.platform} · {data?.execution_enabled ? "Готовность подтверждена" : "Запуск отключён"}</p>)}
    </section>}
    {selected?.kind==="mobile"&&bound&&cut.data&&<SavedCutExport key={ref!.revision+":"+ref!.sha} view={cut.data} disabled={false} compact/>}
    {selected?.kind==="mobile"&&!contextual&&<details className="settings-disclosure"><summary>Диагностика кодеков</summary><MobileCodecProbe/></details>}
    {ref&&bound&&selected&&selected.kind!=="mobile"&&<p className="secondary">Рендер выбранной ревизии на этом исполнителе пока не подключён. Для явного локального браузерного теста выберите «На телефоне».</p>}
    {contextual&&bound&&!selected&&<p className="secondary">Выберите устройство, чтобы продолжить. Обработка не запускается автоматически.</p>}
    {contextual&&<div className="export-secondary"><button className="v2-button" type="button" onClick={()=>navigate({name:"settings"})}>Настройки и диагностика</button></div>}
    {!contextual&&<><h2 className="settings-group-heading">Дополнительные настройки</h2>
    <details className="settings-disclosure"><summary>Модули и пресеты</summary><ModuleSettingsPanel /></details>
    <details className="settings-disclosure"><summary>Расширенные параметры монтажа и рендера</summary><PipelineSettingsPanel/></details>
    <details className="settings-disclosure"><summary>Локальные медиа</summary><LocalMediaShelf/></details>
    <button className="render-start" disabled>Запустить рендер</button>
    <p className="secondary">Запуск ещё не подключён. Автоматического переключения на другой узел нет.</p>
    <details className="settings-disclosure"><summary>Диагностика и тестирование</summary><p className="secondary">Учебные инструменты не обрабатывают реальные видео.</p><button className="v2-button" type="button" onClick={()=>navigate({name:"jobs"})}>Тестовая очередь</button></details></>}
  </main>;
}
