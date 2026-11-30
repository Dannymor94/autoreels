import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type ModuleDraft, type ModuleSettingsView } from "../api/client";
import {readModulePresets,writeModulePresets,makeModulePreset,type ModulePreset} from "../lib/modulePresets";

const labels = {
  hook_rescue:"Подбор хуков (резервный поиск)",
  filler_cut:"Удаление слов-паразитов и пауз",
  two_shot:"Переключение крупности кадра",
  loudnorm:"Нормализация громкости",
  denoise:"Шумоподавление",
  music:"Фоновая музыка",
} as const;
const stages = {proposals:"новые предложения",plan:"план монтажа",render:"рендер"} as const;
const status = {missing:"Конфигурация отсутствует",invalid:"Конфигурация невалидна",blocked:"Конфигурация недоступна"} as const;
const word = (value:boolean) => value ? "вкл." : "выкл.";

export function ModuleSettingsPanel() {
  const q = useQuery({queryKey:["module-settings"],queryFn:()=>api.moduleSettings(),retry:false});
  const data = q.data;
  const [draft,setDraft] = useState<ModuleDraft>({});
  const [result,setResult] = useState<ModuleSettingsView|null>(null);
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState(false);
  const [presets,setPresets] = useState<ModulePreset[]>(()=>readModulePresets());
  const [presetName,setPresetName] = useState("");
  const [selectedPreset,setSelectedPreset] = useState("");
  const [presetError,setPresetError] = useState(false);
  const changed=Object.keys(draft).length>0;
  const changeCount=Object.keys(draft).length;
  const ready=data?.schema_version===1 && data.status==="configured" && !q.isError && !q.isFetching;
  const stale=!!result && result.base_sha256!==data?.base_sha256;
  async function check(){
    if(!ready||busy||!changed)return;
    setBusy(true);setError(false);setResult(null);
    try {
      const next=await api.moduleSettings(draft);
      if(next.schema_version!==1||next.status!=="configured")throw Error("configuration unavailable");
      setResult(next);
    } catch {setError(true);}
    finally{setBusy(false);}
  }
  function reset(){
    setDraft({});setResult(null);setError(false);void q.refetch();
  }
  function savePreset(){
    if(!changed||busy)return;
    try{
      const preset=makeModulePreset(presetName,draft);
      if(presets.length>=12||presets.some(p=>p.name.toLowerCase()===preset.name.toLowerCase()))throw Error("duplicate or full");
      const next=[...presets,preset];writeModulePresets(next);
      setPresets(next);setSelectedPreset(preset.name);setPresetName("");setPresetError(false);
    }catch{setPresetError(true);}
  }
  function loadPreset(){
    const preset=presets.find(p=>p.name===selectedPreset);
    if(!ready||busy||!preset)return;
    setDraft({...preset.draft});setResult(null);setError(false);setPresetError(false);
  }
  function deletePreset(){
    if(busy||!selectedPreset)return;
    try{
      const next=presets.filter(p=>p.name!==selectedPreset);writeModulePresets(next);
      setPresets(next);setSelectedPreset("");setPresetError(false);
    }catch{setPresetError(true);}
  }
  return <section className="pipeline-settings module-settings">
    <h2>Модули автомонтажа</h2>
    <p className="secondary">Черновик настроек · не изменяет проект.</p>
    {q.isLoading&&<p role="status">Загрузка модулей…</p>}
    {(q.isError||(data&&data.schema_version!==1))&&<p role="alert">Модули недоступны. <button onClick={()=>void q.refetch()}>Повторить</button></p>}
    {data?.schema_version===1&&data.status!=="configured"&&<p role="status">{status[data.status]}.</p>}
    {ready&&data&&<>
      <section className="module-presets" aria-label="Личные пресеты модулей">
        <h3>Личные пресеты</h3>
        <p className="secondary">Пресет заполняет черновик. HTTPS: текущая вкладка; локальный HTTP: этот браузер.</p>
        <label>Название пресета<input aria-label="Название пресета" maxLength={40} value={presetName} disabled={busy}
          onChange={e=>{setPresetName(e.target.value);setPresetError(false);}}/></label>
        <button type="button" disabled={busy||!changed||!presetName.trim()||presets.length>=12} onClick={savePreset}>Сохранить пресет</button>
        <label>Мои пресеты<select aria-label="Мои пресеты" value={selectedPreset} disabled={busy||!presets.length}
          onChange={e=>{setSelectedPreset(e.target.value);setPresetError(false);}}>
          <option value="">Выбрать пресет</option>
          {presets.map(p=><option key={p.name} value={p.name}>{p.name}</option>)}
        </select></label>
        <button type="button" disabled={busy||!selectedPreset} onClick={loadPreset}>Загрузить пресет в черновик</button>
        <button type="button" disabled={busy||!selectedPreset} onClick={deletePreset}>Удалить пресет</button>
        {presetError&&<p role="alert">Пресет не сохранён или не удалён. Проверьте название, лимит и доступность хранилища.</p>}
      </section>
      {(["automation","render"] as const).map(group=><section key={group} className="module-group"><h3>{group==="automation"?"Монтаж и предложения":"Звук и рендер"}</h3><p className="secondary">{group==="automation"?"Только новые предложения, не принятые правки.":"Параметры будущего результата."}</p>
      {data.modules.filter(m=>group==="automation"?m.kind==="automation":m.kind!=="automation").map(m=><div key={m.module} className="module-setting">
        <label>{labels[m.module]}<select aria-label={labels[m.module]} value={draft[m.module]??""} disabled={busy}
          onChange={e=>{
            const value=e.target.value;
            setDraft(old=>{const next={...old};if(value==="on"||value==="off")next[m.module]=value;else delete next[m.module];return next;});
            setResult(null);setError(false);
          }}>
          <option value="">Не менять ({word(m.configured)})</option>
          <option value="on">Включить</option><option value="off">Выключить</option>
        </select></label>
        {!m.available&&<p className="secondary">Исполнение пока недоступно.</p>}
      </div>)}
      </section>)}
      <p className="secondary" role="status">Выбрано изменений: {changeCount}</p>
      <button disabled={!changed||busy} onClick={()=>void check()}> {busy?"Проверка…":"Показать изменения"}</button>
      <button disabled={busy||!changed&&!result} onClick={reset}>Сбросить пробные изменения</button>
      {error&&<p role="alert">Не удалось проверить изменения.</p>}
      {stale&&<p role="alert">Исходная конфигурация изменилась. Сбросьте пробные изменения.</p>}
      {result&&!stale&&<section aria-label="Предварительный результат">
        <p role="status">{result.invalidates.length?"Потребуется пересчитать: "+result.invalidates.map(s=>stages[s]).join(", "):"Изменений нет."}</p>
        {result.modules.filter(m=>m.configured!==m.proposed).map(m=><p key={m.module}>{labels[m.module]}: {word(m.configured)} → {word(m.proposed)}</p>)}
      </section>}
    </>}
    <p className="secondary">Только проверка параметров. Применение к проекту и обработка пока не подключены.</p>
  </section>;
}
